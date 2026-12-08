# -*- coding: utf-8 -*-
"""
QR-відмітка в залі.

Тренер: /qr — бот надсилає QR-код (картинку і плакат A4 у PDF) для входу в зал.
        /qr new — новий код (старий перестане працювати, якщо його сфотографували й відмічаються з дому).
Учень / батьки: сканують QR → відкривається бот → бот ставить ✅ (0) у журнал за сьогодні.

Відмітка приймається лише:
  • від підключеного учня (тренер підтвердив підключення в «🎫 Мій абонемент»);
  • під час тренування його групи (config.SHEET_SCHEDULE, з CHECKIN_EARLY_MIN до кінця + CHECKIN_LATE_MIN);
  • якщо тренування цього дня не скасоване (/off) і журнал підключено за поточний місяць.
Якщо в клітинці вже є оплата або відмітка — нічого не змінюється.
"""

import logging
import secrets
from io import BytesIO

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.constants import ParseMode
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

import config
import db
import journal
import sheets
import timetable
from common import MAIN_MENU, h, is_owner, notify_admins, now_kyiv, today_kyiv
from pdfutil import new_pdf, pdf_bytes, qr_png

logger = logging.getLogger(__name__)

PRIVATE = filters.ChatType.PRIVATE
TOKEN_KEY = "checkin_token"


async def _token(create=True) -> str | None:
    tok = await db.get_setting(TOKEN_KEY)
    if not tok and create:
        tok = secrets.token_urlsafe(9).replace("-", "x").replace("_", "y")
        await db.set_setting(TOKEN_KEY, tok)
    return tok


def _link(bot_username: str, token: str) -> str:
    return f"https://t.me/{bot_username}?start=ci_{token}"


# =====================================================================
#                          /qr — для тренера
# =====================================================================

def poster_pdf(link: str) -> bytes:
    pdf = new_pdf()
    pdf.add_page()
    pdf.set_font("DV", "B", 30)
    pdf.set_y(22)
    pdf.cell(0, 14, "FIGHT CLUB TORNADO", align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("DV", "", 18)
    pdf.cell(0, 10, "Відмітка на тренуванні", align="C", new_x="LMARGIN", new_y="NEXT")
    size = 120
    pdf.image(BytesIO(qr_png(link, scale=20)), x=(210 - size) / 2, y=58, w=size, h=size)
    pdf.set_y(58 + size + 8)
    pdf.set_font("DV", "", 15)
    for line in ("1. Наведіть камеру телефона на QR-код",
                 "2. Відкрийте Telegram-бота і натисніть «Запустити» (Start)",
                 "3. Готово — ви відмічені в журналі"):
        pdf.cell(0, 9, line, align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(6)
    pdf.set_font("DV", "", 11)
    pdf.set_text_color(90, 90, 90)
    pdf.multi_cell(0, 6, "Відмітка працює під час тренування вашої групи. Учня спершу треба підключити "
                         "в боті: «Мій абонемент» → «Підключити учня з журналу».", align="C")
    return pdf_bytes(pdf)


async def qr_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not u or not is_owner(u.id) or update.effective_chat.type != "private":
        return
    if not db.enabled():
        await update.message.reply_text("Потрібна база даних (DATABASE_URL).")
        return
    renew = bool(context.args) and context.args[0].lower() in ("new", "нов", "новий")
    if renew:
        await db.delete_setting(TOKEN_KEY)
    token = await _token()
    link = _link(context.bot.username, token)
    caption = ("📷 <b>QR-відмітка в залі</b>\n\n"
               "Роздрукуйте плакат (PDF нижче) і повісьте на вході. Учні сканують код телефоном — "
               "бот сам ставить ✅ у журнал за сьогодні.\n\n"
               "Працює лише під час тренування групи учня і лише для підключених учнів.\n"
               + ("🔄 Створено новий код — старий більше не працює.\n" if renew else
                  "Якщо код потрапив не туди — /qr new (старий перестане працювати).\n"))
    await update.message.reply_photo(qr_png(link), caption=caption, parse_mode=ParseMode.HTML)
    await update.message.reply_document(InputFile(BytesIO(poster_pdf(link)), filename="FCT-QR-vidmitka.pdf"),
                                        caption="🖨 Плакат A4 для друку")


# =====================================================================
#                  Сканування QR (учень / батьки)
# =====================================================================

async def scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    token = (update.message.text or "").split("ci_", 1)[-1].strip()
    if not db.enabled():
        await update.message.reply_text("Відмітка зараз недоступна. Тренер відмітить вас вручну.",
                                        reply_markup=MAIN_MENU)
        return
    saved = await _token(create=False)
    if not saved or token != saved:
        await update.message.reply_text("⚠️ Цей QR-код більше не діє. Відскануйте код, що висить у залі.",
                                        reply_markup=MAIN_MENU)
        return
    await _checkin(update.message, context, update.effective_user.id, None)


async def _checkin(message, context, user_id: int, pick):
    """pick: None — спитати, кого відмітити (якщо кілька учнів), "all" — усіх, число — id підключення."""
    if not journal.journal_ready() or not await journal.sheet_id():
        await message.reply_text("Відмітка зараз недоступна — тренер відмітить вас вручну.", reply_markup=MAIN_MENU)
        return
    links = await db.user_student_links(user_id)
    if not links:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("➕ Підключити учня", callback_data="jl:start")]])
        await message.reply_text(
            "Щоб відмічатися через QR, спершу підключіть учня з журналу клубу — тренер підтвердить це один раз.",
            reply_markup=kb)
        return
    now = now_kyiv()
    today = now.date()
    open_links = [l for l in links if timetable.checkin_open(l["sheet"], now)]
    if isinstance(pick, int):
        open_links = [l for l in open_links if l["id"] == pick]
    if not open_links:
        lines = ["⏰ Зараз немає тренування вашої групи — відмітка працює лише під час тренування.", ""]
        for l in links:
            lines.append(f"• {h(l['name'])}: {h(sheets.group_label(l['sheet']))}, {h(timetable.describe(l['sheet']))}")
        await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=MAIN_MENU)
        return
    active = []
    for l in open_links:
        if await db.is_cancelled(l["sheet"], today):
            await message.reply_text(f"🚫 Сьогоднішнє тренування {h(sheets.group_label(l['sheet']))} скасоване.",
                                     parse_mode=ParseMode.HTML)
        else:
            active.append(l)
    if not active:
        return
    sid = await journal.sheet_id()
    try:
        data = await sheets.read_groups(sid, use_cache=False)
    except sheets.SheetError:
        await message.reply_text("Журнал тимчасово недоступний — тренер відмітить вас вручну.", reply_markup=MAIN_MENU)
        return
    if not journal.is_current_month(data["month"]):
        await message.reply_text("Журнал цього місяця ще не підготовлено — тренер відмітить вас вручну.",
                                 reply_markup=MAIN_MENU)
        if await db.once(f"ci-month:{today.isoformat()}"):
            await notify_admins(context.bot, "📷 Учні відмічаються через QR, але в журналі не поточний місяць. "
                                             "Підготуйте журнал: /newmonth")
        return
    # Хто вже відмічений сьогодні — не питаємо про нього вдруге
    todo, done = [], []
    for l in active:
        found = sheets.find_students(data, l["name"], l["sheet"])
        (done if found and today.day in found[0]["days"] else todo).append(l)
    if not todo:
        await message.reply_text("\n".join(f"✅ {h(l['name'])} — уже відмічено сьогодні." for l in done),
                                 parse_mode=ParseMode.HTML, reply_markup=MAIN_MENU)
        return
    if len(todo) > 1 and pick is None:
        rows = [[InlineKeyboardButton(f"✅ {l['name']}", callback_data=f"ci:{l['id']}")] for l in todo]
        rows.append([InlineKeyboardButton("✅ Усіх", callback_data="ci:all")])
        await message.reply_text("Кого відмітити на тренуванні?", reply_markup=InlineKeyboardMarkup(rows))
        return
    await _mark(message, sid, data, todo, today)


async def _mark(message, sid: str, data: dict, links: list[dict], today):
    col = sheets.day_col(today.day)
    lines = []
    for l in links:
        found = sheets.find_students(data, l["name"], l["sheet"])
        if not found:
            lines.append(f"❔ {h(l['name'])} — не знайдено в журналі цього місяця, скажіть тренеру.")
            continue
        s = found[0]
        a1 = f"{sheets.quoted(s['sheet'])}!{col}{s['row']}"
        try:
            name_now = await sheets.read_cell(sid, f"{sheets.quoted(s['sheet'])}!A{s['row']}")
            current = await sheets.read_cell(sid, a1)
            if not sheets.name_matches(s["name"], str(name_now or "")):
                lines.append(f"⚠️ {h(s['name'])} — журнал щойно змінився, відскануйте ще раз.")
                continue
            if current not in (None, ""):
                lines.append(f"✅ {h(s['name'])} — уже відмічено сьогодні.")
                continue
            await sheets.write_cells(sid, [(a1, 0)])
            import absence

            await absence.came(sid, s["sheet"], s["name"], today)
            lines.append(f"✅ {h(s['name'])} — відмічено! {h(sheets.group_label(s['sheet']))}, "
                         f"{today.strftime('%d.%m')}")
        except sheets.SheetError:
            lines.append(f"⚠️ {h(s['name'])} — не вдалося записати, скажіть тренеру.")
    await message.reply_text("\n".join(lines) + "\n\nГарного тренування! 🥊", parse_mode=ParseMode.HTML,
                             reply_markup=MAIN_MENU)


async def choose(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    arg = q.data.split(":")[1]
    await q.edit_message_reply_markup(None)
    await _checkin(q.message, context, q.from_user.id, "all" if arg == "all" else int(arg))


def register(app):
    app.add_handler(MessageHandler(PRIVATE & filters.Regex(r"^/start ci_[A-Za-z0-9_-]+$"), scan))
    app.add_handler(CommandHandler("qr", qr_cmd))
    app.add_handler(CallbackQueryHandler(choose, pattern=r"^ci:(\d+|all)$"))
