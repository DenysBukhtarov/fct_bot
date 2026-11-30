# -*- coding: utf-8 -*-
"""
Атестації: пояси кікбоксингу, праджіади Muay Thai, спортивні розряди (config.RANK_SYSTEMS).

Тренер (/rank): група → учень → картка (поточні звання, історія, наступна атестація)
  ➕ Нова атестація: система → ступінь (або свій текст) → дата → коли наступна (+3/+6/+12 міс.)
  Після збереження бот вітає підключених батьків/учня.
  📅 Найближчі атестації — хто має атестуватись найближчим часом (і прострочені).
Щопонеділка бот нагадує тренеру про атестації на наступні ATTEST_REMIND_DAYS днів.
Батьки бачать звання учня в «🎫 Мій абонемент».
"""

import logging
from datetime import date, timedelta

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
import journal
import sheets
from common import CANCEL_KB, CANCEL_TEXT, MAIN_MENU, MENU_TEXTS, fmt_date, h, is_owner, notify_admins, \
    now_kyiv, send_user, today_kyiv
from comps import parse_day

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
A_SYSTEM, A_RANK, A_DAY, A_NEXT = range(500, 504)
GROUP_RANK = 10


def system_title(key: str) -> str:
    for k, title, _ in config.RANK_SYSTEMS:
        if k == key:
            return title
    return key


def system_ranks(key: str) -> list[str]:
    for k, _, ranks in config.RANK_SYSTEMS:
        if k == key:
            return ranks
    return []


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    import calendar

    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def ranks_lines(rows: list[dict]) -> list[str]:
    """Поточні звання (останній запис у кожній системі)."""
    latest = {}
    for r in sorted(rows, key=lambda x: (x["day"], x["id"])):
        latest[r["system"]] = r
    out = []
    for key, title, _ in config.RANK_SYSTEMS:
        r = latest.pop(key, None)
        if r:
            nxt = f" · наступна: {fmt_date(r['next_day'])}" if r.get("next_day") else ""
            out.append(f"{title.split(' ', 1)[0]} {h(r['rank'])} (з {fmt_date(r['day'])}){nxt}")
    for r in latest.values():
        out.append(f"• {h(r['rank'])} (з {fmt_date(r['day'])})")
    return out


async def _student_rows(sheet_idx: int):
    sid = await journal.sheet_id()
    data = await sheets.read_groups(sid)
    title = sheets.group_titles()[sheet_idx]
    return title, data["groups"].get(title, [])


# =====================================================================
#                      /rank — перегляд
# =====================================================================

async def rank_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not u or not is_owner(u.id) or update.effective_chat.type != "private":
        return
    if not journal.journal_ready() or not await journal.sheet_id():
        await update.message.reply_text("Журнал не підключено: /sheet <посилання>")
        return
    await update.message.reply_text("🥋 <b>Атестації</b>\n\nОберіть групу:", parse_mode=ParseMode.HTML,
                                    reply_markup=_groups_kb())


def _groups_kb():
    rows = [[InlineKeyboardButton(sheets.group_label(t), callback_data=f"rk:g:{i}")]
            for i, t in enumerate(sheets.group_titles())]
    rows.append([InlineKeyboardButton("📅 Найближчі атестації", callback_data="rk:due")])
    return InlineKeyboardMarkup(rows)


async def _student_card(name: str, sheet: str, gi: int, row: int):
    rows = await db.ranks_of(name)
    lines = [f"🥋 <b>{h(name)}</b> · {h(sheets.group_label(sheet))}", ""]
    cur = ranks_lines(rows)
    lines += cur if cur else ["Звань ще немає."]
    if rows:
        lines += ["", "<b>Історія:</b>"]
        for r in rows[:8]:
            lines.append(f"• {fmt_date(r['day'])} — {h(r['rank'])}")
    kb = [[InlineKeyboardButton("➕ Нова атестація", callback_data=f"rk:a:{gi}:{row}")]]
    if rows:
        kb.append([InlineKeyboardButton(f"🗑 Видалити запис «{rows[0]['rank'][:20]}»",
                                        callback_data=f"rk:del:{rows[0]['id']}:{gi}:{row}")])
    kb.append([InlineKeyboardButton("⬅ До групи", callback_data=f"rk:g:{gi}")])
    return "\n".join(lines), InlineKeyboardMarkup(kb)


async def rank_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer("Лише для тренера", show_alert=True)
        return
    parts = q.data.split(":")
    action = parts[1]
    try:
        if action == "home":
            await q.answer()
            await q.edit_message_text("🥋 <b>Атестації</b>\n\nОберіть групу:", parse_mode=ParseMode.HTML,
                                      reply_markup=_groups_kb())
            return
        if action == "g":
            await q.answer()
            gi = int(parts[2])
            title, students = await _student_rows(gi)
            current = {}
            for r in await db.current_ranks():
                current.setdefault(r["name"], []).append(r)
            rows, row = [], []
            lines = [f"🥋 <b>{h(sheets.group_label(title))}</b> — звання", ""]
            for s in students:
                mine = current.get(s["name"], [])
                short = ", ".join(r["rank"].split(" — ")[0] for r in mine)
                lines.append(f"• {h(s['name'])}" + (f" — {h(short)}" if short else ""))
                label = s["name"] if len(s["name"]) <= 20 else s["name"][:19] + "…"
                row.append(InlineKeyboardButton(label, callback_data=f"rk:s:{gi}:{s['row']}"))
                if len(row) == 2:
                    rows.append(row)
                    row = []
            if row:
                rows.append(row)
            rows.append([InlineKeyboardButton("⬅ Групи", callback_data="rk:home")])
            text = "\n".join(lines)
            if len(text) > 3900:
                text = text[:3900] + "…"
            await q.edit_message_text(text + "\n\nОберіть учня:", parse_mode=ParseMode.HTML,
                                      reply_markup=InlineKeyboardMarkup(rows))
            return
        if action == "s":
            await q.answer()
            gi, row = int(parts[2]), int(parts[3])
            title, students = await _student_rows(gi)
            s = next((x for x in students if x["row"] == row), None)
            if not s:
                await q.edit_message_text("Учня не знайдено — журнал змінився. /rank")
                return
            text, kb = await _student_card(s["name"], title, gi, row)
            await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return
        if action == "del":
            rid, gi, row = int(parts[2]), int(parts[3]), int(parts[4])
            r = await db.delete_rank(rid)
            await q.answer("Видалено" if r else "Уже видалено")
            if r:
                text, kb = await _student_card(r["name"], r["sheet"], gi, row)
                await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return
        if action == "due":
            await q.answer()
            until = today_kyiv() + timedelta(days=60)
            due = await db.attestations_due(until)
            lines = ["📅 <b>Найближчі атестації</b> (60 днів і прострочені)", ""]
            today = today_kyiv()
            for r in due:
                mark = "⚠️ " if r["next_day"] < today else ""
                lines.append(f"{mark}{fmt_date(r['next_day'])} — {h(r['name'])} ({h(sheets.group_label(r['sheet']))}): "
                             f"зараз {h(r['rank'])}")
            if not due:
                lines.append("Немає запланованих атестацій.")
            await q.edit_message_text("\n".join(lines), parse_mode=ParseMode.HTML,
                                      reply_markup=InlineKeyboardMarkup(
                                          [[InlineKeyboardButton("⬅ Групи", callback_data="rk:home")]]))
            return
    except sheets.SheetError as e:
        await q.answer()
        await q.message.reply_text(f"⚠️ {e}")


# =====================================================================
#                ➕ Нова атестація (діалог тренера)
# =====================================================================

async def add_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer("Лише для тренера", show_alert=True)
        return ConversationHandler.END
    await q.answer()
    if not q.data:
        return ConversationHandler.END
    _, _, gi, row = q.data.split(":")
    try:
        title, students = await _student_rows(int(gi))
    except sheets.SheetError as e:
        await q.message.reply_text(f"⚠️ {e}")
        return ConversationHandler.END
    s = next((x for x in students if x["row"] == int(row)), None)
    if not s:
        await q.message.reply_text("Учня не знайдено — журнал змінився. /rank")
        return ConversationHandler.END
    context.user_data.clear()
    context.user_data["in_flow"] = True
    context.user_data["rk"] = {"name": s["name"], "sheet": title, "gi": int(gi), "row": int(row)}
    rows = [[InlineKeyboardButton(t, callback_data=f"rky:{k}")] for k, t, _ in config.RANK_SYSTEMS]
    await q.message.reply_text(f"➕ Атестація: <b>{h(s['name'])}</b>\n\nЩо присвоюємо?", parse_mode=ParseMode.HTML,
                               reply_markup=InlineKeyboardMarkup(rows))
    await q.message.reply_text("…або ❌ Скасувати", reply_markup=CANCEL_KB)
    return A_SYSTEM


@_needs("rk")
async def add_system(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    key = q.data.split(":")[1]
    st = context.user_data["rk"]
    st["system"] = key
    ranks = system_ranks(key)
    existing = [r for r in await db.ranks_of(st["name"]) if r["system"] == key]
    current = existing[0]["rank"] if existing else None
    rows, row = [], []
    for i, r in enumerate(ranks):
        row.append(InlineKeyboardButton(("• " if r == current else "") + r, callback_data=f"rkr:{i}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("✍️ Інше (написати)", callback_data="rkr:custom")])
    note = f"\nЗараз: {h(current)}" if current else ""
    await q.edit_message_text(f"{h(system_title(key))} для {h(st['name'])}{note}\n\nОберіть ступінь:",
                              parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))
    return A_RANK


async def _ask_day(message):
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"Сьогодні ({today_kyiv().strftime('%d.%m.%Y')})",
                                                     callback_data="rkd:today")]])
    await message.reply_text("Дата атестації? Натисніть «Сьогодні» або напишіть дату (наприклад 28.11.2026).",
                             reply_markup=kb)
    return A_DAY


@_needs("rk")
async def add_rank_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    arg = q.data.split(":")[1]
    st = context.user_data["rk"]
    if arg == "custom":
        await q.edit_message_text("Напишіть звання текстом (наприклад: «Синій пояс з коричневою смужкою»).")
        st["custom"] = True
        return A_RANK
    st["rank"] = system_ranks(st["system"])[int(arg)]
    await q.edit_message_text(f"Звання: {h(st['rank'])}", parse_mode=ParseMode.HTML)
    return await _ask_day(q.message)


@_needs("rk")
async def add_rank_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    st = context.user_data["rk"]
    if not st.get("custom"):
        await update.message.reply_text("Оберіть ступінь кнопкою вище або «✍️ Інше».")
        return A_RANK
    t = " ".join((update.message.text or "").split())
    if not 2 <= len(t) <= 80:
        await update.message.reply_text("Звання — від 2 до 80 символів.")
        return A_RANK
    st["rank"] = t
    return await _ask_day(update.message)


async def _ask_next(message, context):
    st = context.user_data["rk"]
    d = st["day"]
    rows = [[InlineKeyboardButton(f"+{n} міс. ({fmt_date(add_months(d, n))})", callback_data=f"rkn:{n}")]
            for n in (3, 6, 12)]
    rows.append([InlineKeyboardButton("Без нагадування", callback_data="rkn:0")])
    await message.reply_text("Коли наступна атестація? (тренер отримає нагадування)",
                             reply_markup=InlineKeyboardMarkup(rows))
    return A_NEXT


@_needs("rk")
async def add_day_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    context.user_data["rk"]["day"] = today_kyiv()
    await q.edit_message_reply_markup(None)
    return await _ask_next(q.message, context)


@_needs("rk")
async def add_day_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    today = today_kyiv()
    d = parse_day(text, today)
    if d and d > today + timedelta(days=60) and text.count(".") + text.count("/") + text.count("-") < 2:
        d = d.replace(year=d.year - 1)  # «28.11» без року — минулий раз, а не наступний рік
    if not d or d > today + timedelta(days=60):
        await update.message.reply_text("Напишіть дату, наприклад 28.11.2026.")
        return A_DAY
    context.user_data["rk"]["day"] = d
    return await _ask_next(update.message, context)


async def add_next(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    n = int(q.data.split(":")[1])
    st = context.user_data.get("rk")
    context.user_data.clear()
    if not st:
        return ConversationHandler.END
    nxt = add_months(st["day"], n) if n else None
    r = await db.add_rank(st["sheet"], st["name"], st["system"], st["rank"], st["day"], nxt)
    await q.edit_message_reply_markup(None)
    # Привітання підключеним батькам / учню
    sent = 0
    for link in await db.links_for_sheets([st["sheet"]]):
        if sheets.name_matches(link["name"], st["name"]):
            if await send_user(context.bot, link["user_id"],
                               f"🎉 <b>Вітаємо!</b>\n\n{h(st['name'])} — {h(st['rank'])} "
                               f"({fmt_date(st['day'])}).\nТак тримати! 🥊"):
                sent += 1
    await q.message.reply_text(
        f"✅ Збережено: {h(st['name'])} — {h(st['rank'])}, {fmt_date(st['day'])}"
        + (f"\nНаступна атестація: {fmt_date(nxt)}" if nxt else "")
        + (f"\nПривітання надіслано: {sent}" if sent else ""), parse_mode=ParseMode.HTML, reply_markup=MAIN_MENU)
    text, kb = await _student_card(r["name"], r["sheet"], st["gi"], st["row"])
    await q.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    return ConversationHandler.END


async def add_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.effective_message.reply_text("Скасовано.", reply_markup=MAIN_MENU)
    return ConversationHandler.END


async def add_menu_interrupt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from flows import FLOW_BUTTONS

    if (update.effective_message.text or "") not in FLOW_BUTTONS:
        context.user_data.clear()
    return ConversationHandler.END


def add_conversation():
    text = PRIVATE & NOT_MENU & filters.TEXT
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(add_start, pattern=r"^rk:a:\d+:\d+$")],
        states={
            A_SYSTEM: [CallbackQueryHandler(add_system, pattern=r"^rky:")],
            A_RANK: [CallbackQueryHandler(add_rank_pick, pattern=r"^rkr:"), MessageHandler(text, add_rank_text)],
            A_DAY: [CallbackQueryHandler(add_day_today, pattern=r"^rkd:today$"), MessageHandler(text, add_day_text)],
            A_NEXT: [CallbackQueryHandler(add_next, pattern=r"^rkn:\d+$")],
        },
        fallbacks=[
            CommandHandler("cancel", add_cancel),
            MessageHandler(filters.Text([CANCEL_TEXT]), add_cancel),
            MessageHandler(filters.Text(MENU_TEXTS), add_menu_interrupt),
        ],
        allow_reentry=True,
        name="rank_add",
    )


# =====================================================================
#                 Для «Мій абонемент» і нагадувань
# =====================================================================

async def student_ranks_text(name: str) -> list[str]:
    try:
        return ranks_lines(await db.ranks_of(name))
    except Exception:
        return []


async def remind(bot) -> int:
    """Щопонеділка: атестації найближчих ATTEST_REMIND_DAYS днів (одне повідомлення на тиждень)."""
    now = now_kyiv()
    if now.weekday() != 0 or not (config.MORNING_HOUR <= now.hour < 21):
        return 0
    iso = now.date().isocalendar()
    due = await db.attestations_due(now.date() + timedelta(days=config.ATTEST_REMIND_DAYS))
    if not due or not await db.once(f"attest:{iso[0]}-{iso[1]}"):
        return 0
    lines = ["🥋 <b>Атестації найближчим часом</b>", ""]
    for r in due:
        mark = "⚠️ " if r["next_day"] < now.date() else ""
        lines.append(f"{mark}{fmt_date(r['next_day'])} — {h(r['name'])} ({h(sheets.group_label(r['sheet']))}), "
                     f"зараз {h(r['rank'])}")
    lines += ["", "Записати результат: /rank"]
    await notify_admins(bot, "\n".join(lines))
    return len(due)


def register(app):
    app.add_handler(add_conversation(), group=GROUP_RANK)
    app.add_handler(CommandHandler("rank", rank_cmd))
    app.add_handler(CallbackQueryHandler(rank_cb, pattern=r"^rk:(home|g|s|del|due)"))
