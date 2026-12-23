# -*- coding: utf-8 -*-
"""
/newmonth — підготувати журнал до нового місяця однією командою (в тій самій Google Таблиці).

Що робить бот:
  1) зберігає копію місяця, що минув: аркуші груп (і config.NEWMONTH_ARCHIVE_EXTRA) копіюються
     як приховані аркуші «ТБ-1 (6-11) · 11.2026» — лише значення, без формул;
  2) очищає дні 1–31 і «Інше, грн» у групах (учні, «Вид оплати» і формули залишаються);
  3) ставить новий місяць у «Квитанція!B4»;
  4) міняє місяць у назві файлу (якщо він там є).
Посилання на таблицю не змінюється — /sheet повторювати не треба.
1-го числа бот сам нагадує тренеру, якщо журнал ще за минулий місяць.
"""

import logging
import random
import re
from datetime import date

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

import config
import db
import journal
import sheets
from common import h, is_owner, notify_admins, now_kyiv, today_kyiv

logger = logging.getLogger(__name__)


def next_month(m: tuple[int, int]) -> tuple[int, int]:
    y, mo = m
    return (y + 1, 1) if mo == 12 else (y, mo + 1)


def _month_word(m: tuple[int, int]) -> str:
    return journal.MONTHS[m[1]]


def new_title(title: str, old: tuple[int, int], new: tuple[int, int]) -> str:
    """«Оплати_листопад_2026» → «Оплати_грудень_2026»."""
    out = title
    for words in (journal.MONTHS, journal.MONTHS_GEN):
        old_word = words[old[1]]
        new_word = words[new[1]]

        def repl(m):
            w = m.group(0)
            if w.isupper():
                return new_word.upper()
            if w[0].isupper():
                return new_word.capitalize()
            return new_word

        out = re.sub(re.escape(old_word), repl, out, flags=re.IGNORECASE)
    if old[0] != new[0]:
        out = out.replace(str(old[0]), str(new[0]))
    return out


async def _state():
    """(sid, meta, month) або кидає SheetError / повертає None з поясненням."""
    sid = await journal.sheet_id()
    if not sid:
        return None, "Таблицю журналу ще не підключено: /sheet <посилання>"
    data = await sheets.read_groups(sid, use_cache=False)
    month = data["month"]
    if not month:
        return None, f"Не бачу місяць журналу в клітинці {config.SHEET_MONTH_CELL}."
    meta = await sheets.spreadsheet_meta(sid)
    return (sid, meta, month), None


async def newmonth_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not u or not is_owner(u.id) or update.effective_chat.type != "private":
        return
    await _show_preview(update.effective_message)


async def newmonth_start_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer("Лише для тренера", show_alert=True)
        return
    await q.answer()
    await _show_preview(q.message)


async def _show_preview(message):
    if not journal.journal_ready():
        await message.reply_text("Журнал не підключено (потрібні база і ключ Google).")
        return
    try:
        st, err = await _state()
    except sheets.SheetError as e:
        await message.reply_text(f"⚠️ {e}")
        return
    if err:
        await message.reply_text(err)
        return
    sid, meta, month = st
    target = next_month(month)
    t = today_kyiv()
    if target > next_month((t.year, t.month)):
        await message.reply_text(
            f"Журнал уже за {journal.month_label(month)} — новий місяць ще рано готувати.")
        return
    titles = {s["title"] for s in meta["sheets"]}
    extras = [x for x in config.NEWMONTH_ARCHIVE_EXTRA if x in titles]
    archived = all(sheets.archive_title(g, month) in titles for g in sheets.group_titles())
    lines = [
        f"🗓 <b>Новий місяць журналу</b>",
        "",
        f"Зараз: <b>{h(journal.month_label(month))}</b> → стане <b>{h(journal.month_label(target))}</b>",
        "",
        "Що зробить бот:",
        ("1) Копія " + h(journal.MONTHS_GEN[month[1]]) + " вже збережена — пропускаю." if archived else
         f"1) Збереже копію {h(journal.MONTHS_GEN[month[1]])}: приховані аркуші "
         f"«{h(sheets.archive_title(sheets.group_titles()[0], month))}» і т.д."
         + (f" (+ {h(', '.join(extras))})" if extras else "") + " — лише значення."),
        "2) Очистить дні 1–31 і «Інше, грн» у групах. Учні, «Вид оплати» і формули залишаться.",
        f"3) {h(config.SHEET_MONTH_CELL)} → 01.{target[1]:02d}.{target[0]}",
    ]
    nt = new_title(meta["title"], month, target)
    if nt != meta["title"]:
        lines.append(f"4) Назва файлу: «{h(meta['title'])}» → «{h(nt)}»")
    if extras:
        lines += ["", f"ℹ️ {h(', '.join(extras))} не очищаються — оновіть витрати нового місяця вручну."]
    lines += ["", "Посилання на таблицю не зміниться."]
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"✅ Почати {journal.MONTHS[target[1]]}", callback_data=f"nm:go:{month[0]}-{month[1]}")],
        [InlineKeyboardButton("✖️ Не зараз", callback_data="nm:no")],
    ])
    await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=kb)


async def newmonth_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer("Лише для тренера", show_alert=True)
        return
    parts = q.data.split(":")
    if parts[1] == "no":
        await q.answer()
        await q.edit_message_reply_markup(None)
        return
    await q.answer("Готую журнал…")
    await q.edit_message_reply_markup(None)
    y, m = (int(x) for x in parts[2].split("-"))
    try:
        st, err = await _state()
        if err:
            await q.message.reply_text(err)
            return
        sid, meta, month = st
        if month != (y, m):
            await q.message.reply_text(f"Журнал уже за {journal.month_label(month)} — нічого не змінено.")
            return
        report = await run_newmonth(sid, meta, month)
    except sheets.SheetError as e:
        await q.message.reply_text(f"⚠️ {e}\nМожна безпечно повторити /newmonth — зроблене не продублюється.")
        return
    await q.message.reply_text(report, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    import archive

    await archive.after_newmonth(context.bot, sid, month, next_month(month))


async def run_newmonth(sid: str, meta: dict, month: tuple[int, int]) -> str:
    target = next_month(month)
    by_title = {s["title"]: s for s in meta["sheets"]}
    used_ids = {s["id"] for s in meta["sheets"]}
    to_archive = [t for t in sheets.group_titles() + list(config.NEWMONTH_ARCHIVE_EXTRA) if t in by_title]
    requests, copies = [], []
    index = len(meta["sheets"])
    for t in to_archive:
        name = sheets.archive_title(t, month)
        if name in by_title:
            continue
        new_id = random.randint(10_000_000, 2_000_000_000)
        while new_id in used_ids:
            new_id = random.randint(10_000_000, 2_000_000_000)
        used_ids.add(new_id)
        requests.append({"duplicateSheet": {"sourceSheetId": by_title[t]["id"], "insertSheetIndex": index,
                                            "newSheetId": new_id, "newSheetName": name}})
        index += 1
        copies.append((by_title[t]["id"], new_id))
    for src, dst in copies:
        requests.append({"copyPaste": {"source": {"sheetId": src}, "destination": {"sheetId": dst},
                                       "pasteType": "PASTE_VALUES"}})
        requests.append({"updateSheetProperties": {"properties": {"sheetId": dst, "hidden": True},
                                                   "fields": "hidden"}})
    await sheets.batch_update(sid, requests)

    # Очищення днів і «Інше» (без формул)
    first, last = config.SHEET_FIRST_ROW, config.SHEET_LAST_ROW
    groups = sheets.group_titles()
    grids = await sheets.read_formulas(sid, [f"{sheets.quoted(g)}!C{first}:AH{last}" for g in groups])
    clear_ranges, cleared_cells = [], 0
    for g, grid in zip(groups, grids):
        for i, row in enumerate(grid):
            r = first + i
            run_start = None
            for j in range(len(row) + 1):
                v = row[j] if j < len(row) else None
                clearable = v not in (None, "") and not (isinstance(v, str) and v.startswith("="))
                if clearable:
                    cleared_cells += 1
                    if run_start is None:
                        run_start = j
                elif run_start is not None:
                    c1, c2 = sheets.col_letter(3 + run_start), sheets.col_letter(3 + j - 1)
                    clear_ranges.append(f"{sheets.quoted(g)}!{c1}{r}:{c2}{r}")
                    run_start = None
    if clear_ranges:
        await sheets.clear_ranges(sid, clear_ranges)

    # Новий місяць у квитанції
    await sheets.write_cells(sid, [(config.SHEET_MONTH_CELL, sheets.date_serial(date(target[0], target[1], 1)))])

    # Назва файлу
    nt = new_title(meta["title"], month, target)
    if nt != meta["title"]:
        await sheets.batch_update(sid, [{"updateSpreadsheetProperties": {"properties": {"title": nt},
                                                                          "fields": "title"}}])
    sheets.invalidate()
    lines = [
        f"✅ <b>Журнал готовий: {h(journal.month_label(target))}</b>",
        "",
        f"• Копія {h(journal.MONTHS_GEN[month[1]])}: " + (f"{len(copies)} прихованих аркушів" if copies else "уже була"),
        f"• Очищено клітинок: {cleared_cells}",
        f"• Місяць у квитанції: 01.{target[1]:02d}.{target[0]}",
    ]
    if nt != meta["title"]:
        lines.append(f"• Назва файлу: {h(nt)}")
    lines += ["", f"Таблиця: {h(sheets.sheet_url(sid))}",
              "Табель за минулий місяць: /tabel (бот читає його з копії)."]
    return "\n".join(lines)


async def auto(bot) -> bool:
    """1-го числа після AUTO_NEWMONTH_TIME — підготувати журнал самостійно і надіслати тренеру звіт."""
    if not getattr(config, "AUTO_NEWMONTH", True) or not journal.journal_ready():
        return False
    now = now_kyiv()
    hh, mm = getattr(config, "AUTO_NEWMONTH_TIME", (0, 5))
    if now.day > 3 or (now.day == 1 and (now.hour, now.minute) < (hh, mm)):
        return False
    try:
        st, err = await _state()
        if err:
            return False
        sid, meta, month = st
        if next_month(month) != (now.year, now.month):
            return False  # журнал уже поточний або відстає більше ніж на місяць — це вирішує тренер
        report = await run_newmonth(sid, meta, month)
    except sheets.SheetError as e:
        logger.warning("Автоматичний новий місяць: %s", e)
        if await db.once(f"nm-auto-err:{now.date()}"):
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🗓 Підготувати журнал", callback_data="nm:start")]])
            await notify_admins(bot, f"⚠️ Не вдалося автоматично підготувати журнал: {h(str(e))}\n"
                                     "Спробую ще раз пізніше, або натисніть кнопку.", reply_markup=kb)
        return False
    await db.once(f"nm-remind:{now.year}-{now.month:02d}")  # нагадування вже не потрібне
    await notify_admins(bot, "🤖 <b>Новий місяць — журнал підготовлено автоматично.</b>\n\n" + report)
    import archive

    await archive.after_newmonth(bot, sid, month, next_month(month))
    return True


async def remind(bot) -> bool:
    """1–3 числа: якщо журнал ще за минулий місяць — нагадати тренеру (раз на місяць)."""
    if not journal.journal_ready():
        return False
    if await auto(bot):
        return True
    now = now_kyiv()
    if now.day > 3 or not (config.MORNING_HOUR <= now.hour < 21):
        return False
    sid = await journal.sheet_id()
    if not sid:
        return False
    data = await sheets.read_groups(sid)
    month = data["month"]
    if not month or journal.is_current_month(month) or month > (now.year, now.month):
        return False
    if not await db.once(f"nm-remind:{now.year}-{now.month:02d}"):
        return False
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🗓 Підготувати журнал", callback_data="nm:start")]])
    await notify_admins(bot, f"🗓 Новий місяць! Журнал ще за {h(journal.month_label(month))} — "
                             "оплати й QR-відмітки не записуються, доки його не підготувати.", reply_markup=kb)
    return True


def register(app):
    app.add_handler(CommandHandler("newmonth", newmonth_cmd))
    app.add_handler(CallbackQueryHandler(newmonth_start_cb, pattern=r"^nm:start$"))
    app.add_handler(CallbackQueryHandler(newmonth_cb, pattern=r"^nm:(go:\d{4}-\d{1,2}|no)$"))
