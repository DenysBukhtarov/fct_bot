"""
Квитанції батькам в особисті — автоматично.

Щойно в журналі з'являється оплата (через «Я оплатив» у боті або вписана тренером вручну в таблицю),
бот надсилає квитанцію-картинку всім батькам, підключеним до цього учня (/link). У групу нічого не йде.

  • кожна оплата (учень + день + сума) — рівно одна квитанція;
  • враховуються оплати починаючи з дня ввімкнення функції (старі не розсилаються);
  • вночі не надсилає — накопичене піде зранку;
  • тренеру — коротке повідомлення, кому надіслано і в кого батьки ще не підключені.
  • /receipt Прізвище Ім'я — показати (собі) квитанцію за останню оплату учня.
"""

import io
import logging
from datetime import date

from telegram import InputFile, Update
from telegram.ext import CommandHandler, ContextTypes, MessageHandler, filters

import config
import db
import sheets
from common import h, is_owner, notify_admins, now_kyiv, send_user

logger = logging.getLogger(__name__)

import os

FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")


def receipt_png(number: str, paid_on: date, name: str, group: str, service: str, amount, issued: date) -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    from journal import money

    W, H = 1000, 640
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    f_title = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans-Bold.ttf", 36)
    f_sub = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans-Bold.ttf", 24)
    f_lbl = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans.ttf", 22)
    f_val = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans-Bold.ttf", 26)
    d.rectangle([0, 0, W, 150], fill="#F5E04A")
    d.text((W // 2, 45), "КВИТАНЦІЯ ПРО ОПЛАТУ", font=f_title, fill="#1E2A3A", anchor="mm")
    d.text((W // 2, 92), getattr(config, "RECEIPT_ORG", "Fight Club Tornado · Калуш"), font=f_sub,
           fill="#1E2A3A", anchor="mm")
    from journal import MONTHS

    d.text((W // 2, 126), f"{MONTHS[paid_on.month].capitalize()} {paid_on.year}", font=f_lbl, fill="#1E2A3A",
           anchor="mm")
    rows = [("Квитанція №", number), ("Дата оплати", f"{paid_on:%d.%m.%Y}"), ("Отримано від", name),
            ("Група / послуга", f"{group} · {service}"), ("Сума", f"{money(amount)} грн"),
            ("Дата видачі квитанції", f"{issued:%d.%m.%Y}")]
    y = 185
    for lbl, val in rows:
        d.text((50, y), lbl, font=f_lbl, fill="#555555")
        d.text((330, y - 3), val, font=f_val, fill="#111111")
        y += 52
        d.line([(50, y - 12), (W - 50, y - 12)], fill="#DDDDDD", width=2)
    d.text((50, y + 20), "Отримав кошти:", font=f_lbl, fill="#555555")
    d.text((330, y + 17), getattr(config, "RECEIPT_SIGNER", "тренер Бухтарьов Д. О."), font=f_val, fill="#111111")
    d.text((W // 2, H - 30), "Дякуємо, що тренуєтесь з нами!", font=f_lbl, fill="#888888", anchor="mm")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


async def _next_number(y: int, m: int) -> str:
    key = f"rcpt_seq:{y}-{m:02d}"
    cur = await db.get_setting(key)
    n = int(cur or 0) + 1
    await db.set_setting(key, str(n))
    return f"{y % 100:02d}{m:02d}-{n}"


def _service(kind: str, month) -> str:
    from journal import MONTHS, is_subscription

    if is_subscription(kind):
        return f"Абонемент ({MONTHS[month[1]]})"
    return kind or "Оплата"


async def remind(bot) -> int:
    from journal import journal_ready, money, sheet_id

    if not getattr(config, "RECEIPTS_TO_PARENTS", True) or not journal_ready() or not db.enabled():
        return 0
    now = now_kyiv()
    if not (8 <= now.hour < 22):
        return 0
    start = await db.get_setting("rcpt_start")
    if not start:
        await db.set_setting("rcpt_start", now.date().isoformat())
        start = now.date().isoformat()
    start = date.fromisoformat(start)
    sid = await sheet_id()
    if not sid:
        return 0
    data = await sheets.read_groups(sid)
    month = data.get("month")
    if not month:
        return 0
    links = await db.approved_student_links()
    sent_names, unlinked = [], []
    for title in sheets.group_titles():
        for s in data["groups"].get(title, []):
            for day, v in sorted(s["days"].items()):
                if not v or v <= 0:
                    continue
                try:
                    paid_on = date(month[0], month[1], day)
                except ValueError:
                    continue
                if paid_on < start or paid_on > now.date():
                    continue
                key = f"rcpt:{month[0]}-{month[1]:02d}:{title}:{s['name']}:{day}:{v}"
                parents = {l["user_id"] for l in links
                           if l["sheet"] == title and sheets.name_matches(l["name"], s["name"])}
                if not parents:
                    if await db.once(key + ":nolink"):
                        unlinked.append(f"{s['name']} ({money(v)} грн)")
                    continue
                if not await db.once(key):
                    continue
                number = await _next_number(*month)
                try:
                    png = receipt_png(number, paid_on, s["name"], sheets.group_label(title),
                                      _service(s["kind"], month), v, now.date())
                except Exception as e:
                    logger.warning("Квитанція-картинка не створена: %s", e)
                    png = None
                caption = (f"🧾 <b>Квитанція № {number}</b>\n{h(s['name'])} — {money(v)} грн, "
                           f"{paid_on:%d.%m.%Y}\n{h(sheets.group_label(title))} · {h(_service(s['kind'], month))}\n\n"
                           "Дякуємо! 🥊")
                ok = 0
                for uid in parents:
                    try:
                        if png:
                            await bot.send_photo(uid, InputFile(io.BytesIO(png), filename=f"receipt_{number}.png"),
                                                 caption=caption, parse_mode="HTML")
                            ok += 1
                        elif await send_user(bot, uid, caption):
                            ok += 1
                    except Exception as e:
                        logger.warning("Квитанцію %s не надіслано %s: %s", number, uid, e)
                if ok:
                    sent_names.append(f"{s['name']} ({money(v)} грн)")
    if sent_names or unlinked:
        lines = []
        if sent_names:
            lines.append("🧾 <b>Квитанції надіслано батькам:</b> " + h(", ".join(sent_names)))
        if unlinked:
            names = ", ".join(unlinked[:8]) + (f" і ще {len(unlinked) - 8}" if len(unlinked) > 8 else "")
            lines.append(f"ℹ️ Ще {len(unlinked)} опл. — батьки не підключені до бота: {h(names)}.\n"
                         "Квитанцію можна взяти вручну: /receipt Прізвище Ім'я")
        await notify_admins(bot, "\n\n".join(lines))
    return len(sent_names)


async def cmd_receipt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Тренеру: квитанція за останню оплату учня (щоб переслати вручну)."""
    from journal import journal_ready, money, sheet_id

    if not is_owner(update.effective_user.id):
        return
    query = " ".join(context.args or []).strip()
    if not query:
        context.user_data["await_receipt"] = True
        context.user_data["in_flow"] = True
        await update.message.reply_text("🧾 Чия квитанція? Напишіть прізвище та ім'я учня:")
        return
    await _send_receipt(update, query)


async def receipt_name_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.user_data.pop("await_receipt", None):
        return
    context.user_data.pop("in_flow", None)
    from common import MENU_TEXTS

    text = (update.message.text or "").strip()
    if text and text not in MENU_TEXTS and is_owner(update.effective_user.id):
        await _send_receipt(update, text)


async def _send_receipt(update: Update, query: str):
    from journal import journal_ready, money, sheet_id
    if not journal_ready() or not (sid := await sheet_id()):
        await update.message.reply_text("Журнал не підключено (/sheet).")
        return
    data = await sheets.read_groups(sid)
    month = data["month"]
    found = sheets.find_students(data, query)
    if not found:
        await update.message.reply_text("Учня не знайдено в журналі цього місяця.")
        return
    s = found[0]
    pays = [(d, v) for d, v in sorted(s["days"].items()) if v and v > 0]
    if not pays:
        await update.message.reply_text(f"У {s['name']} цього місяця немає оплат у журналі.")
        return
    day, v = pays[-1]
    paid_on = date(month[0], month[1], day)
    number = await _next_number(*month)
    png = receipt_png(number, paid_on, s["name"], sheets.group_label(s["sheet"]), _service(s["kind"], month), v,
                      now_kyiv().date())
    await update.message.reply_photo(InputFile(io.BytesIO(png), filename=f"receipt_{number}.png"),
                                     caption=f"🧾 № {number} · {s['name']} — {money(v)} грн. Можна переслати батькам.")


def register(app):
    app.add_handler(CommandHandler("receipt", cmd_receipt, filters=filters.ChatType.PRIVATE))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, receipt_name_input),
                    group=21)
