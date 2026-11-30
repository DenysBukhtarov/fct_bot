# -*- coding: utf-8 -*-
"""
/tabel — табель відвідування для ДЮСШ за місяць (Excel + PDF) з журналу.

«+» — був на тренуванні (у клітинці дня є число: 0 або оплата), «н» — не був у день тренування.
Дні тренувань — з config.SHEET_SCHEDULE, без скасованих (/off). Якщо учень був у інший день — цей день теж
потрапляє в табель. Минулі місяці бот бере з архівних аркушів, які зберігає /newmonth.
"""

import calendar
import logging
from datetime import date
from io import BytesIO

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

import config
import journal
import sheets
import timetable
from common import WEEKDAYS, is_owner, today_kyiv
from pdfutil import new_pdf, pdf_bytes

logger = logging.getLogger(__name__)


# =====================================================================
#                         Дані табеля
# =====================================================================

async def build_data(sid: str, month: tuple[int, int], titles: list[str], journal_month) -> list[dict]:
    if month == journal_month:
        data = await sheets.read_groups(sid, use_cache=False)
    else:
        data = await sheets.read_tabs(sid, [(t, sheets.archive_title(t, month)) for t in titles])
    y, m = month
    t = today_kyiv()
    last_day = calendar.monthrange(y, m)[1]
    limit = t.day if (y, m) == (t.year, t.month) else last_day
    out = []
    for title in titles:
        students = data["groups"].get(title, [])
        cancelled = await timetable.cancelled_days(title, y, m)
        planned = [d for d in timetable.training_days(title, y, m) if d not in cancelled]
        extra = {d for s in students for d in s["days"]}
        days = sorted(set(planned) | extra)
        rows = []
        for s in students:
            marks, visits, missed = [], 0, 0
            for d in days:
                if d in s["days"]:
                    marks.append("+")
                    visits += 1
                elif d in planned and d <= limit:
                    marks.append("н")
                    missed += 1
                else:
                    marks.append("")
            rows.append({"name": s["name"], "marks": marks, "visits": visits, "missed": missed})
        out.append({"title": title, "label": sheets.group_label(title), "days": days,
                    "weekdays": [WEEKDAYS[date(y, m, d).weekday()] for d in days],
                    "rows": rows, "planned": len([d for d in planned if d <= limit]),
                    "cancelled": sorted(cancelled), "time": timetable.describe(title)})
    return out


def _heading(month) -> str:
    return f"{journal.MONTHS[month[1]]} {month[0]}".capitalize()


# =====================================================================
#                         Excel
# =====================================================================

def make_xlsx(groups: list[dict], month) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    wb.remove(wb.active)
    thin = Side(style="thin", color="999999")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    head_fill = PatternFill("solid", fgColor="E8E8E8")
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for g in groups:
        ws = wb.create_sheet(g["label"][:31].replace("/", "-"))
        n = len(g["days"])
        last_col = 2 + n + 2
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_col)
        ws.cell(1, 1, "ТАБЕЛЬ обліку відвідування занять").font = Font(bold=True, size=14)
        ws.cell(1, 1).alignment = Alignment(horizontal="center")
        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=last_col)
        ws.cell(2, 1, f"{config.TABEL_ORG} · група {g['label']} ({g['time']}) · {_heading(month)}")
        ws.cell(2, 1).alignment = Alignment(horizontal="center")
        hr = 4
        headers = ["№", "Прізвище, ім'я"] + [f"{d}\n{wd}" for d, wd in zip(g["days"], g["weekdays"])] + \
                  ["Був", "Не був"]
        for c, v in enumerate(headers, start=1):
            cell = ws.cell(hr, c, v)
            cell.font = Font(bold=True, size=9)
            cell.alignment = center
            cell.fill = head_fill
            cell.border = border
        ws.row_dimensions[hr].height = 28
        for i, r in enumerate(g["rows"], start=1):
            row = hr + i
            vals = [i, r["name"]] + r["marks"] + [r["visits"], r["missed"]]
            for c, v in enumerate(vals, start=1):
                cell = ws.cell(row, c, v)
                cell.border = border
                cell.font = Font(size=10, bold=(c > 2 + n))
                cell.alignment = center if c != 2 else Alignment(vertical="center")
        foot = hr + len(g["rows"]) + 2
        ws.cell(foot, 2, f"Занять за планом: {g['planned']}" +
                (f"; скасовано: {', '.join(str(d) for d in g['cancelled'])}" if g["cancelled"] else ""))
        ws.cell(foot + 2, 2, f"Тренер-викладач ____________________ {config.TABEL_TRAINER}")
        ws.cell(foot + 3, 2, f"Дата: {today_kyiv().strftime('%d.%m.%Y')}")
        ws.column_dimensions["A"].width = 4
        ws.column_dimensions["B"].width = 28
        for c in range(3, 3 + n):
            ws.column_dimensions[get_column_letter(c)].width = 4
        ws.column_dimensions[get_column_letter(3 + n)].width = 8
        ws.column_dimensions[get_column_letter(4 + n)].width = 9
        ws.freeze_panes = ws.cell(hr + 1, 3)
        ws.page_setup.orientation = "landscape"
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.sheet_properties.pageSetUpPr.fitToPage = True
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


# =====================================================================
#                         PDF
# =====================================================================

def make_pdf(groups: list[dict], month) -> bytes:
    pdf = new_pdf("L")
    for g in groups:
        pdf.add_page()
        pdf.set_font("DV", "B", 14)
        pdf.cell(0, 8, "ТАБЕЛЬ обліку відвідування занять", align="C", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("DV", "", 10)
        pdf.cell(0, 6, f"{config.TABEL_ORG} · група {g['label']} ({g['time']}) · {_heading(month)}",
                 align="C", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(3)
        n = max(len(g["days"]), 1)
        w_no, w_name, w_tot = 8, 52, 14
        w_day = min(9.0, (297 - 20 - w_no - w_name - 2 * w_tot) / n)
        h_row = 6

        def header():
            pdf.set_font("DV", "B", 7)
            pdf.set_fill_color(232, 232, 232)
            x0, y0 = pdf.get_x(), pdf.get_y()
            pdf.multi_cell(w_no, h_row, "№\n ", border=1, align="C", fill=True, new_x="RIGHT", new_y="TOP")
            pdf.multi_cell(w_name, h_row, "Прізвище, ім'я\n ", border=1, align="C", fill=True,
                           new_x="RIGHT", new_y="TOP")
            for d, wd in zip(g["days"], g["weekdays"]):
                pdf.multi_cell(w_day, h_row, f"{d}\n{wd}", border=1, align="C", fill=True,
                               new_x="RIGHT", new_y="TOP")
            pdf.multi_cell(w_tot, h_row, "Був\nразів", border=1, align="C", fill=True, new_x="RIGHT", new_y="TOP")
            pdf.multi_cell(w_tot, h_row, "Не був\nразів", border=1, align="C", fill=True, new_x="RIGHT", new_y="TOP")
            pdf.set_xy(x0, y0 + 2 * h_row)

        header()
        pdf.set_font("DV", "", 8)
        for i, r in enumerate(g["rows"], start=1):
            if pdf.get_y() > 210 - 14 - h_row:
                pdf.add_page()
                header()
                pdf.set_font("DV", "", 8)
            name = r["name"] if pdf.get_string_width(r["name"]) < w_name - 2 else r["name"][:30]
            pdf.cell(w_no, h_row, str(i), border=1, align="C")
            pdf.cell(w_name, h_row, name, border=1)
            for mk in r["marks"]:
                pdf.cell(w_day, h_row, mk, border=1, align="C")
            pdf.set_font("DV", "B", 8)
            pdf.cell(w_tot, h_row, str(r["visits"]), border=1, align="C")
            pdf.cell(w_tot, h_row, str(r["missed"]), border=1, align="C", new_x="LMARGIN", new_y="NEXT")
            pdf.set_font("DV", "", 8)
        pdf.ln(4)
        pdf.set_font("DV", "", 9)
        note = f"Занять за планом: {g['planned']}"
        if g["cancelled"]:
            note += f"; скасовано: {', '.join(str(d) for d in g['cancelled'])}"
        pdf.cell(0, 6, note, new_x="LMARGIN", new_y="NEXT")
        pdf.ln(4)
        pdf.cell(0, 6, f"Тренер-викладач ____________________ {config.TABEL_TRAINER}", new_x="LMARGIN", new_y="NEXT")
        pdf.cell(0, 6, f"Дата: {today_kyiv().strftime('%d.%m.%Y')}", new_x="LMARGIN", new_y="NEXT")
    return pdf_bytes(pdf)


# =====================================================================
#                         /tabel
# =====================================================================

async def tabel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not u or not is_owner(u.id) or update.effective_chat.type != "private":
        return
    if not journal.journal_ready() or not await journal.sheet_id():
        await update.message.reply_text("Журнал не підключено: /sheet <посилання>")
        return
    sid = await journal.sheet_id()
    try:
        data = await sheets.read_groups(sid, use_cache=False)
        meta = await sheets.spreadsheet_meta(sid)
    except sheets.SheetError as e:
        await update.message.reply_text(f"⚠️ {e}")
        return
    months = []
    if data["month"]:
        months.append(data["month"])
    months += [m for m in sheets.archived_months(meta) if m not in months]
    if not months:
        await update.message.reply_text("Не бачу місяць журналу.")
        return
    rows = [[InlineKeyboardButton(journal.month_label(m).capitalize(), callback_data=f"tb:m:{m[0]}-{m[1]}")]
            for m in months[:6]]
    await update.message.reply_text("📄 Табель для ДЮСШ — за який місяць?", reply_markup=InlineKeyboardMarkup(rows))


async def tabel_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer("Лише для тренера", show_alert=True)
        return
    parts = q.data.split(":")
    if parts[1] == "m":
        await q.answer()
        ym = parts[2]
        rows = [[InlineKeyboardButton("Групи ДЮСШ: " + ", ".join(sheets.group_label(t) for t in config.TABEL_GROUPS),
                                      callback_data=f"tb:g:{ym}:d")]]
        rows += [[InlineKeyboardButton(sheets.group_label(t), callback_data=f"tb:g:{ym}:{i}")]
                 for i, t in enumerate(sheets.group_titles())]
        rows.append([InlineKeyboardButton("Усі групи", callback_data=f"tb:g:{ym}:a")])
        y, m = ym.split("-")
        await q.edit_message_text(f"📄 Табель за {journal.month_label((int(y), int(m)))} — які групи?",
                                  reply_markup=InlineKeyboardMarkup(rows))
        return
    if parts[1] == "g":
        await q.answer("Готую табель…")
        y, m = (int(x) for x in parts[2].split("-"))
        which = parts[3]
        if which == "d":
            titles = [t for t in config.TABEL_GROUPS if t in sheets.group_titles()]
        elif which == "a":
            titles = sheets.group_titles()
        else:
            titles = [sheets.group_titles()[int(which)]]
        sid = await journal.sheet_id()
        try:
            data = await sheets.read_groups(sid)
            groups = await build_data(sid, (y, m), titles, data["month"])
        except sheets.SheetError as e:
            await q.message.reply_text(f"⚠️ {e}")
            return
        await q.edit_message_text(f"📄 Табель за {journal.month_label((y, m))}: "
                                  + ", ".join(sheets.group_label(t) for t in titles))
        base = f"Tabel_FCT_{y}-{m:02d}" + ("" if len(titles) > 1 else "_" + sheets.group_label(titles[0])
                                            .replace(" ", "").replace("(", "_").replace(")", "")
                                            .replace("–", "-").replace("+", "plus"))
        total = sum(r["visits"] for g in groups for r in g["rows"])
        await q.message.reply_document(InputFile(BytesIO(make_xlsx(groups, (y, m))), filename=base + ".xlsx"),
                                       caption=f"📊 Excel — можна поправити перед здачею. Відвідувань: {total}")
        await q.message.reply_document(InputFile(BytesIO(make_pdf(groups, (y, m))), filename=base + ".pdf"),
                                       caption="🖨 PDF для друку")


def register(app):
    app.add_handler(CommandHandler("tabel", tabel_cmd))
    app.add_handler(CallbackQueryHandler(tabel_cb, pattern=r"^tb:"))
