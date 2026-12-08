"""
Повідомлення батькам підключених учнів (з журналу клубу):

  • за кілька днів до кінця місяця — м'яке нагадування про оплату абонемента на наступний місяць
    (кнопки «🧾 Реквізити» і «✅ Я оплатив»);
  • на початку місяця — підсумок минулого: скільки тренувань відвідано, оплата, звання, змагання.

Кожне повідомлення надсилається один раз (db.once). Запускається з admin_tools.tick.
"""

import calendar
import logging
from datetime import date

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import CallbackQueryHandler, ContextTypes

import config
import db
import sheets
import timetable
from common import get_text, h, now_kyiv, send_user
from journal import MONTHS

logger = logging.getLogger(__name__)

PAY_DAYS_BEFORE_END = getattr(config, "PAY_REMIND_DAYS_BEFORE_MONTH_END", 2)
SUMMARY_LAST_DAY = 7  # до якого числа ще надсилати підсумок, якщо журнал підготували пізніше


def pay_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🧾 Реквізити", callback_data="pm:req"),
                                  InlineKeyboardButton("✅ Я оплатив", callback_data="menu:pay")]])


async def show_requisites(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    text, mode = await get_text("payment")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Я оплатив — надіслати квитанцію", callback_data="menu:pay")]])
    if not text or (mode == ParseMode.MARKDOWN and "[" in text):
        await q.message.reply_text("🧾 Реквізити для оплати уточнюйте в тренера: @Denis_Bukhtarov")
        return
    try:
        await q.message.reply_text(text, parse_mode=mode, disable_web_page_preview=True, reply_markup=kb)
    except Exception:
        await q.message.reply_text(text, disable_web_page_preview=True, reply_markup=kb)


def _prev_month(d: date) -> tuple[int, int]:
    return (d.year - 1, 12) if d.month == 1 else (d.year, d.month - 1)


def _next_month_name(d: date) -> str:
    return MONTHS[1 if d.month == 12 else d.month + 1]


# ---------- Нагадування про оплату наприкінці місяця ----------

async def pay_reminders(bot, now, sid: str, links: list[dict]) -> int:
    from journal import is_subscription

    today = now.date()
    last = calendar.monthrange(today.year, today.month)[1]
    if today.day < last - PAY_DAYS_BEFORE_END:
        return 0
    data = await sheets.read_groups(sid)
    if data.get("month") != (today.year, today.month):
        return 0
    sent = 0
    for link in links:
        found = sheets.find_students(data, link["name"], link["sheet"])
        if not found or not is_subscription(found[0]["kind"]):
            continue
        s = found[0]
        if not s["days"] and not s.get("other"):
            continue  # у цьому місяці не ходив і не платив — не турбуємо
        if not await db.once(f"payend:{today:%Y-%m}:{link['id']}"):
            continue
        text = (f"🎫 Абонемент <b>{h(s['name'])}</b> за {MONTHS[today.month]} діє до "
                f"{last:02d}.{today.month:02d}.\n\n"
                f"Оплату за {_next_month_name(today)} можна внести вже зараз 🙂\n"
                "🧾 Реквізити → оплата → ✅ Я оплатив (надішліть квитанцію).")
        if await send_user(bot, link["user_id"], text, reply_markup=pay_kb()):
            sent += 1
    return sent


# ---------- Підсумок місяця ----------

async def summary_text(data: dict, link: dict, month: tuple[int, int]) -> str | None:
    from journal import is_subscription, money

    found = sheets.find_students(data, link["name"], link["sheet"])
    if not found:
        return None
    s = found[0]
    visits = sheets.student_visits(s)
    total = sheets.student_total(s)
    if not visits and not total:
        return None
    y, m = month
    planned = len(timetable.training_days(s["sheet"], y, m))
    try:
        planned -= len(await timetable.cancelled_days(s["sheet"], y, m))
    except Exception:
        pass
    lines = [f"📊 <b>Підсумок за {MONTHS[m]} {y}</b>",
             f"<b>{h(s['name'])}</b> · {h(sheets.group_label(s['sheet']))}", ""]
    lines.append(f"🥊 Тренувань відвідано: {visits}" + (f" з {planned}" if planned > 0 else ""))
    if is_subscription(s["kind"]):
        lines.append(f"💳 Абонемент оплачено ({money(total)} грн)" if total > 0 else "⚠️ Абонемент не оплачено")
    elif total > 0:
        lines.append(f"💳 Оплачено: {money(total)} грн")
    try:
        import ranks

        rk = await ranks.student_ranks_text(s["name"])
        if rk:
            lines += ["", "🥋 <b>Звання</b>"] + rk
    except Exception as e:
        logger.warning("Звання для підсумку: %s", e)
    lines += ["", "Дякуємо, що тренуєтесь з нами! 💪"]
    return "\n".join(lines)


async def month_summaries(bot, now, sid: str, links: list[dict]) -> int:
    today = now.date()
    if today.day > SUMMARY_LAST_DAY:
        return 0
    month = _prev_month(today)
    from reports import load_month

    data = await load_month(sid, month)
    if data is None:
        return 0  # минулого місяця ще немає в журналі — спробуємо пізніше
    sent, comps_done = 0, set()
    for link in links:
        text = await summary_text(data, link, month)
        if not text or not await db.once(f"msum:{month[0]}-{month[1]:02d}:{link['id']}"):
            continue
        if link["user_id"] not in comps_done:
            comps_done.add(link["user_id"])
            try:
                import comps

                ctext = await comps.my_comps_text(link["user_id"])
                if ctext:
                    text += "\n\n" + ctext
            except Exception as e:
                logger.warning("Змагання для підсумку: %s", e)
        if await send_user(bot, link["user_id"], text):
            sent += 1
    return sent


async def remind(bot) -> int:
    from journal import journal_ready, sheet_id

    now = now_kyiv()
    if not (config.MORNING_HOUR <= now.hour < 21) or not journal_ready():
        return 0
    sid = await sheet_id()
    if not sid:
        return 0
    links = await db.approved_student_links()
    if not links:
        return 0
    sent = 0
    for fn in (pay_reminders, month_summaries):
        try:
            sent += await fn(bot, now, sid, links)
        except sheets.SheetError as e:
            logger.warning("%s: журнал недоступний: %s", fn.__name__, e)
    return sent


def register(app):
    app.add_handler(CallbackQueryHandler(show_requisites, pattern=r"^pm:req$"))
