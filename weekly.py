"""
Тижневий звіт і резервна копія бази.

  • Щонеділі о WEEKLY_REPORT_HOUR (20:00) — звіт тренеру за тиждень (пн–нд): оплати й відвідування
    (порівняно з минулим тижнем), нові учні в журналі, нові підключення в боті, пробні заняття,
    хто давно не був, пропуски з попередженням, що чекає рішення, боржники.
  • Щонеділі — резервна копія бази (усі таблиці бота) файлом .zip у Telegram. /backup — зробити зараз.
    /report — тижневий звіт зараз.
"""

import io
import json
import logging
import zipfile
from datetime import date, datetime, timedelta
from decimal import Decimal

from telegram import InputFile, Update
from telegram.constants import ParseMode
from telegram.ext import CommandHandler, ContextTypes, filters

import config
import db
import sheets
from common import h, is_owner, notify_admins, now_kyiv

logger = logging.getLogger(__name__)

REPORT_HOUR = getattr(config, "WEEKLY_REPORT_HOUR", 20)
TABLES = ["fct_users", "fct_groups", "fct_bookings", "fct_payments", "fct_subscriptions", "fct_birthdays",
          "fct_settings", "fct_warnings", "fct_students", "fct_student_info", "fct_absences", "fct_cancellations",
          "fct_comps", "fct_comp_regs", "fct_ranks", "fct_kv"]


def _arrow(cur, prev) -> str:
    from journal import money

    if prev is None:
        return ""
    if cur > prev:
        return f" ⬆️ (минулого тижня {money(prev)})"
    if cur < prev:
        return f" ⬇️ (минулого тижня {money(prev)})"
    return " (як минулого тижня)"


async def _month_cache(sid, months):
    from reports import load_month

    out = {}
    for m in months:
        try:
            out[m] = await load_month(sid, m)
        except sheets.SheetError:
            out[m] = None
    return out


def _week_numbers(cache, days: list[date]):
    """→ (сума оплат, к-сть оплат, відвідувань, {група: сума})."""
    from reports import day_numbers

    total = cnt = visits = 0
    by_group = {}
    for d in days:
        data = cache.get((d.year, d.month))
        if not data:
            continue
        pays, vis = day_numbers(data, d.day)
        total += sum(v for _, _, v in pays)
        cnt += len(pays)
        visits += sum(len(x) for x in vis.values())
        for t, _, v in pays:
            by_group[t] = by_group.get(t, 0) + v
    return total, cnt, visits, by_group


def _new_students(cache, days: list[date]) -> list[tuple[str, str]]:
    """Учні, у яких перша активність у журналі припала на цей тиждень (і не було в минулому місяці)."""
    out = []
    months = sorted({(d.year, d.month) for d in days})
    cur = cache.get(months[-1])
    if not cur:
        return out
    m = months[-1]
    prev_m = (m[0] - 1, 12) if m[1] == 1 else (m[0], m[1] - 1)
    prev = cache.get(prev_m)
    week_days = {d.day for d in days if (d.year, d.month) == m}
    for title, studs in cur["groups"].items():
        for s in studs:
            if not s["days"]:
                continue
            first = min(s["days"])
            if first not in week_days:
                continue
            if prev and any(sheets.student_visits(x) or sheets.student_total(x)
                            for x in sheets.find_students(prev, s["name"])):
                continue
            out.append((title, s["name"]))
    return out


async def report_text(today: date) -> str:
    from admin_tools import debtors_text
    from journal import journal_ready, money, sheet_id

    start = today - timedelta(days=today.weekday())          # понеділок цього тижня
    days = [start + timedelta(days=i) for i in range((today - start).days + 1)]
    prev_days = [d - timedelta(days=7) for d in days]
    lines = [f"🗓 <b>Тижневий звіт {start:%d.%m}–{today:%d.%m}</b>"]

    if journal_ready() and (sid := await sheet_id()):
        months = sorted({(d.year, d.month) for d in days + prev_days})
        months.append(((months[0][0] - 1, 12) if months[0][1] == 1 else (months[0][0], months[0][1] - 1)))
        cache = await _month_cache(sid, sorted(set(months)))
        total, cnt, visits, by_group = _week_numbers(cache, days)
        p_total, _, p_visits, _ = _week_numbers(cache, prev_days)
        lines += ["", f"💳 <b>Оплати: {money(total)} грн</b> · {cnt}" + _arrow(total, p_total)]
        for t in sheets.group_titles():
            if by_group.get(t):
                lines.append(f"   • {h(sheets.group_label(t))} — {money(by_group[t])} грн")
        lines.append(f"🥊 <b>Відвідувань: {visits}</b>" + _arrow(visits, p_visits))
        new = _new_students(cache, days)
        if new:
            lines.append(f"🆕 <b>Нові учні в журналі: {len(new)}</b> — "
                         + ", ".join(f"{h(n)} ({h(sheets.group_label(t))})" for t, n in new[:10]))
        try:
            from crm import GONE_DAYS, gone_students

            cur = cache.get((today.year, today.month))
            if cur:
                gone = await gone_students(sid, cur, today)
                if gone:
                    lines.append(f"👋 <b>Давно не були ({GONE_DAYS}+ дн.): {len(gone)}</b> — "
                                 + ", ".join(h(s["name"]) for s, _, _ in gone[:5])
                                 + (" …" if len(gone) > 5 else "") + " (/gone)")
        except Exception as e:
            logger.warning("Тижневий звіт: давно не були: %s", e)
    else:
        lines += ["", "📒 Журнал не підключено — оплати й відвідування не враховано."]

    # База бота
    s = await db.stats(today)
    links = [l for l in await db.all_student_links() if l["created_at"].date() >= start]
    trials = [b for b in await db.trials_since(start - timedelta(days=7)) if b["status"] in ("new", "confirmed")]
    came = sum(1 for b in trials if b.get("outcome") in ("came", "joined", "lost"))
    joined = sum(1 for b in trials if b.get("outcome") == "joined")
    absences = 0
    for d in days:
        absences += len(await db.absences_on(d))
    lines += ["",
              f"📲 Нових користувачів бота: {s['users_new']} · нових підключень учнів: {len(links)}",
              f"🆓 Пробні (2 тижні): записались {len(trials)}, прийшли {came}, купили {joined} (/funnel)",
              f"🙅 Попередили про пропуск: {absences}"]
    waiting = []
    if s["b_pending"]:
        waiting.append(f"заявок — {s['b_pending']}")
    if s["p_pending"]:
        waiting.append(f"оплат на перевірку — {s['p_pending']}")
    pending_links = sum(1 for l in await db.all_student_links() if l["status"] == "pending")
    if pending_links:
        waiting.append(f"підключень учнів — {pending_links}")
    if waiting:
        lines.append("⏳ Чекають рішення: " + ", ".join(waiting))
    debt = await debtors_text(today)
    lines += ["", debt if debt else "💸 Боржників немає 👍"]
    text = "\n".join(lines)
    return text if len(text) < 4000 else text[:3990] + "…"


# ---------- Резервна копія ----------

def _jsonable(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    return v


async def make_backup() -> tuple[bytes, dict]:
    buf = io.BytesIO()
    counts = {}
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for t in TABLES:
            try:
                rows = await db._fetch(f"SELECT * FROM {t}")
            except Exception as e:
                logger.warning("Копія: таблиця %s: %s", t, e)
                continue
            counts[t] = len(rows)
            z.writestr(f"{t}.json", json.dumps([{k: _jsonable(v) for k, v in r.items()} for r in rows],
                                               ensure_ascii=False, indent=1))
        z.writestr("README.txt", "Резервна копія бази FCT-бота. Кожен файл — одна таблиця (JSON).\n"
                                 f"Створено: {now_kyiv():%d.%m.%Y %H:%M} (Київ).\n"
                                 "Містить персональні дані — зберігайте в надійному місці, нікому не пересилайте.\n")
    return buf.getvalue(), counts


async def send_backup(bot) -> bool:
    data, counts = await make_backup()
    n = sum(counts.values())
    await notify_admins(bot, f"💾 <b>Резервна копія бази</b> — {len(counts)} таблиць, {n} записів.\n"
                             "Збережіть файл у надійне місце (є персональні дані). Якщо з базою щось станеться — "
                             "з нього все відновиться.",
                        document=InputFile(io.BytesIO(data), filename=f"fct_backup_{now_kyiv():%Y-%m-%d}.zip"))
    return True


# ---------- Запуск ----------

async def remind(bot) -> int:
    now = now_kyiv()
    if now.weekday() != 6 or now.hour < REPORT_HOUR or not db.enabled():
        return 0
    y, w, _ = now.isocalendar()
    sent = 0
    if await db.once(f"weekly-report:{y}-{w:02d}"):
        try:
            await notify_admins(bot, await report_text(now.date()))
            sent += 1
        except Exception as e:
            logger.error("Тижневий звіт: %s", e)
    if getattr(config, "WEEKLY_BACKUP", True) and await db.once(f"backup:{y}-{w:02d}"):
        try:
            await send_backup(bot)
            sent += 1
        except Exception as e:
            logger.error("Резервна копія: %s", e)
    return sent


async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id) or not db.enabled():
        return
    msg = await update.message.reply_text("⏳ Збираю звіт…")
    await msg.edit_text(await report_text(now_kyiv().date()), parse_mode=ParseMode.HTML)


async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id) or not db.enabled():
        return
    await update.message.reply_text("⏳ Роблю копію…")
    await send_backup(context.bot)


def register(app):
    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("report", cmd_report, filters=private))
    app.add_handler(CommandHandler("backup", cmd_backup, filters=private))
