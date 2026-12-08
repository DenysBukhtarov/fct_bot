"""
«Сьогодні не прийде»: батьки (або сам учень) повідомляють про пропуск тренування.

  • кнопка «🙅 Сьогодні не прийде» у «🎫 Мій абонемент» або команда /absent;
  • лише для підключених (підтверджених тренером) учнів, у день тренування їхньої групи,
    доки тренування не закінчилось і якщо його не скасовано (/off);
  • причина — кнопками; бот одразу пише тренеру;
  • у журналі на клітинку дня ставиться ПРИМІТКА «Не прийде: …» (саму клітинку не чіпаємо,
    тож суми, квитанції й підрахунки не змінюються);
  • «↩️ Все ж прийде» — скасувати; QR-відмітка в залі теж знімає пропуск;
  • пропуски показуються у /day і вечірньому підсумку.
"""

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes, filters

import db
import sheets
import timetable
from common import MAIN_MENU, h, notify_admins, now_kyiv, user_link

logger = logging.getLogger(__name__)

REASONS = {
    "ill": "🤒 Хворіє",
    "study": "📚 Навчання",
    "family": "🏠 Сімейні справи",
    "trip": "🚗 Поїздка",
    "other": "🤷 Інша причина",
}


def reason_text(code: str) -> str:
    return REASONS.get(code, REASONS["other"])


# ---------- Хто може сьогодні повідомити про пропуск ----------

async def _today_links(user_id: int, now):
    """→ (список підключень, у яких сьогодні тренування, пояснення якщо список порожній)."""
    links = await db.user_student_links(user_id)  # лише підтверджені
    if not links:
        return [], "no_links"
    today = now.date()
    out, why = [], "no_training"
    for l in links:
        w = timetable.window(l["sheet"], today)
        if not w:
            continue
        if await db.is_cancelled(l["sheet"], today):
            why = "cancelled"
            continue
        if now > w[1]:
            why = "finished"
            continue
        out.append(l)
    return out, why


def _reason_kb(key: str) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(t, callback_data=f"ab:r:{key}:{c}")] for c, t in REASONS.items()]
    return InlineKeyboardMarkup(rows)


async def _start(message, user_id: int):
    from journal import journal_ready

    if not db.enabled() or not journal_ready():
        await message.reply_text("Зараз ця функція недоступна — напишіть, будь ласка, тренеру @Denis_Bukhtarov.")
        return
    now = now_kyiv()
    links, why = await _today_links(user_id, now)
    if not links:
        text = {
            "no_links": "Спершу підключіть учня з журналу: /link — тренер підтвердить це один раз.",
            "cancelled": "Сьогоднішнє тренування скасоване — повідомляти не потрібно 🙂",
            "finished": "Сьогоднішнє тренування вже закінчилось.",
        }.get(why, "Сьогодні в підключених учнів немає тренування за розкладом.")
        await message.reply_text(text, reply_markup=MAIN_MENU)
        return
    if len(links) == 1:
        l = links[0]
        await message.reply_text(
            f"🙅 <b>{h(l['name'])}</b> сьогодні не прийде на тренування "
            f"({h(sheets.group_label(l['sheet']))}, {timetable.time_label(l['sheet'])}).\n\nВкажіть причину:",
            parse_mode=ParseMode.HTML, reply_markup=_reason_kb(str(l["id"])))
        return
    rows = [[InlineKeyboardButton(f"🙅 {l['name']}", callback_data=f"ab:s:{l['id']}")] for l in links]
    rows.append([InlineKeyboardButton("🙅 Усі", callback_data="ab:s:all")])
    await message.reply_text("Хто сьогодні не прийде на тренування?", reply_markup=InlineKeyboardMarkup(rows))


async def cmd_absent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _start(update.message, update.effective_user.id)


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    parts = q.data.split(":")
    if parts[1] == "start":
        await q.answer()
        await _start(q.message, q.from_user.id)
        return
    if parts[1] == "s":
        await q.answer()
        await q.edit_message_text("Вкажіть причину:", reply_markup=_reason_kb(parts[2]))
        return
    if parts[1] == "r":
        await q.answer()
        await _save(q, context, parts[2], parts[3])
        return
    if parts[1] == "u":
        await q.answer()
        await _undo(q, context, [int(x) for x in parts[2].split(",") if x.isdigit()])


# ---------- Запис пропуску ----------

async def _note(sid: str, meta: dict, s: dict, day: int, text: str):
    """Примітка на клітинці дня (text="" — прибрати). Значення клітинки не змінюється."""
    sh = next((x for x in meta["sheets"] if x["title"] == s["sheet"]), None)
    if not sh:
        raise sheets.SheetError("аркуш не знайдено")
    col = 1 + day  # A=0, B=1, C=2 → день 1
    await sheets.batch_update(sid, [{"updateCells": {
        "range": {"sheetId": sh["id"], "startRowIndex": s["row"] - 1, "endRowIndex": s["row"],
                  "startColumnIndex": col, "endColumnIndex": col + 1},
        "rows": [{"values": [{"note": text}]}],
        "fields": "note",
    }}])


async def _save(q, context, key: str, code: str):
    from journal import sheet_id

    u = q.from_user
    now = now_kyiv()
    today = now.date()
    links, _ = await _today_links(u.id, now)
    if key != "all":
        links = [l for l in links if str(l["id"]) == key]
    if not links:
        await q.edit_message_text("Сьогодні вже нема про що повідомляти (тренування закінчилось або скасоване).")
        return
    reason = reason_text(code)
    sid = await sheet_id()
    data = meta = None
    try:
        data = await sheets.read_groups(sid)
        if data.get("month") == (today.year, today.month):
            meta = await sheets.spreadsheet_meta(sid)
    except sheets.SheetError as e:
        logger.warning("Пропуск: журнал недоступний: %s", e)
    done, ids = [], []
    for l in links:
        row = await db.add_absence(u.id, l["sheet"], l["name"], today, code)
        ids.append(str(row["id"]))
        done.append(l)
        if meta:
            found = sheets.find_students(data, l["name"], l["sheet"])
            if found:
                try:
                    await _note(sid, meta, found[0], today.day,
                                f"Не прийде: {reason[2:]} (повідомили в боті {now:%H:%M})")
                except sheets.SheetError as e:
                    logger.warning("Пропуск: не вдалося поставити примітку: %s", e)
    names = ", ".join(l["name"] for l in done)
    groups = ", ".join(dict.fromkeys(sheets.group_label(l["sheet"]) for l in done))
    await notify_admins(
        context.bot,
        f"🙅 <b>Сьогодні не прийде</b>\n\n{h(groups)} · <b>{h(names)}</b>\n"
        f"Причина: {h(reason)}\nПовідомив(ла): {user_link(u.id, u.full_name, u.username)}")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Все ж прийде", callback_data=f"ab:u:{','.join(ids)}")]])
    await q.edit_message_text(
        f"✅ Тренера попереджено: <b>{h(names)}</b> сьогодні {'не прийдуть' if len(done) > 1 else 'не прийде'} "
        f"({h(reason)}).\n"
        "Якщо плани зміняться — натисніть кнопку нижче або просто приходьте 🙂",
        parse_mode=ParseMode.HTML, reply_markup=kb)


async def _undo(q, context, ids: list[int]):
    from journal import sheet_id

    u = q.from_user
    removed = []
    for aid in ids:
        row = await db.delete_absence(aid, u.id)
        if row:
            removed.append(row)
    if not removed:
        await q.edit_message_reply_markup(None)
        return
    await _clear_notes(await sheet_id(), removed)
    names = ", ".join(r["name"] for r in removed)
    await notify_admins(context.bot,
                        f"↩️ <b>Все ж прийде</b>: {h(names)}\nПовідомив(ла): {user_link(u.id, u.full_name, u.username)}")
    await q.edit_message_text(f"👍 Добре, {h(names)} все ж {'прийдуть' if len(removed) > 1 else 'прийде'} — тренера повідомлено.", parse_mode=ParseMode.HTML)


async def _clear_notes(sid, rows: list[dict]):
    if not sid or not rows:
        return
    try:
        data = await sheets.read_groups(sid)
        meta = await sheets.spreadsheet_meta(sid)
        for r in rows:
            if data.get("month") != (r["day"].year, r["day"].month):
                continue
            found = sheets.find_students(data, r["name"], r["sheet"])
            if found:
                await _note(sid, meta, found[0], r["day"].day, "")
    except sheets.SheetError as e:
        logger.warning("Пропуск: не вдалося прибрати примітку: %s", e)


async def came(sid: str, sheet: str, name: str, day):
    """Учень відмітився через QR — пропуск знімаємо (без сповіщень)."""
    try:
        rows = await db.delete_absences_for(sheet, name, day)
        await _clear_notes(sid, rows)
    except Exception as e:
        logger.warning("Пропуск після QR: %s", e)


# ---------- Для звітів ----------

async def day_lines(day) -> list[str]:
    if not db.enabled():
        return []
    rows = await db.absences_on(day)
    if not rows:
        return []
    lines = [f"\n🙅 <b>Повідомили, що не прийдуть: {len(rows)}</b>"]
    for title in sheets.group_titles():
        for r in [r for r in rows if r["sheet"] == title]:
            lines.append(f"• {h(r['name'])} ({h(sheets.group_label(title))}) — {h(reason_text(r['reason']))}")
    return lines


def register(app):
    app.add_handler(CommandHandler("absent", cmd_absent, filters=filters.ChatType.PRIVATE))
    app.add_handler(CallbackQueryHandler(callback, pattern=r"^ab:(start|s:(\d+|all)|r:(\d+|all):\w+|u:[\d,]+)$"))
