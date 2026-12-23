"""
Бот у групі Telegram: допомагає батькам і учасникам, не показуючи нічого особистого.

  • Публічне (можна в групі): /help, /schedule, /prices, /address, /contact, /rules, /directions, /trainers
    і ті самі кнопки-тексти («📅 Розклад» тощо).
  • Відповіді на часті питання: якщо в групі пишуть «розклад», «скільки коштує», «реквізити», «пробне»,
    «не прийде» тощо — бот коротко відповідає або дає кнопку в особистий чат (не частіше ніж раз на 10 хв
    на тему в одній групі). Працює, коли бот — адміністратор групи (інакше Telegram не показує йому повідомлення).
  • Усе особисте (/my, /paid, /book, /link, /absent, /birthday, /mydata, адмін-команди) у групі НЕ виконується:
    бот відповідає кнопкою «Відкрити в особистому чаті». Так оплати, абонементи й дані дітей не потрапляють у групу.
"""

import logging
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import ApplicationHandlerStop, ContextTypes, MessageHandler, filters

import config
from common import get_text

logger = logging.getLogger(__name__)

GROUPS = filters.ChatType.GROUPS

# Команда в групі → ключ тексту (публічна інформація)
PUBLIC_COMMANDS = {
    "schedule": "schedule", "prices": "prices", "address": "address", "contact": "contact",
    "rules": "rules", "directions": "directions", "trainers": "trainers",
}
PUBLIC_BUTTONS = {
    "📅 Розклад": "schedule", "💳 Вартість": "prices", "📍 Адреса": "address", "📞 Зв'язок": "contact",
    "📜 Правила": "rules", "🥊 Напрямки": "directions", "👨‍🏫 Тренери": "trainers",
}
MODERATION = {"warn", "unwarn", "warns"}

# Особисте → куди вести в особистому чаті (параметр /start)
PERSONAL = {
    "book": ("📝 Записатися", "book"), "trial": ("🆓 Пробне заняття", "trial"),
    "paid": ("✅ Я оплатив", "pay"), "my": ("🎫 Мій абонемент", "my"), "link": ("➕ Підключити учня", "link"),
    "absent": ("🙅 Не прийде сьогодні", "absent"), "birthday": ("🎂 День народження", "birthday"),
}
PERSONAL_BUTTONS = {
    "📝 Записатися": "book", "🆓 Пробне заняття": "trial", "✅ Я оплатив": "paid", "🎫 Мій абонемент": "my",
    "🧾 Реквізити": "paid",
}

# Часті питання: тема → (шаблони, тип відповіді)
FAQ = [
    ("schedule", r"розклад|графік|о котр\w* (трен|занятт)|коли (трен|занятт)|у скільки (трен|занятт)", "text"),
    ("prices", r"скільки кошту|вартіст|\bціна\b|\bціни\b|по ч[оеі]му|скільки (за|кошт) абонемент", "text"),
    ("address", r"адрес|де (зал|знаходит|ви знаходит|трен)|як (дійти|доїхати|знайти зал)", "text"),
    ("payment", r"реквізит|як оплатити|куди (оплатити|платити|скинути)|номер карт", "pay"),
    ("trial", r"пробн\w* (занятт|трен)|спробувати|перше заняття|записатися на трен|як записатися", "trial"),
    ("absent", r"не прийде|не буде на трен|не зможе прийти|захвор|пропуст\w* трен", "absent"),
]
FAQ_RE = [(topic, re.compile(rx, re.IGNORECASE), kind) for topic, rx, kind in FAQ]
FAQ_COOLDOWN = 600
_last: dict[tuple[int, str], float] = {}


def bot_url(context, param: str | None = None) -> str:
    u = f"https://t.me/{context.bot.username}"
    return f"{u}?start={param}" if param else u


def open_kb(context, label="🤖 Відкрити бота", param=None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, url=bot_url(context, param))]])


async def _reply_key(message, key: str, reply_markup=None):
    text, mode = await get_text(key)
    if not text:
        return
    try:
        await message.reply_text(text, parse_mode=mode, disable_web_page_preview=True, reply_markup=reply_markup)
    except Exception:
        await message.reply_text(text, disable_web_page_preview=True, reply_markup=reply_markup)


async def group_help(message, context):
    await message.reply_text(
        f"🤖 Я бот {config.BOT_NAME}. У групі можу підказати:\n\n"
        "📅 /schedule — розклад\n💳 /prices — вартість\n📍 /address — адреса залу\n"
        "📞 /contact — зв'язок з тренером\n📜 /rules — правила\n\n"
        "🔒 Оплата, абонемент, запис, «не прийде сьогодні» і дані дитини — лише в особистому чаті зі мною "
        "(кнопка нижче). Там нічого не бачать інші учасники групи.",
        reply_markup=open_kb(context))


async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Перший обробник для груп: публічні команди відповідаємо, особисті — переводимо в особистий чат."""
    msg = update.effective_message
    if not msg or not msg.text:
        return
    text = msg.text.strip()
    if text.startswith("/"):
        cmd = text.split()[0][1:].split("@")[0].lower()
        target = text.split()[0].split("@")[1].lower() if "@" in text.split()[0] else None
        if target and context.bot.username and target != context.bot.username.lower():
            return  # команда іншому боту
        if cmd in MODERATION:
            return  # /warn тощо — працюють як раніше
        if cmd in ("start", "help", "menu"):
            await group_help(msg, context)
        elif cmd in PUBLIC_COMMANDS:
            await _reply_key(msg, PUBLIC_COMMANDS[cmd], reply_markup=open_kb(context))
        elif cmd in PERSONAL:
            label, param = PERSONAL[cmd]
            await msg.reply_text(f"🔒 «{label}» — в особистому чаті з ботом, щоб ваші дані не бачила вся група.",
                                 reply_markup=open_kb(context, f"{label} — відкрити", param))
        else:
            await msg.reply_text("🔒 Ця команда працює лише в особистому чаті з ботом.",
                                 reply_markup=open_kb(context))
        raise ApplicationHandlerStop
    if text in PUBLIC_BUTTONS:
        await _reply_key(msg, PUBLIC_BUTTONS[text], reply_markup=open_kb(context))
        raise ApplicationHandlerStop
    if text in PERSONAL_BUTTONS:
        label, param = PERSONAL[PERSONAL_BUTTONS[text]]
        await msg.reply_text(f"🔒 «{label}» — в особистому чаті з ботом.",
                             reply_markup=open_kb(context, f"{label} — відкрити", param))
        raise ApplicationHandlerStop


async def faq(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Відповіді на часті питання в групі (після антиспаму)."""
    if not getattr(config, "GROUP_FAQ", True):
        return
    msg = update.effective_message
    if not msg or not msg.text or msg.text.startswith("/") or len(msg.text) > 400:
        return
    if msg.from_user and msg.from_user.is_bot:
        return
    for topic, rx, kind in FAQ_RE:
        if not rx.search(msg.text):
            continue
        key = (msg.chat_id, topic)
        if time.monotonic() - _last.get(key, -1e9) < FAQ_COOLDOWN:
            return
        _last[key] = time.monotonic()
        try:
            if kind == "text":
                await _reply_key(msg, topic, reply_markup=open_kb(context))
            elif kind == "pay":
                await msg.reply_text("🧾 Реквізити й підтвердження оплати — в особистому чаті з ботом:",
                                     reply_markup=open_kb(context, "🧾 Реквізити та оплата", "pay"))
            elif kind == "trial":
                await msg.reply_text("🆓 Записатися на пробне заняття можна в боті — це хвилина:",
                                     reply_markup=open_kb(context, "🆓 Записатися на пробне", "trial"))
            elif kind == "absent":
                await msg.reply_text("🙅 Попередити тренера, що дитина не прийде, можна в боті одним дотиком:",
                                     reply_markup=open_kb(context, "🙅 Попередити тренера", "absent"))
        except Exception as e:  # повідомлення могли вже видалити (антиспам)
            logger.debug("FAQ у групі: %s", e)
        return


def register(app):
    app.add_handler(MessageHandler(GROUPS & filters.TEXT, gate), group=-2)
    app.add_handler(MessageHandler(GROUPS & filters.TEXT & ~filters.COMMAND, faq), group=30)
