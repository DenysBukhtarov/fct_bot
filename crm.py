"""
Міні-CRM у боті (лише для тренера):

  • Воронка пробних: наступного дня після пробного бот питає «Прийшов?» → клієнту — продовження
    (вартість, реквізити, «Я оплатив») або пропозиція іншого дня; через 4 дні — «Купив абонемент?».
    Якщо учень з таким ім'ям уже оплатив у журналі — «купив» ставиться сам. /funnel — підсумок.
  • «Давно не був»: щопонеділка — учні, яких не було 14+ днів (за журналом цього і минулого місяця),
    з кнопкою «💬 Нагадати батькам». /gone — те саме будь-коли.
  • /card Прізвище Ім'я — картка учня: група, оплати й відвідування по місяцях, останнє тренування,
    батьки в боті, телефон із запису на пробне, ДН, пропуски, звання, змагання.
"""

import logging
from datetime import date, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

import config
import db
import sheets
from common import get_text, h, is_owner, notify_admins, now_kyiv, send_user, user_link

logger = logging.getLogger(__name__)

GONE_DAYS = getattr(config, "GONE_AFTER_DAYS", 14)
GONE_MAX_DAYS = 60          # довше — вважаємо, що учень уже не займається
FOLLOWUP_DAYS = 4           # через скільки днів після «прийшов» спитати «купив?»
MAX_LEN = 3900

OUTCOME = {
    None: "⏳ без відповіді",
    "came": "✅ прийшов",
    "noshow": "❌ не прийшов",
    "joined": "🎫 купив абонемент",
    "lost": "🚫 не продовжив",
}


def _d(d) -> str:
    return f"{d.day:02d}.{d.month:02d}"


def _trial_line(b) -> str:
    age = f", {b['age']} р." if b.get("age") else ""
    return (f"<b>{h(b['name'])}</b>{age} · {h(b['direction'])} · {_d(b['day'])} о {h(b['slot_time'])}\n"
            f"📱 {h(b['phone'])}")


def _came_kb(bid) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("✅ Прийшов", callback_data=f"crm:c:{bid}"),
                                  InlineKeyboardButton("❌ Не прийшов", callback_data=f"crm:n:{bid}")]])


def _join_kb(bid) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🎫 Купив абонемент", callback_data=f"crm:j:{bid}"),
                                  InlineKeyboardButton("🚫 Не продовжив", callback_data=f"crm:l:{bid}")]])


async def _journal():
    from journal import journal_ready, sheet_id

    if not journal_ready():
        return None, None
    sid = await sheet_id()
    if not sid:
        return None, None
    return sid, await sheets.read_groups(sid)


# ---------- Воронка пробних ----------

async def _client_after_trial(bot, b, came: bool):
    if came:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("💳 Вартість", callback_data="crm:pr"),
             InlineKeyboardButton("🧾 Реквізити", callback_data="pm:req")],
            [InlineKeyboardButton("✅ Я оплатив — надіслати квитанцію", callback_data="menu:pay")],
        ])
        text = (f"🥊 Дякуємо, що прийшли на пробне тренування, {h(b['name'])}!\n\n"
                "Як враження? Щоб тренуватися далі — оберіть абонемент і оплатіть зручним способом. "
                "Питання — пишіть тренеру @Denis_Bukhtarov 🙂")
    else:
        kb = None
        text = ("😔 Шкода, що не вдалося прийти на пробне заняття.\n\n"
                "Оберіть інший зручний день: /trial — ми чекаємо 🥊")
    await send_user(bot, b["user_id"], text, reply_markup=kb)


async def _paid_in_journal(data, name: str) -> bool:
    if not data:
        return False
    return any(sheets.student_total(s) > 0 for s in sheets.find_students(data, name))


async def funnel_tick(bot, now) -> int:
    today = now.date()
    sent = 0
    for b in await db.trials_to_ask(today):
        if not await db.once(f"trialq:{b['id']}"):
            continue
        await notify_admins(bot, f"🆕 <b>Пробне заняття</b>\n\n{_trial_line(b)}\n\nПрийшов на тренування?",
                            reply_markup=_came_kb(b["id"]))
        sent += 1
    came = await db.trials_came_before(FOLLOWUP_DAYS)
    if came:
        try:
            _, data = await _journal()
        except sheets.SheetError:
            data = None
        for b in came:
            if await _paid_in_journal(data, b["name"]):
                if await db.set_trial_outcome(b["id"], "joined", ("came",)):
                    await notify_admins(bot, f"🎉 <b>{h(b['name'])}</b> після пробного вже оплатив — "
                                             "у воронці позначено «купив абонемент».")
                    sent += 1
                continue
            if not await db.once(f"trialf:{b['id']}"):
                continue
            await notify_admins(bot, f"❓ <b>Пробне було {_d(b['day'])}</b>\n\n{_trial_line(b)}\n\n"
                                     "Купив абонемент?", reply_markup=_join_kb(b["id"]))
            sent += 1
    return sent


async def cmd_funnel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    days = 30
    if context.args and context.args[0].isdigit():
        days = max(1, min(365, int(context.args[0])))
    since = now_kyiv().date() - timedelta(days=days)
    rows = [b for b in await db.trials_since(since) if b["status"] in ("new", "confirmed")]
    if not rows:
        await update.message.reply_text(f"За {days} днів записів на пробне немає.")
        return
    past = [b for b in rows if b["day"] < now_kyiv().date()]
    cnt = {k: sum(1 for b in past if b.get("outcome") == k) for k in OUTCOME}
    came = cnt["came"] + cnt["joined"] + cnt["lost"]
    conv = f"{round(100 * cnt['joined'] / came)}%" if came else "—"
    lines = [f"📈 <b>Воронка пробних за {days} днів</b>", "",
             f"Записались: {len(rows)} (ще попереду: {len(rows) - len(past)})",
             f"Прийшли: {came} · не прийшли: {cnt['noshow']} · без відповіді: {cnt[None]}",
             f"Купили абонемент: {cnt['joined']} · не продовжили: {cnt['lost']}",
             f"Конверсія «прийшов → купив»: <b>{conv}</b>"]
    open_ = [b for b in past if b.get("outcome") in (None, "came")]
    if open_:
        lines += ["", "<b>Потребують рішення:</b>"]
        lines += [f"• {h(b['name'])} — {_d(b['day'])}, {OUTCOME[b.get('outcome')]}" for b in open_[:20]]
    kb = None
    if open_:
        rows_kb = []
        for b in open_[:8]:
            if b.get("outcome") is None:
                rows_kb.append([InlineKeyboardButton(f"✅ {b['name']} прийшов", callback_data=f"crm:c:{b['id']}"),
                                InlineKeyboardButton("❌ ні", callback_data=f"crm:n:{b['id']}")])
            else:
                rows_kb.append([InlineKeyboardButton(f"🎫 {b['name']} купив", callback_data=f"crm:j:{b['id']}"),
                                InlineKeyboardButton("🚫 ні", callback_data=f"crm:l:{b['id']}")])
        kb = InlineKeyboardMarkup(rows_kb)
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=kb)


# ---------- Давно не був ----------

def _prev(month):
    y, m = month
    return (y - 1, 12) if m == 1 else (y, m - 1)


async def gone_students(sid, data, today: date) -> list[tuple[dict, date, int]]:
    from reports import load_month

    month = data.get("month")
    if not month:
        return []
    prev = None
    try:
        prev = await load_month(sid, _prev(month))
    except sheets.SheetError as e:
        logger.warning("Давно не був: минулий місяць недоступний: %s", e)
    out = []
    for title in sheets.group_titles():
        for s in data["groups"].get(title, []):
            last = None
            visit_days = [d for d in s["days"] if d <= 31]
            if visit_days:
                try:
                    last = date(month[0], month[1], max(visit_days))
                except ValueError:
                    last = None
            if last is None and prev:
                pm = prev.get("month") or _prev(month)
                old = sheets.find_students(prev, s["name"], title) or sheets.find_students(prev, s["name"])
                pdays = [d for o in old for d in o["days"]]
                if pdays:
                    try:
                        last = date(pm[0], pm[1], max(pdays))
                    except ValueError:
                        last = None
            if last is None or last > today:
                continue
            ago = (today - last).days
            if GONE_DAYS <= ago <= GONE_MAX_DAYS:
                out.append((s, last, ago))
    out.sort(key=lambda x: -x[2])
    return out


async def gone_report(sid, data, today):
    gone = await gone_students(sid, data, today)
    if not gone:
        return None, None
    links = await db.approved_student_links()
    titles = sheets.group_titles()
    lines = [f"👋 <b>Давно не були на тренуванні ({GONE_DAYS}+ днів): {len(gone)}</b>", ""]
    btns = []
    for s, last, ago in gone:
        linked = any(l["sheet"] == s["sheet"] and sheets.name_matches(l["name"], s["name"]) for l in links)
        lines.append(f"• {h(s['name'])} ({h(sheets.group_label(s['sheet']))}) — {ago} дн., "
                     f"востаннє {_d(last)}" + (" · 👨‍👩‍👧 у боті" if linked else ""))
        if linked and len(btns) < 10:
            btns.append([InlineKeyboardButton(f"💬 Нагадати батькам: {s['name']}",
                                              callback_data=f"crm:gp:{titles.index(s['sheet'])}:{s['row']}")])
    text = "\n".join(lines)
    if len(text) > MAX_LEN:
        text = text[:MAX_LEN].rsplit("\n", 1)[0] + "\n…"
    if btns:
        text += "\n\nКнопки нижче надсилають батькам м'яке «Сумуємо, чекаємо на тренуванні»."
    return text, (InlineKeyboardMarkup(btns) if btns else None)


async def gone_tick(bot, now) -> int:
    if now.weekday() != 0:
        return 0
    y, w, _ = now.isocalendar()
    sid, data = await _journal()
    if not data or not await db.once(f"gone:{y}-{w:02d}"):
        return 0
    text, kb = await gone_report(sid, data, now.date())
    if text:
        await notify_admins(bot, text, reply_markup=kb)
        return 1
    return 0


async def cmd_gone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    try:
        sid, data = await _journal()
    except sheets.SheetError as e:
        await update.message.reply_text(f"Журнал недоступний: {e}")
        return
    if not data:
        await update.message.reply_text("Журнал не підключено (/sheet).")
        return
    text, kb = await gone_report(sid, data, now_kyiv().date())
    await update.message.reply_text(text or f"👍 Усі учні були на тренуванні за останні {GONE_DAYS} днів.",
                                    parse_mode=ParseMode.HTML, reply_markup=kb)


async def _gone_ping(q, context, gi: int, row: int):
    sid, data = await _journal()
    titles = sheets.group_titles()
    if not data or gi >= len(titles):
        await q.answer("Журнал недоступний", show_alert=True)
        return
    s = next((x for x in data["groups"].get(titles[gi], []) if x["row"] == row), None)
    if not s:
        await q.answer("Учня не знайдено в журналі", show_alert=True)
        return
    links = [l for l in await db.approved_student_links()
             if l["sheet"] == s["sheet"] and sheets.name_matches(l["name"], s["name"])]
    if not links:
        await q.answer("Батьки цього учня не підключені до бота", show_alert=True)
        return
    if not await db.once(f"goneping:{now_kyiv().date()}:{s['sheet']}:{s['row']}"):
        await q.answer("Сьогодні вже нагадували", show_alert=True)
        return
    sent = 0
    for uid in {l["user_id"] for l in links}:
        if await send_user(context.bot, uid,
                           f"👋 Давно не бачили <b>{h(s['name'])}</b> на тренуваннях — сумуємо 🥊\n\n"
                           "Чекаємо в залі! Якщо щось завадило — напишіть тренеру @Denis_Bukhtarov."):
            sent += 1
    await q.answer(f"Надіслано: {sent}", show_alert=True)


# ---------- Картка учня ----------

MONTHS_SHORT = ["", "січ", "лют", "бер", "кві", "тра", "чер", "лип", "сер", "вер", "жов", "лис", "гру"]


async def card_text(sid, data, s) -> str:
    from reports import available_months, load_month

    name, sheet = s["name"], s["sheet"]
    today = now_kyiv().date()
    lines = [f"🪪 <b>{h(name)}</b>", f"{h(sheets.group_label(sheet))} · {h(s['kind'] or '—')}", ""]

    # Оплати й відвідування по місяцях
    hist, last = [], None
    try:
        months = (await available_months(sid))[:6]
    except sheets.SheetError:
        months = [data["month"]] if data.get("month") else []
    for m in months:
        try:
            md = await load_month(sid, m)
        except sheets.SheetError:
            md = None
        if not md:
            continue
        st = sheets.find_students(md, name, sheet) or sheets.find_students(md, name)
        if not st:
            continue
        x = st[0]
        visits, total = sheets.student_visits(x), sheets.student_total(x)
        if x["days"] and last is None:
            try:
                last = date(m[0], m[1], max(x["days"]))
            except ValueError:
                pass
        from journal import money

        hist.append(f"• {MONTHS_SHORT[m[1]]} {m[0]} — {visits} трен., "
                    + (f"{money(total)} грн" if total > 0 else "не оплачено"))
    if last:
        lines.append(f"📅 Останнє тренування: {_d(last)} ({(today - last).days} дн. тому)")
    if hist:
        lines += ["📊 <b>По місяцях</b>"] + hist
    lines.append("")

    # Батьки в боті
    links = [l for l in await db.all_student_links()
             if l["sheet"] == sheet and sheets.name_matches(l["name"], name)]
    if links:
        users = await db.users_by_ids([l["user_id"] for l in links])
        lines.append("👨‍👩‍👧 <b>У боті</b>")
        for l in links:
            u = users.get(l["user_id"]) or {}
            full = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x) or None
            state = {"approved": "", "pending": " (очікує підтвердження)"}.get(l["status"], f" ({l['status']})")
            lines.append(f"• {user_link(l['user_id'], full, u.get('username'))}{state}")
    else:
        lines.append("👨‍👩‍👧 Батьки ще не підключені до бота (/link)")

    trials = [b for b in await db.all_trials_recent() if sheets.name_matches(b["name"], name)]
    if trials:
        b = trials[0]
        lines.append(f"📱 {h(b['phone'])} — із запису на пробне {_d(b['day'])}.{b['day'].year}")
    bdays = [b for b in await db.all_birthdays() if sheets.name_matches(b["name"], name)]
    if bdays:
        lines.append(f"🎂 День народження: {bdays[0]['day']:02d}.{bdays[0]['month']:02d}")
    abs_ = await db.absences_for(sheet, name, today - timedelta(days=60))
    if abs_:
        from absence import reason_text

        lines.append(f"🙅 Пропусків з попередженням за 60 днів: {len(abs_)} "
                     f"(останній {_d(abs_[0]['day'])} — {reason_text(abs_[0]['reason'])})")
    try:
        import ranks

        rk = await ranks.student_ranks_text(name)
        if rk:
            lines += ["", "🥋 <b>Звання</b>"] + rk
    except Exception as e:
        logger.warning("Картка: звання: %s", e)
    comps = []
    for uid in {l["user_id"] for l in links if l["status"] == "approved"}:
        for r in await db.user_comp_regs(uid, today):
            if sheets.name_matches(r["name"], name):
                comps.append(f"• {h(r['title'])} — {_d(r['day'])}")
    if comps:
        lines += ["", "🏆 <b>Змагання</b>"] + sorted(set(comps))
    text = "\n".join(lines)
    return text if len(text) <= MAX_LEN else text[:MAX_LEN] + "…"


async def cmd_card(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    query = " ".join(context.args or []).strip()
    if not query:
        context.user_data["await_card"] = True
        context.user_data["in_flow"] = True
        await update.message.reply_text("🪪 Чию картку показати? Напишіть прізвище та ім'я учня:")
        return
    await _show_card(update, query)


async def card_name_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Ім'я після /card без аргументів."""
    if not context.user_data.get("await_card"):
        return
    context.user_data.pop("await_card", None)
    context.user_data.pop("in_flow", None)
    from common import MENU_TEXTS

    text = (update.message.text or "").strip()
    if not text or text in MENU_TEXTS or not is_owner(update.effective_user.id):
        return
    await _show_card(update, text)


async def _show_card(update: Update, query: str):
    try:
        sid, data = await _journal()
    except sheets.SheetError as e:
        await update.message.reply_text(f"Журнал недоступний: {e}")
        return
    if not data:
        await update.message.reply_text("Журнал не підключено (/sheet).")
        return
    found = sheets.find_students(data, query)
    if len(found) == 1:
        msg = await update.message.reply_text("⏳ Збираю картку…")
        await msg.edit_text(await card_text(sid, data, found[0]), parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True)
        return
    cands = found or [s for s in sheets.suggest_students(data, query, limit=6)]
    if not cands:
        await update.message.reply_text("Учня з таким ім'ям у журналі не знайдено.")
        return
    titles = sheets.group_titles()
    rows = [[InlineKeyboardButton(f"{s['name']} · {sheets.group_label(s['sheet'])}",
                                  callback_data=f"crm:k:{titles.index(s['sheet'])}:{s['row']}")] for s in cands]
    await update.message.reply_text("Кого показати?" if found else "Точного збігу немає. Можливо:",
                                    reply_markup=InlineKeyboardMarkup(rows))


# ---------- Кнопки ----------

async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    parts = q.data.split(":")
    act = parts[1]
    if act == "pr":  # вартість — для клієнта
        await q.answer()
        text, mode = await get_text("prices")
        try:
            await q.message.reply_text(text or "Ціни уточнюйте в тренера @Denis_Bukhtarov", parse_mode=mode,
                                       disable_web_page_preview=True)
        except Exception:
            await q.message.reply_text(text or "Ціни уточнюйте в тренера @Denis_Bukhtarov",
                                       disable_web_page_preview=True)
        return
    if not is_owner(q.from_user.id):
        await q.answer("Лише для тренера", show_alert=True)
        return
    if act == "gp":
        await _gone_ping(q, context, int(parts[2]), int(parts[3]))
        return
    if act == "k":
        await q.answer()
        sid, data = await _journal()
        titles = sheets.group_titles()
        gi, row = int(parts[2]), int(parts[3])
        s = next((x for x in (data or {"groups": {}})["groups"].get(titles[gi] if gi < len(titles) else "", [])
                  if x["row"] == row), None)
        if not s:
            await q.edit_message_text("Учня не знайдено — журнал змінився. Спробуйте /card ще раз.")
            return
        await q.edit_message_text("⏳ Збираю картку…")
        await q.edit_message_text(await card_text(sid, data, s), parse_mode=ParseMode.HTML,
                                  disable_web_page_preview=True)
        return
    bid = int(parts[2])
    flow = {"c": ("came", (None, "noshow")), "n": ("noshow", (None, "came")),
            "j": ("joined", (None, "came", "noshow", "lost")), "l": ("lost", (None, "came", "noshow", "joined"))}
    outcome, only_from = flow[act]
    b = await db.set_trial_outcome(bid, outcome, only_from)
    if not b:
        await q.answer("Вже позначено")
        return
    await q.answer("Готово")
    note = f"\n\n<b>{OUTCOME[outcome]}</b>"
    kb = _join_kb(bid) if outcome == "came" else None
    try:
        await q.edit_message_text((q.message.text_html or "") + note, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception:
        pass
    if outcome in ("came", "noshow"):
        await _client_after_trial(context.bot, b, came=(outcome == "came"))


# ---------- Реєстрація ----------

async def remind(bot) -> int:
    now = now_kyiv()
    if not (config.MORNING_HOUR <= now.hour < 21) or not db.enabled():
        return 0
    sent = 0
    for fn in (funnel_tick, gone_tick):
        try:
            sent += await fn(bot, now)
        except sheets.SheetError as e:
            logger.warning("%s: журнал недоступний: %s", fn.__name__, e)
    return sent


def register(app):
    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("card", cmd_card, filters=private))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, card_name_input), group=20)
    app.add_handler(CommandHandler("funnel", cmd_funnel, filters=private))
    app.add_handler(CommandHandler("gone", cmd_gone, filters=private))
    app.add_handler(CallbackQueryHandler(callback, pattern=r"^crm:(pr|gp:\d+:\d+|k:\d+:\d+|[cnjl]:\d+)$"))
