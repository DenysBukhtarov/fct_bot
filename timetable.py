# -*- coding: utf-8 -*-
"""
Розклад груп журналу і скасування тренувань.

Розклад — config.SHEET_SCHEDULE (назва аркуша → дні й час).
Для тренера (ADMIN_IDS, в особистих):
  /off — скасувати тренування групи на конкретний день: бот сам повідомить підключених батьків/учнів
         (і, за бажанням, напише в групу Telegram). Там же — список скасувань і «↩️ Повернути».
Скасований день не приймає QR-відмітку і не потрапляє в табель.
"""

import logging
from datetime import date, datetime, time, timedelta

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
    CANCEL_KB,
    CANCEL_TEXT,
    KYIV,
    MAIN_MENU,
    MENU_TEXTS,
    WEEKDAYS,
    h,
    is_owner,
    send_user,
    today_kyiv,
)

logger = logging.getLogger(__name__)


def _needs(key):
    """Якщо дані діалогу зникли (інший діалог очистив їх) — тихо завершуємо цей діалог."""
    import functools

    def wrap(fn):
        @functools.wraps(fn)
        async def inner(update, context):
            if not isinstance(context.user_data.get(key), dict):
                if update.callback_query:
                    await update.callback_query.answer("Дію завершено — почніть знову")
                return ConversationHandler.END
            return await fn(update, context)
        return inner
    return wrap

PRIVATE = filters.ChatType.PRIVATE
NOT_MENU = ~filters.Text(MENU_TEXTS + [CANCEL_TEXT]) & ~filters.COMMAND
OFF_GROUP, OFF_DAY, OFF_REASON, OFF_CONFIRM = range(300, 304)
GROUP_OFF = 7


# =====================================================================
#                              Розклад
# =====================================================================

def sched(sheet: str) -> dict | None:
    return config.SHEET_SCHEDULE.get(sheet)


def _t(hhmm: str) -> time:
    hh, mm = hhmm.split(":")
    return time(int(hh), int(mm))


def trains_on(sheet: str, day: date) -> bool:
    s = sched(sheet)
    return bool(s) and day.weekday() in s["days"]


def window(sheet: str, day: date):
    """(початок, кінець) тренування групи цього дня за Києвом або None."""
    if not trains_on(sheet, day):
        return None
    s = sched(sheet)
    return (datetime.combine(day, _t(s["start"]), KYIV), datetime.combine(day, _t(s["end"]), KYIV))


def checkin_open(sheet: str, now: datetime) -> bool:
    w = window(sheet, now.date())
    if not w:
        return False
    return (w[0] - timedelta(minutes=config.CHECKIN_EARLY_MIN)) <= now <= (
        w[1] + timedelta(minutes=config.CHECKIN_LATE_MIN))


def time_label(sheet: str) -> str:
    s = sched(sheet)
    return f"{s['start']}–{s['end']}" if s else ""


def days_label(sheet: str) -> str:
    s = sched(sheet)
    if not s:
        return ""
    d = sorted(s["days"])
    if d == list(range(d[0], d[-1] + 1)) and len(d) > 2:
        return f"{WEEKDAYS[d[0]]}–{WEEKDAYS[d[-1]]}"
    return ", ".join(WEEKDAYS[i] for i in d)


def describe(sheet: str) -> str:
    return f"{days_label(sheet)} {time_label(sheet)}".strip()


def training_days(sheet: str, year: int, month: int) -> list[int]:
    s = sched(sheet)
    if not s:
        return []
    out, d = [], date(year, month, 1)
    while d.month == month:
        if d.weekday() in s["days"]:
            out.append(d.day)
        d += timedelta(days=1)
    return out


def fmt_short(d: date) -> str:
    return f"{WEEKDAYS[d.weekday()]} {d.strftime('%d.%m')}"


async def cancelled_days(sheet: str, year: int, month: int) -> set[int]:
    if not db.enabled():
        return set()
    start = date(year, month, 1)
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    rows = await db.cancellations_between(start, end)
    return {r["day"].day for r in rows if r["sheet"] == sheet}


async def upcoming_cancellations_text(days=14) -> str:
    """Рядок для «📅 Розклад»: найближчі скасування (порожній, якщо їх немає)."""
    if not db.enabled():
        return ""
    try:
        t = today_kyiv()
        rows = await db.cancellations_between(t, t + timedelta(days=days))
    except Exception:
        return ""
    if not rows:
        return ""
    lines = ["⚠️ <b>Скасовані тренування:</b>"]
    for r in rows:
        why = f" — {h(r['reason'])}" if r.get("reason") else ""
        lines.append(f"• {fmt_short(r['day'])} · {h(sheets.group_label(r['sheet']))}{why}")
    return "\n".join(lines)


# =====================================================================
#                      /off — скасування тренувань
# =====================================================================

async def off_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not u or not is_owner(u.id) or update.effective_chat.type != "private":
        return
    if not db.enabled():
        await update.message.reply_text("Потрібна база даних (DATABASE_URL).")
        return
    text, kb = await _off_overview()
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def _off_overview():
    t = today_kyiv()
    rows = await db.cancellations_between(t, t + timedelta(days=60))
    lines = ["🚫 <b>Скасування тренувань</b>", ""]
    buttons = []
    if rows:
        lines.append("Заплановані скасування:")
        for r in rows:
            why = f" — {h(r['reason'])}" if r.get("reason") else ""
            lines.append(f"• {fmt_short(r['day'])} · {h(sheets.group_label(r['sheet']))}{why}")
            buttons.append([InlineKeyboardButton(
                f"↩️ Повернути {r['day'].strftime('%d.%m')} {sheets.group_label(r['sheet'])}",
                callback_data=f"off:r:{r['id']}")])
    else:
        lines.append("Скасувань немає — усі тренування за розкладом.")
    buttons.insert(0, [InlineKeyboardButton("➕ Скасувати тренування", callback_data="off:new")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


async def off_new(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer("Лише для тренера", show_alert=True)
        return ConversationHandler.END
    await q.answer()
    context.user_data.clear()
    context.user_data["in_flow"] = True
    context.user_data["off"] = {}
    rows = [[InlineKeyboardButton(f"{sheets.group_label(t)} · {describe(t)}", callback_data=f"offg:{i}")]
            for i, t in enumerate(sheets.group_titles()) if sched(t)]
    rows.append([InlineKeyboardButton("Усі групи", callback_data="offg:all")])
    rows.append([InlineKeyboardButton("✖️ Скасувати дію", callback_data="offg:x")])
    await q.message.reply_text("Яку групу скасувати?", reply_markup=InlineKeyboardMarkup(rows))
    return OFF_GROUP


async def off_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    arg = q.data.split(":")[1]
    if arg == "x":
        context.user_data.clear()
        await q.edit_message_text("Нічого не змінено.")
        return ConversationHandler.END
    titles = [t for t in sheets.group_titles() if sched(t)] if arg == "all" else [sheets.group_titles()[int(arg)]]
    context.user_data["off"] = {"sheets": titles}
    t = today_kyiv()
    days, d = [], t
    while len(days) < 12 and d <= t + timedelta(days=45):
        if any(trains_on(s, d) for s in titles):
            days.append(d)
        d += timedelta(days=1)
    label = "усі групи" if arg == "all" else sheets.group_label(titles[0])
    rows, row = [], []
    for d in days:
        row.append(InlineKeyboardButton(fmt_short(d), callback_data=f"offd:{d.isoformat()}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("✖️ Скасувати дію", callback_data="offd:x")])
    await q.edit_message_text(f"Група: {h(label)}\nЯкого дня скасувати тренування?",
                              parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))
    return OFF_DAY


async def off_day(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    arg = q.data.split(":", 1)[1]
    st = context.user_data.get("off")
    if arg == "x" or not st:
        context.user_data.clear()
        await q.edit_message_text("Нічого не змінено.")
        return ConversationHandler.END
    day = date.fromisoformat(arg)
    st["day"] = day
    st["sheets"] = [s for s in st["sheets"] if trains_on(s, day)]
    await q.edit_message_text(f"День: {fmt_short(day)}")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Без причини", callback_data="offn")]])
    await q.message.reply_text(
        "Напишіть причину або що замість тренування (наприклад: «змагання в Івано-Франківську», "
        "«перенесено на суботу 10:00») — або натисніть «Без причини».", reply_markup=kb)
    await q.message.reply_text("…або ❌ Скасувати", reply_markup=CANCEL_KB)
    return OFF_REASON


@_needs("off")
async def off_reason_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    reason = " ".join((update.message.text or "").split())[:200]
    context.user_data["off"]["reason"] = reason or None
    return await _off_preview(update.message, context)


@_needs("off")
async def off_reason_none(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    context.user_data["off"]["reason"] = None
    await q.edit_message_reply_markup(None)
    return await _off_preview(q.message, context)


async def _recipients(sheets_list: list[str]) -> list[int]:
    links = await db.links_for_sheets(sheets_list)
    return sorted({l["user_id"] for l in links})


def _off_text(st: dict) -> str:
    day = st["day"]
    lines = ["🚫 <b>Тренування скасовано</b>", ""]
    for s in st["sheets"]:
        lines.append(f"• {h(sheets.group_label(s))} — {fmt_short(day)}, {time_label(s)}")
    if st.get("reason"):
        lines += ["", f"Причина: {h(st['reason'])}"]
    return "\n".join(lines)


async def _off_preview(message, context):
    st = context.user_data["off"]
    users = await _recipients(st["sheets"])
    groups = await db.group_ids()
    st["users"] = len(users)
    text = (_off_text(st) + "\n\n" +
            f"Повідомлення отримають підключені в боті батьки/учні: <b>{len(users)}</b>.")
    rows = [[InlineKeyboardButton("✅ Скасувати й повідомити", callback_data="offok:p")]]
    if groups:
        rows.append([InlineKeyboardButton("✅ + написати в групу Telegram", callback_data="offok:pg")])
    rows.append([InlineKeyboardButton("✖️ Не скасовувати", callback_data="offok:x")])
    await message.reply_text("Перевірте:", reply_markup=MAIN_MENU)
    await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))
    return OFF_CONFIRM


async def off_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    arg = q.data.split(":")[1]
    st = context.user_data.get("off")
    context.user_data.clear()
    if arg == "x" or not st:
        await q.edit_message_text("Нічого не змінено.")
        return ConversationHandler.END
    added = [s for s in st["sheets"] if await db.add_cancellation(s, st["day"], st.get("reason"))]
    if not added:
        await q.edit_message_text("Це тренування вже скасоване.")
        return ConversationHandler.END
    st["sheets"] = added
    text = _off_text(st)
    sent = 0
    for uid in await _recipients(added):
        if await send_user(context.bot, uid, text):
            sent += 1
    posted = 0
    if arg == "pg":
        for chat_id in await db.group_ids():
            try:
                await context.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)
                posted += 1
            except Exception as e:
                logger.warning("Скасування в групу %s не надіслано: %s", chat_id, e)
    note = f"\n\n✅ Скасовано. Повідомлено: {sent}" + (f", груп Telegram: {posted}" if arg == "pg" else "")
    await q.edit_message_text(text + note, parse_mode=ParseMode.HTML)
    return ConversationHandler.END


async def off_restore(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer("Лише для тренера", show_alert=True)
        return
    row = await db.remove_cancellation(int(q.data.split(":")[2]))
    if not row:
        await q.answer("Уже повернуто")
        return
    await q.answer("Повернуто")
    text = (f"✅ <b>Тренування відбудеться</b>\n\n{h(sheets.group_label(row['sheet']))} — "
            f"{fmt_short(row['day'])}, {time_label(row['sheet'])}. Скасування відмінено.")
    sent = 0
    for uid in await _recipients([row["sheet"]]):
        if await send_user(context.bot, uid, text):
            sent += 1
    overview, kb = await _off_overview()
    await q.edit_message_text(overview, parse_mode=ParseMode.HTML, reply_markup=kb)
    await q.message.reply_text(f"↩️ Повернуто: {h(sheets.group_label(row['sheet']))}, {fmt_short(row['day'])}. "
                               f"Повідомлено: {sent}.", parse_mode=ParseMode.HTML)


async def off_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.effective_message.reply_text("Скасовано.", reply_markup=MAIN_MENU)
    return ConversationHandler.END


async def off_menu_interrupt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from flows import FLOW_BUTTONS

    if (update.effective_message.text or "") not in FLOW_BUTTONS:
        context.user_data.clear()
    return ConversationHandler.END


def off_conversation():
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(off_new, pattern=r"^off:new$")],
        states={
            OFF_GROUP: [CallbackQueryHandler(off_group, pattern=r"^offg:")],
            OFF_DAY: [CallbackQueryHandler(off_day, pattern=r"^offd:")],
            OFF_REASON: [
                CallbackQueryHandler(off_reason_none, pattern=r"^offn$"),
                MessageHandler(PRIVATE & NOT_MENU & filters.TEXT, off_reason_text),
            ],
            OFF_CONFIRM: [CallbackQueryHandler(off_confirm, pattern=r"^offok:")],
        },
        fallbacks=[
            CommandHandler("cancel", off_cancel),
            MessageHandler(filters.Text([CANCEL_TEXT]), off_cancel),
            MessageHandler(filters.Text(MENU_TEXTS), off_menu_interrupt),
        ],
        allow_reentry=True,
        name="off_training",
    )


def register(app):
    app.add_handler(off_conversation(), group=GROUP_OFF)
    app.add_handler(CommandHandler("off", off_cmd))
    app.add_handler(CallbackQueryHandler(off_restore, pattern=r"^off:r:\d+$"))
