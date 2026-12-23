# -*- coding: utf-8 -*-
"""
Зв'язок бота з журналом клубу (Google Таблиця — копія Excel-файлу оплат і відвідувань).

Для тренера (ADMIN_IDS, в особистих повідомленнях):
  /sheet <посилання> — підключити таблицю місяця      /attend — відмітити відвідування
  /month — звіт за місяць (оплати, хто не заплатив)
  Підтвердження оплати в боті → сума сама записується в рядок учня в журналі.

Для клієнтів:
  «🎫 Мій абонемент» → «➕ Підключити учня» — підключити дитину/себе з журналу (тренер підтверджує).
  Після цього бот показує оплати й відвідування за місяць і нагадує, якщо абонемент не оплачено.
"""

import calendar
import logging
import os
from datetime import date

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

import config
import db
import sheets
from common import (
    ADMIN_IDS,
    CANCEL_KB,
    CANCEL_TEXT,
    MAIN_MENU,
    MENU_TEXTS,
    WEEKDAYS,
    fmt_date,
    h,
    is_owner,
    notify_admins,
    now_kyiv,
    send_user,
    today_kyiv,
    user_link,
)
from privacy import ask_consent, has_consent, save_consent

logger = logging.getLogger(__name__)

PRIVATE = filters.ChatType.PRIVATE
NOT_MENU = ~filters.Text(MENU_TEXTS + [CANCEL_TEXT]) & ~filters.COMMAND
LINK_GROUP, LINK_NAME = range(200, 202)
LINK_SUGGEST = 0.75  # поріг схожості для «Можливо, це…»
GROUP_LINK = 6  # окрема група обробників для діалогу підключення учня

MONTHS = ["", "січень", "лютий", "березень", "квітень", "травень", "червень", "липень", "серпень",
          "вересень", "жовтень", "листопад", "грудень"]
MONTHS_GEN = ["", "січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня",
              "вересня", "жовтня", "листопада", "грудня"]


# ---------- Яка таблиця підключена ----------

async def sheet_id() -> str | None:
    if db.enabled():
        try:
            value = await db.get_setting("sheet_id")
            if value:
                return value
        except Exception as e:
            logger.warning("Не вдалось прочитати sheet_id: %s", e)
    return (os.getenv("SHEET_ID") or "").strip() or None


def journal_ready() -> bool:
    return sheets.configured() and db.enabled()


def month_label(month) -> str:
    return f"{MONTHS[month[1]]} {month[0]}" if month else "невідомий місяць"


def is_current_month(month) -> bool:
    t = today_kyiv()
    return bool(month) and month == (t.year, t.month)


def is_subscription(kind: str) -> bool:
    return "абонемент" in (kind or "").lower()


def money(v) -> str:
    v = float(v or 0)
    return f"{int(v)}" if v.is_integer() else f"{v:.2f}"


async def _owner_only(update: Update) -> bool:
    u = update.effective_user
    if not u or not is_owner(u.id):
        return False
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text("Ця команда працює в особистих повідомленнях з ботом.")
        return False
    return True


async def _load(update: Update):
    """Повертає (sheet_id, дані журналу) або надсилає пояснення й повертає (None, None)."""
    msg = update.effective_message
    if not sheets.configured():
        await msg.reply_text("Журнал не підключено: на Render немає ключа службового акаунта Google "
                             "(Secret File google-sa.json). Див. README, розділ «Журнал».")
        return None, None
    sid = await sheet_id()
    if not sid:
        await msg.reply_text("Таблицю журналу ще не підключено. Надішліть: /sheet <посилання на Google Таблицю>")
        return None, None
    try:
        return sid, await sheets.read_groups(sid)
    except sheets.SheetError as e:
        await msg.reply_text(f"⚠️ {e}")
        return None, None


# =====================================================================
#                          /sheet — підключити таблицю
# =====================================================================

async def cmd_sheet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _owner_only(update):
        return
    if not db.enabled():
        await update.message.reply_text("Потрібна база даних (DATABASE_URL).")
        return
    if not sheets.configured():
        await update.message.reply_text(
            "Спершу додайте на Render ключ службового акаунта Google (Secret File google-sa.json). "
            "Інструкція — у README, розділ «Журнал»."
        )
        return
    arg = " ".join(context.args).strip()
    if not arg:
        sid = await sheet_id()
        text = ["📒 <b>Журнал (Google Таблиця)</b>", ""]
        text.append(f"Підключено: {h(sheets.sheet_url(sid))}" if sid else "Таблицю ще не підключено.")
        text += [
            "",
            "Щоб підключити таблицю (або таблицю нового місяця):",
            f"1) У Google Таблиці «Поділитися» → додайте <code>{h(sheets.service_email())}</code> як «Редактор».",
            "2) Надішліть сюди: <code>/sheet посилання_на_таблицю</code>",
        ]
        await update.message.reply_text("\n".join(text), parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        return
    sid = sheets.parse_sheet_id(arg)
    if not sid:
        await update.message.reply_text("Не схоже на посилання на Google Таблицю. Скопіюйте його з адресного рядка.")
        return
    try:
        info = await sheets.check_sheet(sid)
    except sheets.SheetError as e:
        await update.message.reply_text(f"⚠️ {e}")
        return
    if info["missing"]:
        await update.message.reply_text(
            "⚠️ У таблиці немає аркушів: " + ", ".join(info["missing"]) +
            ".\nНазви аркушів мають бути як в Excel-журналі (або змініть SHEET_GROUPS у config.py)."
        )
        return
    await db.set_setting("sheet_id", sid)
    lines = [f"✅ Журнал підключено: <b>{h(info['title'])}</b>", f"Місяць: {h(month_label(info['month']))}", ""]
    for title, count in info["groups"].items():
        lines.append(f"• {h(sheets.group_label(title))}: {count} учн.")
    if info["month"] and not is_current_month(info["month"]):
        lines += ["", "⚠️ Місяць у журналі не збігається з поточним — оплати автоматично не записуватимуться, "
                      "доки не підключите журнал цього місяця."]
    lines += ["", "Тепер: /attend — відвідування, /month — звіт за місяць."]
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


# =====================================================================
#                          /attend — відвідування
# =====================================================================

def _price_for(sheet: str) -> float:
    return float(config.SHEET_SINGLE_PRICE.get(sheet, config.SHEET_SINGLE_PRICE_DEFAULT))


async def cmd_attend(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _owner_only(update):
        return
    sid, data = await _load(update)
    if not sid:
        return
    rows = [[InlineKeyboardButton(sheets.group_label(t), callback_data=f"att:g:{i}")]
            for i, t in enumerate(sheets.group_titles())]
    rows.append([InlineKeyboardButton("✖️ Закрити", callback_data="att:x")])
    await update.message.reply_text("📋 Відвідування — оберіть групу:", reply_markup=InlineKeyboardMarkup(rows))


def _attend_view(st: dict):
    sheet, day, month = st["sheet"], st["day"], st["month"]
    y, m = month if month else (today_kyiv().year, today_kyiv().month)
    try:
        wd = WEEKDAYS[date(y, m, day).weekday()]
    except ValueError:
        wd = ""
    price = money(_price_for(sheet))
    marked = sum(1 for r in st["order"] if st["state"][r] is not None)
    lines = [
        f"📋 <b>{h(sheets.group_label(sheet))}</b> · {day:02d}.{m:02d} ({wd})",
        f"Відмічено: {marked} з {len(st['order'])}",
        "",
        f"Натискайте на учнів: ▫️ → ✅ був → 💵 разове {price} грн → ▫️",
        "🔒 — уже є оплата (змінюється лише в таблиці). Потім «💾 Зберегти».",
    ]
    if month and not is_current_month(month):
        lines.insert(1, f"⚠️ Журнал за {h(month_label(month))}")
    buttons, row = [], []
    for r in st["order"]:
        name = st["names"][r]
        short = name if len(name) <= 18 else name[:17] + "…"
        orig = st["orig"].get(r)
        if st["locked"].get(r):
            label = f"🔒 {short} {money(orig)}"
        else:
            s = st["state"][r]
            icon = "▫️" if s is None else ("✅" if s == 0 else "💵")
            label = f"{icon} {short}"
        row.append(InlineKeyboardButton(label, callback_data=f"att:t:{r}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    days_in = calendar.monthrange(y, m)[1]
    nav = []
    if day > 1:
        nav.append(InlineKeyboardButton("◀ день", callback_data="att:d:-1"))
    if day < days_in:
        nav.append(InlineKeyboardButton("день ▶", callback_data="att:d:1"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton("💾 Зберегти", callback_data="att:s"),
                    InlineKeyboardButton("✖️ Закрити", callback_data="att:x")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


async def _attend_open(q, context, sheet: str, day: int | None):
    sid = await sheet_id()
    data = await sheets.read_groups(sid, use_cache=False)
    month = data["month"]
    if day is None:
        t = today_kyiv()
        day = t.day if is_current_month(month) else 1
    students = data["groups"].get(sheet, [])
    st = {"sheet": sheet, "day": day, "month": month, "order": [], "names": {}, "orig": {},
          "state": {}, "locked": {}}
    for s in students:
        r = s["row"]
        v = s["days"].get(day)
        st["order"].append(r)
        st["names"][r] = s["name"]
        st["orig"][r] = v
        st["locked"][r] = v is not None and v > 0 and v != _price_for(sheet)
        st["state"][r] = None if v is None else (0 if v == 0 else (v if v > 0 else None))
    context.user_data["att"] = st
    if not st["order"]:
        await q.edit_message_text(f"У групі {sheets.group_label(sheet)} немає учнів у журналі.")
        return
    text, kb = _attend_view(st)
    await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def attend_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer("Лише для тренера", show_alert=True)
        return
    parts = q.data.split(":")
    action = parts[1]
    st = context.user_data.get("att")
    try:
        if action == "x":
            context.user_data.pop("att", None)
            await q.answer()
            await q.edit_message_text("Закрито.")
            return
        if action == "g":
            await q.answer()
            await _attend_open(q, context, sheets.group_titles()[int(parts[2])], None)
            return
        if not st:
            await q.answer("Сесію втрачено — почніть знову: /attend", show_alert=True)
            return
        if action == "t":
            r = int(parts[2])
            if r not in st["state"]:
                await q.answer()
                return
            if st["locked"].get(r):
                await q.answer(f"Тут оплата {money(st['orig'][r])} грн — змінюйте в таблиці", show_alert=True)
                return
            price = _price_for(st["sheet"])
            cur = st["state"][r]
            st["state"][r] = 0 if cur is None else (price if cur == 0 else None)
            await q.answer()
            text, kb = _attend_view(st)
            await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return
        if action == "d":
            if any(st["state"][r] != _initial(st, r) for r in st["order"]):
                await q.answer("Спершу збережіть зміни цього дня", show_alert=True)
                return
            await q.answer()
            await _attend_open(q, context, st["sheet"], st["day"] + int(parts[2]))
            return
        if action == "s":
            await q.answer("Зберігаю…")
            await _attend_save(q, context, st)
            return
    except sheets.SheetError as e:
        await q.answer()
        await q.message.reply_text(f"⚠️ {e}")


def _initial(st, r):
    v = st["orig"].get(r)
    return None if v is None else (0 if v == 0 else v)


async def _attend_save(q, context, st):
    sid = await sheet_id()
    col = sheets.day_col(st["day"])
    changes = [r for r in st["order"] if not st["locked"].get(r) and st["state"][r] != _initial(st, r)]
    if not changes:
        await q.message.reply_text("Змін немає.")
        return
    # Перечитуємо журнал — якщо хтось щойно змінив клітинку вручну, не перезаписуємо її
    fresh = await sheets.read_groups(sid, use_cache=False)
    current = {s["row"]: s for s in fresh["groups"].get(st["sheet"], [])}
    updates, skipped = [], []
    for r in changes:
        s = current.get(r)
        if not s or not sheets.name_matches(st["names"][r], s["name"]) or s["days"].get(st["day"]) != st["orig"].get(r):
            skipped.append(st["names"][r])
            continue
        new = st["state"][r]
        value = "" if new is None else (int(new) if float(new).is_integer() else new)
        updates.append((f"{sheets.quoted(st['sheet'])}!{col}{r}", value))
    await sheets.write_cells(sid, updates)
    marked = sum(1 for r in st["order"] if st["state"][r] is not None or st["locked"].get(r))
    msg = f"💾 Збережено в журнал: {len(updates)} змін. Було на тренуванні: {marked}."
    if skipped:
        msg += "\n⚠️ Не змінено (клітинку щойно редагували в таблиці): " + ", ".join(h(n) for n in skipped)
    await q.message.reply_text(msg, parse_mode=ParseMode.HTML)
    await _attend_open(q, context, st["sheet"], st["day"])


# =====================================================================
#                          /month — звіт за місяць
# =====================================================================

async def cmd_month(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _owner_only(update):
        return
    sid, data = await _load(update)
    if not sid:
        return
    text = month_report(data)
    kb = None
    try:
        import reports

        months = await reports.available_months(sid)
        if data.get("month"):
            kb = reports.month_keyboard(data["month"], months)
    except Exception as e:  # кнопки — не головне, звіт показуємо в будь-якому разі
        logger.warning("Кнопки місяців: %s", e)
    chunks = list(_chunks(text))
    for i, chunk in enumerate(chunks):
        await update.message.reply_text(chunk, parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                                        reply_markup=kb if i == len(chunks) - 1 else None)


def month_report(data: dict, debtors_only=False) -> str:
    month = data["month"]
    lines = [f"📊 <b>Журнал: {h(month_label(month))}</b>"]
    grand, grand_people = 0.0, 0
    debtors = []
    for title, students in data["groups"].items():
        total = sum(sheets.student_total(s) for s in students)
        visits = sum(sheets.student_visits(s) for s in students)
        paid = [s for s in students if sheets.student_total(s) > 0]
        unpaid = [s for s in students if is_subscription(s["kind"]) and sheets.student_total(s) == 0]
        debtors += [(title, s) for s in unpaid]
        grand += total
        grand_people += len(students)
        if not debtors_only:
            lines.append(
                f"\n<b>{h(sheets.group_label(title))}</b>: {len(students)} учн. · оплатили {len(paid)} · "
                f"{money(total)} грн · відвідувань {visits}"
            )
    if not debtors_only:
        lines.append(f"\n💰 <b>Разом: {money(grand)} грн</b> · учнів у журналі: {grand_people}")
    if debtors:
        lines.append(f"\n⚠️ <b>Абонемент ще не оплачено ({len(debtors)}):</b>")
        current = None
        for title, s in debtors:
            if title != current:
                current = title
                lines.append(f"<i>{h(sheets.group_label(title))}</i>")
            lines.append(f"• {h(s['name'])} — відвідувань: {sheets.student_visits(s)}")
    else:
        lines.append("\n✅ Усі учні з абонементом оплатили.")
    return "\n".join(lines)


def _chunks(text: str, limit=3800):
    chunk = ""
    for line in text.split("\n"):
        if len(chunk) + len(line) + 1 > limit:
            yield chunk
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        yield chunk


# =====================================================================
#                 Оплата з бота → запис у журнал
# =====================================================================

async def record_payment(bot, payment: dict, st: dict, admin_chat_id: int) -> str:
    """Після підтвердження оплати: записати суму в журнал. Повертає короткий підсумок для адміна."""
    if not journal_ready():
        return ""
    sid = await sheet_id()
    if not sid:
        return "\n📒 Журнал не підключено (/sheet) — внесіть оплату вручну."
    try:
        data = await sheets.read_groups(sid, use_cache=False)
        if not is_current_month(data["month"]):
            return f"\n📒 Журнал за {h(month_label(data['month']))} — не записано. Підключіть журнал цього місяця: /sheet"
        # 1) учень, якого батьки підключили і тренер підтвердив
        candidates = []
        for link in await db.user_student_links(payment["user_id"]):
            if sheets.name_matches(payment["student"], link["name"]):
                candidates = sheets.find_students(data, link["name"], link["sheet"])
                break
        # 2) пошук за ім'ям у всіх групах
        if not candidates:
            candidates = sheets.find_students(data, payment["student"])
        if len(candidates) == 1:
            return await _write_payment(sid, payment, st, candidates[0])
        # Кілька збігів або жодного — тренер обирає вручну
        options = candidates or sheets.suggest_students(data, payment["student"])
        rows = [[InlineKeyboardButton(f"📒 {sheets.group_label(s['sheet'])} · {s['name']}",
                                      callback_data=f"jw:{payment['id']}:{sheets.group_titles().index(s['sheet'])}:{s['row']}")]
                for s in options[:6]]
        rows.append([InlineKeyboardButton("🔎 Обрати учня вручну", callback_data=f"jp:{payment['id']}")])
        rows.append([InlineKeyboardButton("Не записувати в журнал", callback_data=f"jw:{payment['id']}:skip")])
        if candidates:
            why = "Знайдено кілька учнів. Оберіть рядок:"
        elif options:
            why = "Точного збігу в журналі немає. Схожі учні — оберіть рядок або знайдіть вручну:"
        else:
            why = "Учня з таким ім'ям у журналі не знайдено. Оберіть його вручну:"
        await bot.send_message(
            admin_chat_id,
            f"📒 Оплата #{payment['id']} ({h(payment['student'])}, {st['price']} грн): {why}",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )
        if not options:
            return "\n📒 Журнал: учня з таким ім'ям не знайдено — оберіть його вручну (повідомлення нижче)."
        return "\n📒 Журнал: оберіть рядок учня (повідомлення нижче)."
    except sheets.SheetError as e:
        return f"\n📒 Журнал: не записано — {h(str(e))}"
    except Exception as e:
        logger.error("Запис оплати в журнал: %s", e)
        return "\n📒 Журнал: не вдалося записати — внесіть оплату вручну."


async def _write_payment(sid, payment, st, student) -> str:
    if not await db.mark_payment_journal(payment["id"]):
        return "\n📒 Цю оплату вже записано в журнал."
    day = today_kyiv().day
    try:
        value = await sheets.add_payment(sid, student["sheet"], student["row"], student["name"], day, float(st["price"]))
    except Exception:
        await db.unmark_payment_journal(payment["id"])
        raise
    return (f"\n📒 Записано в журнал: {h(sheets.group_label(student['sheet']))} · {h(student['name'])}, "
            f"{day:02d} число — {money(value)} грн")


async def journal_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«🔎 Обрати учня вручну»: jp:<оплата> → групи; jp:<оплата>:<група> → учні групи (клік = запис у журнал)."""
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer("Лише для тренера", show_alert=True)
        return
    parts = q.data.split(":")
    pid = int(parts[1])
    payment = await db.get_payment(pid)
    if not payment or payment["status"] != "confirmed":
        await q.answer("Оплату не знайдено", show_alert=True)
        return
    head = f"📒 Оплата #{pid} ({h(payment['student'])}): "
    titles = sheets.group_titles()
    if len(parts) == 2:
        rows = [[InlineKeyboardButton(sheets.group_label(t), callback_data=f"jp:{pid}:{i}")]
                for i, t in enumerate(titles)]
        rows.append([InlineKeyboardButton("Не записувати в журнал", callback_data=f"jw:{pid}:skip")])
        await q.answer()
        await q.edit_message_text(head + "оберіть групу:", parse_mode=ParseMode.HTML,
                                  reply_markup=InlineKeyboardMarkup(rows))
        return
    try:
        gi = int(parts[2])
        title = titles[gi]
        sid = await sheet_id()
        data = await sheets.read_groups(sid)
    except (ValueError, IndexError):
        await q.answer("Групу не знайдено", show_alert=True)
        return
    except sheets.SheetError as e:
        await q.answer()
        await q.message.reply_text(f"⚠️ {e}")
        return
    students = sorted(data["groups"].get(title, []), key=lambda s: sheets.norm_name(s["name"]))
    if not students:
        await q.answer("У цій групі немає учнів", show_alert=True)
        return
    btns = [InlineKeyboardButton(s["name"][:30], callback_data=f"jw:{pid}:{gi}:{s['row']}") for s in students]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([InlineKeyboardButton("← Групи", callback_data=f"jp:{pid}"),
                 InlineKeyboardButton("Не записувати", callback_data=f"jw:{pid}:skip")])
    await q.answer()
    await q.edit_message_text(head + f"{h(sheets.group_label(title))} — оберіть учня:",
                              parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))


async def journal_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer("Лише для тренера", show_alert=True)
        return
    parts = q.data.split(":")
    payment = await db.get_payment(int(parts[1]))
    if not payment or payment["status"] != "confirmed":
        await q.answer("Оплату не знайдено", show_alert=True)
        return
    if parts[2] == "skip":
        await q.answer()
        await q.edit_message_text(f"{q.message.text_html}\n\n<b>Не записано в журнал.</b>", parse_mode=ParseMode.HTML)
        return
    st = next((t for t in config.SUBSCRIPTION_TYPES if t["key"] == payment["sub_type"]), None)
    try:
        sheet = sheets.group_titles()[int(parts[2])]
        row = int(parts[3])
        sid = await sheet_id()
        data = await sheets.read_groups(sid, use_cache=False)
        student = next((s for s in data["groups"].get(sheet, []) if s["row"] == row), None)
        if not student or not st:
            await q.answer("Рядок не знайдено — оновіть журнал", show_alert=True)
            return
        note = await _write_payment(sid, payment, st, student)
        await q.answer("Готово")
        await q.edit_message_text(f"{q.message.text_html}\n\n<b>{note.strip()}</b>", parse_mode=ParseMode.HTML)
    except sheets.SheetError as e:
        await q.answer()
        await q.message.reply_text(f"⚠️ {e}")


# =====================================================================
#              Підключення учня з журналу (батьки / учень)
# =====================================================================

async def link_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q:
        await q.answer()
        if q.data == "consent:link":
            await save_consent(update)
            try:
                await q.edit_message_reply_markup(None)
            except Exception:
                pass
    if not journal_ready() or not await sheet_id():
        await update.effective_message.reply_text("Підключення учнів з журналу зараз недоступне. Напишіть тренеру.")
        return ConversationHandler.END
    if not await has_consent(update.effective_user.id):
        await ask_consent(update, "link")
        return ConversationHandler.END
    context.user_data.clear()
    context.user_data["in_flow"] = True
    rows = [[InlineKeyboardButton(sheets.group_label(t), callback_data=f"jlg:{i}")]
            for i, t in enumerate(sheets.group_titles())]
    await update.effective_message.reply_text(
        "➕ <b>Підключення учня</b>\n\nУ якій групі займається учень?",
        parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))
    await update.effective_message.reply_text("…або ❌ Скасувати", reply_markup=CANCEL_KB)
    return LINK_GROUP


async def link_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    title = sheets.group_titles()[int(q.data.split(":")[1])]
    context.user_data["link_sheet"] = title
    await q.edit_message_text(f"Група: {sheets.group_label(title)}")
    await q.message.reply_text("Напишіть прізвище та ім'я учня — так, як його записав тренер.",
                               reply_markup=CANCEL_KB)
    return LINK_NAME


async def link_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = " ".join((update.message.text or "").split())
    sheet = context.user_data.get("link_sheet")
    if not sheet or not (2 <= len(name) <= 60):
        await update.message.reply_text("Напишіть, будь ласка, прізвище та ім'я учня.")
        return LINK_NAME
    try:
        data = await sheets.read_groups(await sheet_id())
    except sheets.SheetError:
        await update.message.reply_text("Не вдалося перевірити журнал. Спробуйте пізніше.", reply_markup=MAIN_MENU)
        context.user_data.clear()
        return ConversationHandler.END
    found = sheets.find_students(data, name, sheet)
    if not found:
        # Може, обрали не ту групу — шукаємо точний збіг в інших
        other = [(t, s) for t in data["groups"] for s in sheets.find_students(data, name, t) if t != sheet]
        if len(other) == 1:
            sheet, found = other[0][0], [other[0][1]]
    if not found:
        cands = [s for s in sheets.suggest_students(data, name, sheet, limit=3)
                 if sheets.similar(name, s["name"]) >= LINK_SUGGEST]
        if cands:
            context.user_data["link_cands"] = [s["name"] for s in cands]
            rows = [[InlineKeyboardButton(f"✅ {s['name']}", callback_data=f"jlp:{i}")]
                    for i, s in enumerate(cands)]
            await update.message.reply_text(
                "Точного збігу немає. Можливо, це:", reply_markup=InlineKeyboardMarkup(rows))
            await update.message.reply_text("Якщо нікого з них — напишіть прізвище та ім'я ще раз.",
                                            reply_markup=CANCEL_KB)
            return LINK_NAME
        # Інших імен не показуємо — це персональні дані інших учнів
        await update.message.reply_text(
            "Не знайшли такого учня в цій групі. Перевірте написання (прізвище та ім'я) "
            "або напишіть тренеру @Denis_Bukhtarov.", reply_markup=CANCEL_KB)
        return LINK_NAME
    return await _link_request(context, update.effective_user, update.message, sheet, found[0]["name"])


async def link_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    cands = context.user_data.get("link_cands") or []
    sheet = context.user_data.get("link_sheet")
    i = int(q.data.split(":")[1])
    if not sheet or i >= len(cands):
        await q.edit_message_reply_markup(None)
        await q.message.reply_text("Напишіть, будь ласка, прізвище та ім'я учня.", reply_markup=CANCEL_KB)
        return LINK_NAME
    await q.edit_message_text(f"Учень: {h(cands[i])}", parse_mode=ParseMode.HTML)
    return await _link_request(context, q.from_user, q.message, sheet, cands[i])


async def _link_request(context, u, message, sheet: str, student_name: str):
    link = await db.add_student_link(u.id, sheet, student_name)
    context.user_data.clear()
    if link["status"] == "approved":
        await message.reply_text("✅ Цього учня вже підключено. Дивіться: 🎫 Мій абонемент", reply_markup=MAIN_MENU)
        return ConversationHandler.END
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Підтвердити", callback_data=f"jla:{link['id']}:ok"),
        InlineKeyboardButton("❌ Відхилити", callback_data=f"jla:{link['id']}:no"),
    ]])
    await notify_admins(
        context.bot,
        f"👨‍👩‍👧 <b>Запит на підключення учня</b>\n\n{h(sheets.group_label(sheet))} · <b>{h(student_name)}</b>\n"
        f"Хто: {user_link(u.id, u.full_name, u.username)}\n\n"
        "Після підтвердження ця людина бачитиме оплати й відвідування учня та отримуватиме нагадування.",
        reply_markup=kb,
    )
    await message.reply_text(
        "📨 Запит надіслано тренеру. Після підтвердження дані учня з'являться в «🎫 Мій абонемент».",
        reply_markup=MAIN_MENU)
    return ConversationHandler.END


async def link_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.effective_message.reply_text("Скасовано.", reply_markup=MAIN_MENU)
    return ConversationHandler.END


async def link_menu_interrupt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from flows import FLOW_BUTTONS

    if (update.effective_message.text or "") not in FLOW_BUTTONS:
        context.user_data.clear()
    return ConversationHandler.END


async def link_decision(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer("Лише для тренера", show_alert=True)
        return
    _, lid, action = q.data.split(":")
    link = await db.set_student_link_status(int(lid), "approved" if action == "ok" else "rejected")
    if not link:
        await q.answer("Запит уже оброблено")
        await q.edit_message_reply_markup(None)
        return
    await q.answer("Готово")
    mark = "✅ Підтверджено" if action == "ok" else "❌ Відхилено"
    await q.edit_message_text(f"{q.message.text_html}\n\n<b>{mark}</b>", parse_mode=ParseMode.HTML)
    if action == "ok":
        await send_user(context.bot, link["user_id"],
                        f"✅ Учня <b>{h(link['name'])}</b> підключено. Оплати й відвідування — у «🎫 Мій абонемент».")
    else:
        await send_user(context.bot, link["user_id"],
                        f"Запит на підключення учня {h(link['name'])} не підтверджено. Напишіть тренеру @Denis_Bukhtarov.")


async def unlink(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await db.delete_student_link(int(q.data.split(":")[1]), q.from_user.id)
    await q.answer("Учня відключено")
    await q.edit_message_reply_markup(None)


def link_conversation():
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(link_start, pattern=r"^(jl:start|consent:link)$"),
                      CommandHandler("link", link_start, filters=PRIVATE),
                      MessageHandler(PRIVATE & filters.Regex(r"^/start link$"), link_start)],
        states={
            LINK_GROUP: [CallbackQueryHandler(link_group, pattern=r"^jlg:\d+$")],
            LINK_NAME: [MessageHandler(PRIVATE & NOT_MENU & filters.TEXT, link_name),
                        CallbackQueryHandler(link_pick, pattern=r"^jlp:\d+$")],
        },
        fallbacks=[
            CommandHandler("cancel", link_cancel),
            MessageHandler(filters.Text([CANCEL_TEXT]), link_cancel),
            MessageHandler(filters.Text(MENU_TEXTS), link_menu_interrupt),
        ],
        allow_reentry=True,
        name="link_student",
    )


# =====================================================================
#                 «Мій абонемент»: дані з журналу
# =====================================================================

async def my_journal(user_id: int):
    """Текст і кнопки для «Мій абонемент» (None, якщо журнал не підключено)."""
    if not journal_ready():
        return None, None
    sid = await sheet_id()
    if not sid:
        return None, None
    links = await db.user_student_links(user_id, approved_only=False)
    add_btn = [InlineKeyboardButton("➕ Підключити учня з журналу", callback_data="jl:start")]
    if not links:
        return ("📒 Підключіть учня з журналу клубу — тут з'являться оплати й відвідування за місяць.",
                InlineKeyboardMarkup([add_btn]))
    try:
        data = await sheets.read_groups(sid)
    except sheets.SheetError:
        return "📒 Журнал тимчасово недоступний.", None
    month = data["month"]
    lines = [f"📒 <b>Журнал клубу — {h(month_label(month))}</b>"]
    buttons = []
    for link in links:
        if link["status"] == "pending":
            lines.append(f"\n⏳ {h(link['name'])} — чекає підтвердження тренера")
            continue
        if link["status"] != "approved":
            continue
        found = sheets.find_students(data, link["name"], link["sheet"])
        if not found:
            lines.append(f"\n❔ {h(link['name'])} — у журналі цього місяця не знайдено")
            continue
        s = found[0]
        total = sheets.student_total(s)
        pays = [f"{d:02d}.{month[1]:02d} — {money(v)} грн" for d, v in sorted(s["days"].items()) if v > 0] if month else []
        lines.append(f"\n<b>{h(s['name'])}</b> · {h(sheets.group_label(s['sheet']))}")
        lines.append(f"Відвідувань: {sheets.student_visits(s)}")
        if pays:
            lines.append("Оплати: " + "; ".join(pays))
        if is_subscription(s["kind"]):
            lines.append("✅ Абонемент за місяць оплачено" if total > 0 else
                         f"⚠️ Абонемент за {h(MONTHS[month[1]] if month else 'місяць')} ще не оплачено")
        try:
            import ranks

            lines += await ranks.student_ranks_text(s["name"])
        except Exception as e:
            logger.warning("Звання для «Мій абонемент»: %s", e)
        buttons.append([InlineKeyboardButton(f"Відключити {link['name'][:20]}", callback_data=f"jlu:{link['id']}")])
    if any(l["status"] == "approved" for l in links):
        buttons.append([InlineKeyboardButton("🙅 Сьогодні не прийде", callback_data="ab:start")])
    buttons.append(add_btn)
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


# =====================================================================
#                 Нагадування: абонемент не оплачено (з tick)
# =====================================================================

async def debt_reminders(bot) -> int:
    day = int(getattr(config, "DEBT_REMIND_DAY", 0) or 0)
    if day <= 0 or not journal_ready():
        return 0
    now = now_kyiv()
    if now.day < day or not (config.MORNING_HOUR <= now.hour < 21):
        return 0
    sid = await sheet_id()
    if not sid:
        return 0
    links = await db.approved_student_links()
    if not links:
        return 0
    data = await sheets.read_groups(sid)
    if not is_current_month(data["month"]):
        return 0
    sent = 0
    for link in links:
        found = sheets.find_students(data, link["name"], link["sheet"])
        if not found or not is_subscription(found[0]["kind"]) or sheets.student_total(found[0]) > 0:
            continue
        if not await db.once(f"debt:{now.year}-{now.month:02d}:{link['id']}"):
            continue
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Я оплатив", callback_data="menu:pay")]])
        if await send_user(bot, link["user_id"],
                           f"🎫 Абонемент за {MONTHS[now.month]} для <b>{h(link['name'])}</b> ще не оплачено.\n\n"
                           "Оплатити: 🧾 Реквізити → оплата → ✅ Я оплатив. Якщо вже оплатили готівкою — "
                           "не зважайте, тренер внесе оплату.", reply_markup=kb):
            sent += 1
    return sent


def register(app):
    app.add_handler(link_conversation(), group=GROUP_LINK)
    app.add_handler(CommandHandler("sheet", cmd_sheet))
    app.add_handler(CommandHandler("attend", cmd_attend))
    app.add_handler(CommandHandler("month", cmd_month))
    app.add_handler(CallbackQueryHandler(attend_callback, pattern=r"^att:"))
    app.add_handler(CallbackQueryHandler(journal_choice, pattern=r"^jw:\d+:"))
    app.add_handler(CallbackQueryHandler(journal_pick, pattern=r"^jp:\d+(:\d+)?$"))
    app.add_handler(CallbackQueryHandler(link_decision, pattern=r"^jla:\d+:(ok|no)$"))
    app.add_handler(CallbackQueryHandler(unlink, pattern=r"^jlu:\d+$"))
