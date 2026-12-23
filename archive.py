"""
Архів місяців:

  • після підготовки нового місяця (авто або /newmonth) бот надсилає тренеру в Telegram
    Excel-файл минулого місяця (усі групи: дні, оплати, «Інше», підсумки) і PDF-табель;
  • /archive [ММ.РРРР] — надіслати файли за будь-який збережений місяць;
  • приховані архівні аркуші в журналі, старші за ARCHIVE_KEEP_MONTHS (12) і вже надіслані файлом,
    бот видаляє, щоб журнал не розростався.
"""

import calendar
import logging
import re
from io import BytesIO

from telegram import InputFile, Update
from telegram.ext import CommandHandler, ContextTypes, filters

import config
import db
import sheets
from common import is_owner, notify_admins, today_kyiv

logger = logging.getLogger(__name__)

KEEP_MONTHS = getattr(config, "ARCHIVE_KEEP_MONTHS", 12)


def month_xlsx(data: dict, month: tuple[int, int]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    from journal import MONTHS, is_subscription

    y, m = month
    last = calendar.monthrange(y, m)[1]
    wb = Workbook()
    summary = wb.active
    summary.title = "Підсумок"
    bold = Font(bold=True)
    head_fill = PatternFill("solid", fgColor="E8D9A8")
    summary.append([f"Fight Club Tornado — {MONTHS[m]} {y}"])
    summary["A1"].font = Font(bold=True, size=13)
    summary.append([])
    summary.append(["Група", "Учнів", "Відвідувань", "Оплачено, грн", "Абонементів оплачено", "Абонементів не оплачено"])
    for c in summary[3]:
        c.font, c.fill = bold, head_fill
    tot = [0, 0, 0, 0, 0]
    for title in sheets.group_titles():
        studs = data["groups"].get(title, [])
        ws = wb.create_sheet(title[:31].replace("/", "-"))
        header = ["Учень", "Вид оплати"] + [str(d) for d in range(1, last + 1)] + ["Інше, грн", "Відвідувань",
                                                                                   "Оплачено, грн"]
        ws.append(header)
        for c in ws[1]:
            c.font, c.fill = bold, head_fill
            c.alignment = Alignment(horizontal="center")
        visits = paid = subs_ok = subs_no = 0
        for s in studs:
            row = [s["name"], s["kind"] or ""]
            for d in range(1, last + 1):
                v = s["days"].get(d)
                row.append("" if v is None else ("✓" if v == 0 else v))
            v_cnt, total = sheets.student_visits(s), sheets.student_total(s)
            row += [s.get("other") or "", v_cnt, total]
            ws.append(row)
            visits += v_cnt
            paid += total
            if is_subscription(s["kind"]):
                if total > 0:
                    subs_ok += 1
                else:
                    subs_no += 1
        ws.column_dimensions["A"].width = 26
        ws.column_dimensions["B"].width = 14
        for i in range(3, 3 + last):
            ws.column_dimensions[get_column_letter(i)].width = 5
        ws.freeze_panes = "C2"
        summary.append([sheets.group_label(title), len(studs), visits, paid, subs_ok, subs_no])
        for i, v in enumerate((len(studs), visits, paid, subs_ok, subs_no)):
            tot[i] += v
    summary.append(["Разом", *tot])
    for c in summary[summary.max_row]:
        c.font = bold
    summary.column_dimensions["A"].width = 22
    for col in "BCDEF":
        summary.column_dimensions[col].width = 18
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


async def _month_data(sid: str, month: tuple[int, int]):
    from reports import load_month

    return await load_month(sid, month)


async def send_month(bot, sid: str, month: tuple[int, int], journal_month) -> bool:
    """Надсилає тренеру Excel і PDF-табель за місяць. → True, якщо надіслано."""
    import tabel
    from journal import month_label

    data = await _month_data(sid, month)
    if not data:
        return False
    y, m = month
    base = f"FCT_{y}-{m:02d}"
    xlsx = month_xlsx(data, month)
    await notify_admins(bot, f"🗄 <b>Архів: {month_label(month)}</b>\nУсі групи — дні, оплати, підсумки. "
                             "Збережіть файл (наприклад, у Google Диск).",
                        document=InputFile(BytesIO(xlsx), filename=f"Журнал_{base}.xlsx"))
    try:
        groups = await tabel.build_data(sid, month, sheets.group_titles(), journal_month)
        pdf = tabel.make_pdf(groups, month)
        await notify_admins(bot, f"🖨 Табель за {month_label(month)} (PDF)",
                            document=InputFile(BytesIO(pdf), filename=f"Табель_{base}.pdf"))
    except Exception as e:
        logger.warning("Архів: PDF-табель не створено: %s", e)
    await db.once(f"archive-sent:{y}-{m:02d}")
    return True


def _months_back(a: tuple[int, int], b: tuple[int, int]) -> int:
    return (a[0] - b[0]) * 12 + (a[1] - b[1])


async def cleanup_old(sid: str) -> int:
    """Видаляє приховані архівні аркуші старші за KEEP_MONTHS — лише ті місяці, що вже надіслані файлом."""
    if not KEEP_MONTHS:
        return 0
    meta = await sheets.spreadsheet_meta(sid)
    t = today_kyiv()
    old = {}
    for s in meta["sheets"]:
        mt = re.search(r" · (\d{2})\.(\d{4})$", s["title"])
        if not mt:
            continue
        mo = (int(mt.group(2)), int(mt.group(1)))
        if _months_back((t.year, t.month), mo) > KEEP_MONTHS:
            old.setdefault(mo, []).append(s["id"])
    reqs = []
    for mo, ids in old.items():
        if await db.once_done(f"archive-sent:{mo[0]}-{mo[1]:02d}"):
            reqs += [{"deleteSheet": {"sheetId": i}} for i in ids]
    if reqs:
        await sheets.batch_update(sid, reqs)
        sheets.invalidate()
    return len(reqs)


async def after_newmonth(bot, sid: str, old_month: tuple[int, int], new_month: tuple[int, int]):
    """Викликається після підготовки нового місяця."""
    try:
        if not await db.once_done(f"archive-sent:{old_month[0]}-{old_month[1]:02d}"):
            await send_month(bot, sid, old_month, new_month)
        n = await cleanup_old(sid)
        if n:
            await notify_admins(bot, f"🧹 З журналу прибрано {n} старих прихованих аркушів "
                                     f"(старші за {KEEP_MONTHS} міс., їх файли вже надіслано раніше).")
    except Exception as e:
        logger.warning("Архів після нового місяця: %s", e)


async def cmd_archive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import journal
    from reports import available_months

    if not is_owner(update.effective_user.id):
        return
    sid = await journal.sheet_id() if journal.journal_ready() else None
    if not sid:
        await update.message.reply_text("Журнал не підключено (/sheet).")
        return
    try:
        months = await available_months(sid)
        data = await sheets.read_groups(sid)
    except sheets.SheetError as e:
        await update.message.reply_text(f"Журнал недоступний: {e}")
        return
    arg = (context.args or [""])[0]
    mt = re.fullmatch(r"(\d{1,2})\.(\d{4})", arg)
    if mt:
        month = (int(mt.group(2)), int(mt.group(1)))
    elif len(months) > 1:
        month = months[1]  # минулий місяць
    else:
        month = months[0] if months else data["month"]
    if month not in months:
        await update.message.reply_text("Такого місяця в журналі немає. Є: "
                                         + ", ".join(f"{m:02d}.{y}" for y, m in months))
        return
    await update.message.reply_text("⏳ Готую файли…")
    try:
        await send_month(context.bot, sid, month, data["month"])
    except sheets.SheetError as e:
        await update.message.reply_text(f"Журнал недоступний: {e}")


def register(app):
    app.add_handler(CommandHandler("archive", cmd_archive, filters=filters.ChatType.PRIVATE))
