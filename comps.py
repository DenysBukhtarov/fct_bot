# -*- coding: utf-8 -*-
"""
Змагання: оголошення, запис учасників кнопкою, внески, список для поїздки.

Тренер (/comp):
  ➕ Нове змагання → назва, дата, місце, внесок, дедлайн запису, групи, деталі → розсилка оголошення
     підключеним батькам/учням цих груп або всім користувачам бота.
  Картка змагання: 👥 учасники (позначка «внесок оплачено» одним натисканням), 📄 список в Excel,
     📣 розіслати ще раз, 🔒 закрити/відкрити запис, ❌ скасувати змагання (бот повідомить учасників).
Батьки / учні: кнопка «✅ Записатися» в оголошенні → вибір учня (підключені з журналу) або ввести ім'я.
За день до змагань учасникам приходить нагадування.
"""

import logging
import re
from datetime import date, timedelta
from io import BytesIO

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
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
C_TITLE, C_DAY, C_PLACE, C_FEE, C_DEADLINE, C_GROUPS, C_INFO, C_CONFIRM = range(400, 408)
R_NAME = 420
GROUP_COMP_NEW = 8
GROUP_COMP_REG = 9


# =====================================================================
#                         Допоміжне
# =====================================================================

def parse_day(text: str, today: date) -> date | None:
    m = re.fullmatch(r"\s*(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?\s*", text or "")
    if not m:
        return None
    d, mo = int(m.group(1)), int(m.group(2))
    y = m.group(3)
    if y:
        y = int(y) + (2000 if len(y) == 2 else 0)
    else:
        y = today.year
    try:
        result = date(y, mo, d)
    except ValueError:
        return None
    if not m.group(3) and result < today:
        try:
            result = date(y + 1, mo, d)
        except ValueError:
            return None
    return result


def comp_sheets(c: dict) -> list[str]:
    return [s for s in (c.get("sheets") or "").split("|") if s]


def groups_label(c: dict) -> str:
    sh = comp_sheets(c)
    return "усі групи" if not sh else ", ".join(sheets.group_label(s) for s in sh)


def day_label(d: date) -> str:
    return f"{WEEKDAYS[d.weekday()]} {fmt_date(d)}"


def comp_text(c: dict) -> str:
    lines = [f"🏆 <b>{h(c['title'])}</b>", "", f"📅 {day_label(c['day'])}"]
    if c.get("place"):
        lines.append(f"📍 {h(c['place'])}")
    lines.append(f"💰 Внесок: {c['fee']} грн" if c.get("fee") else "💰 Без внеску")
    if c.get("deadline"):
        lines.append(f"⏳ Запис до {fmt_date(c['deadline'])}")
    lines.append(f"👥 Групи: {h(groups_label(c))}")
    if c.get("info"):
        lines += ["", h(c["info"])]
    return "\n".join(lines)


def reg_open(c: dict, today: date) -> bool:
    return c["status"] == "open" and c["day"] >= today and (not c.get("deadline") or today <= c["deadline"])


async def _recipients(c: dict, everyone: bool) -> list[int]:
    allowed = set(await db.active_user_ids())  # без тих, хто вимкнув розсилки або заблокував бота
    if everyone:
        return sorted(allowed)
    sh = comp_sheets(c) or sheets.group_titles()
    links = await db.links_for_sheets(sh)
    return sorted({l["user_id"] for l in links} & allowed)


def _reg_kb(cid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("✅ Записатися", callback_data=f"cp:reg:{cid}")]])


async def _announce(bot, c: dict, everyone: bool) -> int:
    sent = 0
    for uid in await _recipients(c, everyone):
        if await send_user(bot, uid, comp_text(c), reply_markup=_reg_kb(c["id"])):
            sent += 1
    await db.mark_comp_announced(c["id"])
    return sent


# =====================================================================
#                   /comp — огляд і картка змагання
# =====================================================================

async def comp_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not u or not is_owner(u.id) or update.effective_chat.type != "private":
        return
    if not db.enabled():
        await update.message.reply_text("Потрібна база даних (DATABASE_URL).")
        return
    text, kb = await _overview()
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def _overview():
    today = today_kyiv()
    comps = [c for c in await db.list_comps(include_closed=True) if c["day"] >= today - timedelta(days=7)]
    lines = ["🏆 <b>Змагання</b>", ""]
    rows = [[InlineKeyboardButton("➕ Нове змагання", callback_data="cp:new")]]
    if not comps:
        lines.append("Поки немає запланованих змагань.")
    for c in sorted(comps, key=lambda x: x["day"]):
        regs = await db.comp_regs(c["id"])
        status = {"open": "", "closed": " 🔒", "cancelled": " ❌"}.get(c["status"], "")
        lines.append(f"• {c['day'].strftime('%d.%m')} — {h(c['title'])}{status} · учасників: {len(regs)}")
        rows.append([InlineKeyboardButton(f"{c['day'].strftime('%d.%m')} {c['title'][:30]}{status}",
                                          callback_data=f"cp:v:{c['id']}")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _card(cid: int):
    c = await db.get_comp(cid)
    if not c:
        return None, None
    regs = await db.comp_regs(cid)
    paid = sum(1 for r in regs if r["paid"])
    status = {"open": "запис відкрито", "closed": "🔒 запис закрито", "cancelled": "❌ скасовано"}[c["status"]]
    text = comp_text(c) + f"\n\n<b>Учасників: {len(regs)}</b>" + (f" · внесок оплатили: {paid}" if c["fee"] else "") \
        + f"\nСтатус: {status}" + ("" if c.get("announced_at") else "\n📣 Оголошення ще не розсилалось")
    rows = [
        [InlineKeyboardButton("👥 Учасники", callback_data=f"cp:l:{cid}"),
         InlineKeyboardButton("📄 Excel", callback_data=f"cp:x:{cid}")],
        [InlineKeyboardButton("📣 Батькам груп", callback_data=f"cp:a:{cid}:g"),
         InlineKeyboardButton("📣 Усім у боті", callback_data=f"cp:a:{cid}:all")],
    ]
    if c["status"] == "open":
        rows.append([InlineKeyboardButton("🔒 Закрити запис", callback_data=f"cp:s:{cid}:closed")])
    elif c["status"] == "closed":
        rows.append([InlineKeyboardButton("🔓 Відкрити запис", callback_data=f"cp:s:{cid}:open")])
    if c["status"] != "cancelled":
        rows.append([InlineKeyboardButton("❌ Скасувати змагання", callback_data=f"cp:s:{cid}:cancelask")])
    rows.append([InlineKeyboardButton("⬅ До списку", callback_data="cp:o")])
    return text, InlineKeyboardMarkup(rows)


async def _list(cid: int):
    c = await db.get_comp(cid)
    regs = await db.comp_regs(cid)
    lines = [f"👥 <b>{h(c['title'])}</b> — учасники ({len(regs)})", ""]
    rows = []
    for i, r in enumerate(regs, start=1):
        grp = f" · {h(sheets.group_label(r['sheet']))}" if r.get("sheet") else ""
        fee = (" — ✅ внесок оплачено" if r["paid"] else " — ▫️ внесок не оплачено") if c["fee"] else ""
        lines.append(f"{i}. {h(r['name'])}{grp}{fee}")
        btns = []
        if c["fee"]:
            btns.append(InlineKeyboardButton(f"{'✅' if r['paid'] else '▫️'} {r['name'][:22]}",
                                             callback_data=f"cp:p:{r['id']}"))
        else:
            btns.append(InlineKeyboardButton(r["name"][:28], callback_data="cp:nop"))
        btns.append(InlineKeyboardButton("🗑", callback_data=f"cp:d:{r['id']}"))
        rows.append(btns)
    if not regs:
        lines.append("Поки ніхто не записався.")
    elif c["fee"]:
        lines += ["", "Натисніть на учасника, щоб позначити внесок оплаченим / неоплаченим."]
    rows.append([InlineKeyboardButton("⬅ До змагання", callback_data=f"cp:v:{cid}")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def make_xlsx(c: dict, regs: list[dict]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = "Учасники"
    ws.append([c["title"]])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append([f"{fmt_date(c['day'])}" + (f", {c['place']}" if c.get("place") else "")])
    ws.append([])
    head = ["№", "Прізвище, ім'я", "Група"] + (["Внесок"] if c["fee"] else []) + ["Хто записав (Telegram)"]
    ws.append(head)
    for cell in ws[4]:
        cell.font = Font(bold=True)
    for i, r in enumerate(regs, start=1):
        who = f"@{r['username']}" if r.get("username") else (r.get("first_name") or str(r["user_id"]))
        row = [i, r["name"], sheets.group_label(r["sheet"]) if r.get("sheet") else ""]
        if c["fee"]:
            row.append("оплачено" if r["paid"] else "не оплачено")
        ws.append(row + [who])
    for col, w in zip("ABCDE", (5, 30, 16, 14, 24)):
        ws.column_dimensions[col].width = w
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


async def comp_admin_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer("Лише для тренера", show_alert=True)
        return
    parts = q.data.split(":")
    action = parts[1]
    if action == "nop":
        await q.answer()
        return
    if action == "o":
        await q.answer()
        text, kb = await _overview()
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return
    if action == "v":
        await q.answer()
        text, kb = await _card(int(parts[2]))
        if not text:
            await q.edit_message_text("Змагання не знайдено.")
            return
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return
    if action == "l":
        await q.answer()
        text, kb = await _list(int(parts[2]))
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return
    if action in ("p", "d"):
        reg = await (db.toggle_comp_paid(int(parts[2])) if action == "p" else db.delete_comp_reg(int(parts[2])))
        if not reg:
            await q.answer("Учасника не знайдено")
            return
        await q.answer("Готово" if action == "p" else "Видалено")
        if action == "d":
            c = await db.get_comp(reg["comp_id"])
            await send_user(context.bot, reg["user_id"],
                            f"ℹ️ {h(reg['name'])} більше не в списку учасників «{h(c['title'])}». "
                            "Якщо це помилка — напишіть тренеру.")
        text, kb = await _list(reg["comp_id"])
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return
    if action == "x":
        await q.answer()
        cid = int(parts[2])
        c = await db.get_comp(cid)
        regs = await db.comp_regs(cid)
        await q.message.reply_document(InputFile(BytesIO(make_xlsx(c, regs)), filename=f"Zmagannia_{cid}.xlsx"),
                                       caption=f"📄 {c['title']} — учасників: {len(regs)}")
        return
    if action == "a":
        cid, who = int(parts[2]), parts[3]
        c = await db.get_comp(cid)
        if not c or not reg_open(c, today_kyiv()):
            await q.answer("Запис закрито — розсилати немає сенсу", show_alert=True)
            return
        await q.answer("Розсилаю…")
        sent = await _announce(context.bot, c, who == "all")
        await q.message.reply_text(f"📣 Оголошення надіслано: {sent}")
        return
    if action == "s":
        cid, status = int(parts[2]), parts[3]
        if status == "cancelask":
            await q.answer()
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Так, скасувати", callback_data=f"cp:s:{cid}:cancelled"),
                                        InlineKeyboardButton("Ні", callback_data=f"cp:v:{cid}")]])
            await q.edit_message_reply_markup(kb)
            return
        c = await db.set_comp_status(cid, status)
        await q.answer("Готово")
        if status == "cancelled":
            for r in await db.comp_regs(cid):
                await send_user(context.bot, r["user_id"],
                                f"❌ Змагання «{h(c['title'])}» ({fmt_date(c['day'])}) скасовано. "
                                "Деталі — у тренера.")
        text, kb = await _card(cid)
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return


# =====================================================================
#                 ➕ Нове змагання (діалог тренера)
# =====================================================================

async def new_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer("Лише для тренера", show_alert=True)
        return ConversationHandler.END
    await q.answer()
    context.user_data.clear()
    context.user_data["in_flow"] = True
    context.user_data["comp"] = {}
    await q.message.reply_text("🏆 Нове змагання.\n\nНазва? (наприклад: «Чемпіонат області WAKO, K-1»)",
                               reply_markup=CANCEL_KB)
    return C_TITLE


@_needs("comp")
async def new_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    title = " ".join((update.message.text or "").split())
    if not 3 <= len(title) <= 120:
        await update.message.reply_text("Назва — від 3 до 120 символів.")
        return C_TITLE
    context.user_data["comp"]["title"] = title
    await update.message.reply_text("Дата змагань? (наприклад: 14.12 або 14.12.2026)")
    return C_DAY


@_needs("comp")
async def new_day(update: Update, context: ContextTypes.DEFAULT_TYPE):
    d = parse_day(update.message.text, today_kyiv())
    if not d or d < today_kyiv():
        await update.message.reply_text("Не схоже на дату в майбутньому. Напишіть, наприклад: 14.12")
        return C_DAY
    context.user_data["comp"]["day"] = d
    await update.message.reply_text("Місце? (місто, зал) — або «-», якщо пізніше")
    return C_PLACE


@_needs("comp")
async def new_place(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t = " ".join((update.message.text or "").split())
    context.user_data["comp"]["place"] = None if t in ("-", "—") else t[:150]
    await update.message.reply_text("Внесок за участь, грн? (0 — без внеску)")
    return C_FEE


@_needs("comp")
async def new_fee(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t = (update.message.text or "").strip().replace(" ", "")
    if not t.isdigit() or int(t) > 100000:
        await update.message.reply_text("Напишіть число, наприклад 500 (або 0).")
        return C_FEE
    context.user_data["comp"]["fee"] = int(t)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Без дедлайну", callback_data="cpdl:none")]])
    await update.message.reply_text("До якого числа приймати записи? (наприклад: 07.12) — або «Без дедлайну».",
                                    reply_markup=kb)
    return C_DEADLINE


async def _ask_groups(message, context):
    sel = context.user_data["comp"].setdefault("sheets", [])
    rows = [[InlineKeyboardButton(("✅ " if t in sel else "▫️ ") + sheets.group_label(t), callback_data=f"cpg:{i}")]
            for i, t in enumerate(sheets.group_titles())]
    rows.append([InlineKeyboardButton("Готово ▶" if sel else "Усі групи ▶", callback_data="cpg:done")])
    text = "Для яких груп змагання? Позначте потрібні (або одразу «Усі групи»)."
    return text, InlineKeyboardMarkup(rows)


@_needs("comp")
async def new_deadline_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    d = parse_day(update.message.text, today_kyiv())
    comp = context.user_data["comp"]
    if not d or d > comp["day"]:
        await update.message.reply_text("Дата запису має бути не пізніше дня змагань. Напишіть, наприклад: 07.12")
        return C_DEADLINE
    comp["deadline"] = d
    text, kb = await _ask_groups(update.message, context)
    await update.message.reply_text(text, reply_markup=kb)
    return C_GROUPS


@_needs("comp")
async def new_deadline_none(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    context.user_data["comp"]["deadline"] = None
    await q.edit_message_reply_markup(None)
    text, kb = await _ask_groups(q.message, context)
    await q.message.reply_text(text, reply_markup=kb)
    return C_GROUPS


@_needs("comp")
async def new_groups(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    arg = q.data.split(":")[1]
    comp = context.user_data["comp"]
    if arg != "done":
        t = sheets.group_titles()[int(arg)]
        sel = comp.setdefault("sheets", [])
        sel.remove(t) if t in sel else sel.append(t)
        text, kb = await _ask_groups(q.message, context)
        await q.edit_message_reply_markup(kb)
        return C_GROUPS
    await q.edit_message_reply_markup(None)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Пропустити", callback_data="cpi:skip")]])
    await q.message.reply_text("Деталі для батьків (вагові категорії, що взяти, час збору, документи) — "
                               "одним повідомленням, або «Пропустити».", reply_markup=kb)
    return C_INFO


async def _preview(message, context):
    comp = context.user_data["comp"]
    c = {**comp, "sheets": "|".join(comp.get("sheets") or [])}
    c.setdefault("info", None)
    users_g = len(await _recipients(c, False))
    users_all = len(await _recipients(c, True))
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"📣 Зберегти й надіслати батькам груп ({users_g})", callback_data="cpok:g")],
        [InlineKeyboardButton(f"📣 Зберегти й надіслати всім у боті ({users_all})", callback_data="cpok:all")],
        [InlineKeyboardButton("💾 Лише зберегти", callback_data="cpok:save")],
        [InlineKeyboardButton("✖️ Скасувати", callback_data="cpok:x")],
    ])
    await message.reply_text("Перевірте оголошення:", reply_markup=MAIN_MENU)
    await message.reply_text(comp_text(c), parse_mode=ParseMode.HTML, reply_markup=kb)
    return C_CONFIRM


@_needs("comp")
async def new_info_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["comp"]["info"] = (update.message.text or "").strip()[:1500] or None
    return await _preview(update.message, context)


@_needs("comp")
async def new_info_skip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    context.user_data["comp"]["info"] = None
    await q.edit_message_reply_markup(None)
    return await _preview(q.message, context)


async def new_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    arg = q.data.split(":")[1]
    comp = context.user_data.get("comp")
    context.user_data.clear()
    if arg == "x" or not comp:
        await q.edit_message_text("Скасовано — змагання не збережено.")
        return ConversationHandler.END
    c = await db.create_comp({"title": comp["title"], "day": comp["day"], "place": comp.get("place"),
                              "fee": comp.get("fee", 0), "deadline": comp.get("deadline"),
                              "sheets": "|".join(comp.get("sheets") or []), "info": comp.get("info")})
    note = "💾 Збережено."
    if arg in ("g", "all"):
        sent = await _announce(context.bot, c, arg == "all")
        note = f"📣 Збережено й надіслано: {sent}"
    await q.edit_message_reply_markup(None)
    text, kb = await _card(c["id"])
    await q.message.reply_text(note)
    await q.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    return ConversationHandler.END


async def flow_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.effective_message.reply_text("Скасовано.", reply_markup=MAIN_MENU)
    return ConversationHandler.END


async def flow_menu_interrupt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from flows import FLOW_BUTTONS

    if (update.effective_message.text or "") not in FLOW_BUTTONS:
        context.user_data.clear()
    return ConversationHandler.END


def _fallbacks():
    return [
        CommandHandler("cancel", flow_cancel),
        MessageHandler(filters.Text([CANCEL_TEXT]), flow_cancel),
        MessageHandler(filters.Text(MENU_TEXTS), flow_menu_interrupt),
    ]


def new_conversation():
    text = PRIVATE & NOT_MENU & filters.TEXT
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(new_start, pattern=r"^cp:new$")],
        states={
            C_TITLE: [MessageHandler(text, new_title)],
            C_DAY: [MessageHandler(text, new_day)],
            C_PLACE: [MessageHandler(text, new_place)],
            C_FEE: [MessageHandler(text, new_fee)],
            C_DEADLINE: [CallbackQueryHandler(new_deadline_none, pattern=r"^cpdl:none$"),
                         MessageHandler(text, new_deadline_text)],
            C_GROUPS: [CallbackQueryHandler(new_groups, pattern=r"^cpg:")],
            C_INFO: [CallbackQueryHandler(new_info_skip, pattern=r"^cpi:skip$"), MessageHandler(text, new_info_text)],
            C_CONFIRM: [CallbackQueryHandler(new_confirm, pattern=r"^cpok:")],
        },
        fallbacks=_fallbacks(),
        allow_reentry=True,
        name="comp_new",
    )


# =====================================================================
#                 Запис на змагання (батьки / учні)
# =====================================================================

async def _do_register(message, context, user, c: dict, name: str, sheet: str | None):
    reg, created = await db.comp_register(c["id"], user.id, name, sheet)
    if not created:
        if reg and reg["user_id"] == user.id:
            await message.reply_text(f"✅ {h(name)} уже записаний(а) на «{h(c['title'])}».",
                                     parse_mode=ParseMode.HTML, reply_markup=MAIN_MENU)
        else:
            await message.reply_text(f"ℹ️ {h(name)} уже є в списку учасників «{h(c['title'])}».",
                                     parse_mode=ParseMode.HTML, reply_markup=MAIN_MENU)
        return
    lines = [f"✅ <b>{h(name)}</b> записано: {h(c['title'])}, {day_label(c['day'])}."]
    if c.get("fee"):
        lines.append(f"\n💰 Внесок {c['fee']} грн: 🧾 Реквізити → оплата → ✅ Я оплатив "
                     "(у підписі до квитанції напишіть «змагання»). Або передайте тренеру.")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Скасувати участь", callback_data=f"cp:un:{reg['id']}")]])
    await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=kb)
    count = len(await db.comp_regs(c["id"]))
    grp = f" ({h(sheets.group_label(sheet))})" if sheet else ""
    await notify_admins(context.bot,
                        f"🏆 Новий учасник: <b>{h(name)}</b>{grp} — {h(c['title'])}\n"
                        f"Записав: {user_link(user.id, user.full_name, user.username)} · усього: {count}")


async def _candidates(user_id: int, c: dict) -> list[dict]:
    links = await db.user_student_links(user_id)
    allowed = comp_sheets(c)
    return [l for l in links if not allowed or l["sheet"] in allowed]


async def reg_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """cp:reg:<id> — натиснули «Записатися» в оголошенні."""
    q = update.callback_query
    data = q.data or ""
    try:
        cid = int(data.split(":")[2] if data.startswith("cp:") else data.split("cp")[-1])
    except (ValueError, IndexError):
        await q.answer()
        return ConversationHandler.END
    if data.startswith("consent:"):
        await save_consent(update)
        try:
            await q.edit_message_reply_markup(None)
        except Exception:
            pass
    c = await db.get_comp(cid)
    if not c or not reg_open(c, today_kyiv()):
        await q.answer("Запис на це змагання закрито", show_alert=True)
        return ConversationHandler.END
    await q.answer()
    if not await has_consent(q.from_user.id):
        await ask_consent(update, f"cp{cid}")
        return ConversationHandler.END
    cands = await _candidates(q.from_user.id, c)
    context.user_data.clear()
    context.user_data["in_flow"] = True
    context.user_data["reg_comp"] = cid
    if cands:
        rows = [[InlineKeyboardButton(f"✅ {l['name']}", callback_data=f"cprs:{l['id']}")] for l in cands]
        rows.append([InlineKeyboardButton("✍️ Інший учасник", callback_data="cprs:other")])
        await q.message.reply_text(f"Кого записати на «{c['title']}»?", reply_markup=InlineKeyboardMarkup(rows))
        await q.message.reply_text("…або ❌ Скасувати", reply_markup=CANCEL_KB)
        return R_NAME
    await q.message.reply_text(f"Запис на «{c['title']}».\n\nНапишіть прізвище та ім'я учасника.",
                               reply_markup=CANCEL_KB)
    return R_NAME


async def reg_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    arg = q.data.split(":")[1]
    cid = context.user_data.get("reg_comp")
    c = await db.get_comp(cid) if cid else None
    if not c or not reg_open(c, today_kyiv()):
        context.user_data.clear()
        await q.message.reply_text("Запис закрито.", reply_markup=MAIN_MENU)
        return ConversationHandler.END
    if arg == "other":
        await q.edit_message_reply_markup(None)
        await q.message.reply_text("Напишіть прізвище та ім'я учасника.", reply_markup=CANCEL_KB)
        return R_NAME
    link = next((l for l in await _candidates(q.from_user.id, c) if l["id"] == int(arg)), None)
    context.user_data.clear()
    await q.edit_message_reply_markup(None)
    if not link:
        await q.message.reply_text("Учня не знайдено.", reply_markup=MAIN_MENU)
        return ConversationHandler.END
    await _do_register(q.message, context, q.from_user, c, link["name"], link["sheet"])
    return ConversationHandler.END


async def reg_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = " ".join((update.message.text or "").split())
    if not 3 <= len(name) <= 60 or len(name.split()) < 2:
        await update.message.reply_text("Напишіть прізвище та ім'я (два слова).")
        return R_NAME
    cid = context.user_data.get("reg_comp")
    context.user_data.clear()
    c = await db.get_comp(cid) if cid else None
    if not c or not reg_open(c, today_kyiv()):
        await update.message.reply_text("Запис закрито.", reply_markup=MAIN_MENU)
        return ConversationHandler.END
    # Якщо учень є в журналі — підставимо його групу й точне написання
    sheet = None
    try:
        import journal

        sid = await journal.sheet_id() if journal.journal_ready() else None
        if sid:
            found = sheets.find_students(await sheets.read_groups(sid), name)
            if len(found) == 1:
                name, sheet = found[0]["name"], found[0]["sheet"]
    except Exception:
        pass
    await _do_register(update.message, context, update.effective_user, c, name, sheet)
    return ConversationHandler.END


async def reg_cancel_own(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    reg = await db.delete_comp_reg(int(q.data.split(":")[2]), q.from_user.id)
    if not reg:
        await q.answer("Запис уже скасовано")
        return
    await q.answer("Участь скасовано")
    await q.edit_message_reply_markup(None)
    c = await db.get_comp(reg["comp_id"])
    await q.message.reply_text(f"Участь {h(reg['name'])} у «{h(c['title'])}» скасовано.", parse_mode=ParseMode.HTML)
    await notify_admins(context.bot, f"🏆 Скасував участь: {h(reg['name'])} — {h(c['title'])}")


def reg_conversation():
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(reg_start, pattern=r"^(cp:reg:\d+|consent:cp\d+)$")],
        states={
            R_NAME: [CallbackQueryHandler(reg_pick, pattern=r"^cprs:"),
                     MessageHandler(PRIVATE & NOT_MENU & filters.TEXT, reg_name)],
        },
        fallbacks=_fallbacks(),
        allow_reentry=True,
        name="comp_reg",
    )


async def my_comps_text(user_id: int) -> str:
    rows = await db.user_comp_regs(user_id, today_kyiv())
    if not rows:
        return ""
    lines = ["🏆 <b>Змагання</b>"]
    for r in rows:
        fee = ""
        if r["fee"]:
            fee = " · внесок ✅" if r["paid"] else f" · внесок {r['fee']} грн не позначено"
        lines.append(f"• {h(r['name'])} — {h(r['title'])}, {r['day'].strftime('%d.%m')}{fee}")
    return "\n".join(lines)


async def remind(bot) -> int:
    """Напередодні змагань — нагадування учасникам."""
    now = now_kyiv()
    if not (config.MORNING_HOUR <= now.hour < 21):
        return 0
    tomorrow = now.date() + timedelta(days=1)
    sent = 0
    for c in await db.comps_on(tomorrow):
        if c["status"] == "cancelled" or not await db.once(f"comp-eve:{c['id']}"):
            continue
        for r in await db.comp_regs(c["id"]):
            if await send_user(bot, r["user_id"], f"⏰ Завтра змагання!\n\n{comp_text(c)}\n\nУчасник: <b>{h(r['name'])}</b>. "
                                                  "Успіхів! 🥊"):
                sent += 1
    return sent


def register(app):
    app.add_handler(new_conversation(), group=GROUP_COMP_NEW)
    app.add_handler(reg_conversation(), group=GROUP_COMP_REG)
    app.add_handler(CommandHandler("comp", comp_cmd))
    app.add_handler(CallbackQueryHandler(reg_cancel_own, pattern=r"^cp:un:\d+$"))
    app.add_handler(CallbackQueryHandler(comp_admin_cb, pattern=r"^cp:(o|nop|v|l|p|d|x|a|s):?"))
