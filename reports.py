"""
Звіти тренера з журналу (Google Таблиці):
  /day    — звіт за день: оплати й відвідування, кнопки ◀ ▶ для інших днів;
  /month  — звіт за місяць (у journal.py) + кнопки ◀ ▶ для архівних місяців;
  щовечора о DAY_REPORT_HOUR бот сам надсилає тренеру підсумок дня (якщо були оплати чи відмітки).

У журналі число в клітинці дня = учень був; число > 0 = ще й оплата цього дня (сума).
"""

import logging
from datetime import date, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

import config
import db
import sheets
from common import WEEKDAYS, h, is_owner, notify_admins, now_kyiv, today_kyiv

logger = logging.getLogger(__name__)

DAY_REPORT_HOUR = getattr(config, "DAY_REPORT_HOUR", 21)
MAX_LEN = 3900  # ліміт Telegram — 4096 символів на повідомлення


# ---------- Дані: поточний місяць або архівний ----------

async def load_month(sid: str, month: tuple[int, int], use_cache=True) -> dict | None:
    """Журнал потрібного місяця: поточні аркуші груп або архівні «… · MM.YYYY». None — немає даних."""
    data = await sheets.read_groups(sid, use_cache=use_cache)
    if data.get("month") == month:
        return data
    meta = await sheets.spreadsheet_meta(sid)
    if month in sheets.archived_months(meta):
        tabs = [(g, sheets.archive_title(g, month)) for g in sheets.group_titles()]
        arch = await sheets.read_tabs(sid, tabs)
        arch["month"] = month
        return arch
    return None


async def available_months(sid: str) -> list[tuple[int, int]]:
    """Усі місяці, які можна показати: поточний журналу + архівні (нові спершу)."""
    data = await sheets.read_groups(sid)
    meta = await sheets.spreadsheet_meta(sid)
    months = set(sheets.archived_months(meta))
    if data.get("month"):
        months.add(data["month"])
    return sorted(months, reverse=True)


# ---------- Звіт за день ----------

def day_numbers(data: dict, day: int) -> tuple[list, dict]:
    """→ (оплати [(група, ім'я, сума)], відвідування {група: [імена]})."""
    pays, visits = [], {}
    for title, students in data["groups"].items():
        for s in students:
            v = s["days"].get(day)
            if v is None:
                continue
            visits.setdefault(title, []).append(s["name"])
            if v > 0:
                pays.append((title, s["name"], v))
    return pays, visits


def day_report(data: dict, d: date, names=True, extra: list[str] | None = None) -> str:
    from journal import money

    pays, visits = day_numbers(data, d.day)
    lines = [f"📅 <b>Звіт за {d:%d.%m.%Y} ({WEEKDAYS[d.weekday()]})</b>"]

    total = sum(v for _, _, v in pays)
    lines.append(f"\n💳 <b>Оплати: {money(total)} грн</b>" + (f" · {len(pays)}" if pays else ""))
    if pays:
        for title in sheets.group_titles():
            rows = [(n, v) for t, n, v in pays if t == title]
            if not rows:
                continue
            lines.append(f"<i>{h(sheets.group_label(title))}</i> — {money(sum(v for _, v in rows))} грн")
            lines += [f"• {h(n)} — {money(v)} грн" for n, v in rows]
    else:
        lines.append("— оплат не було")

    people = sum(len(v) for v in visits.values())
    lines.append(f"\n📋 <b>Відвідування: {people}</b>")
    if visits:
        for title in sheets.group_titles():
            who = visits.get(title)
            if not who:
                continue
            if names:
                lines.append(f"<i>{h(sheets.group_label(title))}</i> ({len(who)}): {h(', '.join(who))}")
            else:
                lines.append(f"<i>{h(sheets.group_label(title))}</i>: {len(who)}")
    else:
        lines.append("— відміток не було")
    lines += extra or []

    text = "\n".join(lines)
    if names and len(text) > MAX_LEN:
        return day_report(data, d, names=False, extra=extra) + "\n\n<i>Імен забагато для одного повідомлення — див. журнал.</i>"
    return text


def day_keyboard(d: date, months: list[tuple[int, int]]) -> InlineKeyboardMarkup:
    today = today_kyiv()
    prev_d, next_d = d - timedelta(days=1), d + timedelta(days=1)
    row = []
    if (prev_d.year, prev_d.month) in months:
        row.append(InlineKeyboardButton(f"◀ {prev_d:%d.%m}", callback_data=f"dr:{prev_d:%Y%m%d}"))
    if next_d <= today and (next_d.year, next_d.month) in months:
        row.append(InlineKeyboardButton(f"{next_d:%d.%m} ▶", callback_data=f"dr:{next_d:%Y%m%d}"))
    rows = [row] if row else []
    if d != today:
        rows.append([InlineKeyboardButton("📅 Сьогодні", callback_data=f"dr:{today:%Y%m%d}")])
    return InlineKeyboardMarkup(rows) if rows else None


async def _day_view(d: date):
    """→ (текст, клавіатура) або (пояснення, None)."""
    from journal import month_label, sheet_id

    sid = await sheet_id()
    if not sid:
        return "Таблицю журналу ще не підключено: /sheet", None
    data = await load_month(sid, (d.year, d.month))
    months = await available_months(sid)
    if data is None:
        cur = await sheets.read_groups(sid)
        return (f"За {d:%m.%Y} даних немає. Журнал зараз за {month_label(cur.get('month'))}"
                + (" — підготуйте новий місяць: /newmonth" if cur.get("month") and cur["month"] < (d.year, d.month) else "."),
                day_keyboard(d, months))
    return day_report(data, d, extra=await _absence_lines(d)), day_keyboard(d, months)


async def _absence_lines(d: date) -> list[str]:
    try:
        import absence

        return await absence.day_lines(d)
    except Exception as e:
        logger.warning("Пропуски для звіту: %s", e)
        return []


async def cmd_day(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from journal import _owner_only

    if not await _owner_only(update):
        return
    if not sheets.configured():
        await update.message.reply_text("Журнал не підключено (немає ключа Google на Render).")
        return
    d = today_kyiv()
    # /day 03.12 або /day 03.12.2026 — конкретна дата
    if context.args:
        try:
            parts = [int(x) for x in context.args[0].replace("/", ".").split(".") if x]
            d = date(parts[2] if len(parts) > 2 else d.year, parts[1] if len(parts) > 1 else d.month, parts[0])
        except (ValueError, IndexError):
            await update.message.reply_text("Формат: /day або /day 03.12")
            return
    try:
        text, kb = await _day_view(d)
    except sheets.SheetError as e:
        await update.message.reply_text(f"⚠️ {e}")
        return
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def day_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer("Лише для тренера", show_alert=True)
        return
    try:
        raw = q.data.split(":")[1]
        d = date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
    except (ValueError, IndexError):
        await q.answer()
        return
    if d > today_kyiv():
        await q.answer("Цей день ще не настав", show_alert=True)
        return
    try:
        text, kb = await _day_view(d)
    except sheets.SheetError as e:
        await q.answer()
        await q.message.reply_text(f"⚠️ {e}")
        return
    await q.answer()
    await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


# ---------- /month: гортання місяців ----------

def month_keyboard(month: tuple[int, int], months: list[tuple[int, int]]) -> InlineKeyboardMarkup | None:
    from journal import MONTHS

    older = [m for m in months if m < month]
    newer = [m for m in months if m > month]
    row = []
    if older:
        p = older[0]
        row.append(InlineKeyboardButton(f"◀ {MONTHS[p[1]].capitalize()}", callback_data=f"mr:{p[0]}{p[1]:02d}"))
    if newer:
        n = newer[-1]
        row.append(InlineKeyboardButton(f"{MONTHS[n[1]].capitalize()} ▶", callback_data=f"mr:{n[0]}{n[1]:02d}"))
    return InlineKeyboardMarkup([row]) if row else None


async def month_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from journal import month_report, sheet_id

    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer("Лише для тренера", show_alert=True)
        return
    try:
        raw = q.data.split(":")[1]
        month = (int(raw[:4]), int(raw[4:6]))
        sid = await sheet_id()
        data = await load_month(sid, month)
        months = await available_months(sid)
    except (ValueError, IndexError):
        await q.answer()
        return
    except sheets.SheetError as e:
        await q.answer()
        await q.message.reply_text(f"⚠️ {e}")
        return
    if data is None:
        await q.answer("За цей місяць даних немає", show_alert=True)
        return
    text = month_report(data)
    if month != months[0]:
        text = text.replace("</b>", " (архів)</b>", 1)
    if len(text) > MAX_LEN:
        text = text[:MAX_LEN].rsplit("\n", 1)[0] + "\n…"
    await q.answer()
    await q.edit_message_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                              reply_markup=month_keyboard(month, months))


# ---------- Вечірній підсумок ----------

async def remind(bot) -> int:
    """Щодня після DAY_REPORT_HOUR — підсумок дня тренеру (лише якщо були оплати або відмітки)."""
    from journal import journal_ready, sheet_id

    now = now_kyiv()
    if not (DAY_REPORT_HOUR <= now.hour < 24) or not journal_ready():
        return 0
    sid = await sheet_id()
    if not sid:
        return 0
    today = now.date()
    data = await sheets.read_groups(sid, use_cache=False)
    if data.get("month") != (today.year, today.month):
        return 0
    pays, visits = day_numbers(data, today.day)
    extra = await _absence_lines(today)
    if not pays and not visits and not extra:
        return 0
    if not await db.once(f"dayreport:{today.isoformat()}"):
        return 0
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"◀ {today - timedelta(days=1):%d.%m}",
                                                     callback_data=f"dr:{today - timedelta(days=1):%Y%m%d}")]])
    await notify_admins(bot, "🌙 " + day_report(data, today, extra=extra), reply_markup=kb)
    return 1


def register(app):
    app.add_handler(CommandHandler("day", cmd_day))
    app.add_handler(CallbackQueryHandler(day_callback, pattern=r"^dr:\d{8}$"))
    app.add_handler(CallbackQueryHandler(month_callback, pattern=r"^mr:\d{6}$"))
