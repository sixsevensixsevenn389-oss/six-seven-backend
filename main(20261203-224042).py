"""
SIX SEVEN VPN backend + Telegram Stars bot.
Keeps the existing Android API routes: /health, /request-access, /start-trial,
 /start_trial, /activate, /validate.
Python 3.12; python-telegram-bot 21.10.
"""
from __future__ import annotations

import hashlib
import base64
import urllib.request
import urllib.error
import json
import logging
import math
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from telegram import (
    InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, ReplyKeyboardMarkup, KeyboardButton, Update
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes,
    MessageHandler, PreCheckoutQueryHandler, filters
)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("sixseven")

# On Render, mount a persistent disk at /var/data and set DB_PATH=/var/data/sixseven.sqlite3.
# Outside Render, keep the local-file default for easy development.
_DEFAULT_DB_PATH = "/var/data/sixseven.sqlite3" if os.path.isdir("/var/data") else "sixseven.sqlite3"
DB_PATH = os.getenv("DB_PATH", _DEFAULT_DB_PATH).strip() or _DEFAULT_DB_PATH
_db_parent = os.path.dirname(os.path.abspath(DB_PATH))
os.makedirs(_db_parent, exist_ok=True)
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_BOT_TOKEN = os.getenv("ADMIN_BOT_TOKEN", "").strip()
try:
    OWNER_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "0").strip() or "0")
except ValueError:
    OWNER_ID = 0
CHANNEL_ID_RAW = os.getenv("CHANNEL_ID", "-1004252690797").strip()
if CHANNEL_ID_RAW:
    try:
        # Telegram channel/supergroup IDs are numeric (usually -100...).
        CHANNEL_ID = int(CHANNEL_ID_RAW)
    except ValueError:
        # Keep @publicchannel usernames supported as well.
        CHANNEL_ID = CHANNEL_ID_RAW
else:
    CHANNEL_ID = None
CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/+2zXvPBJZYr0wOTYy").strip()
OWNER_DEVICE_IDS = {
    item.strip()
    for item in os.getenv("OWNER_DEVICE_IDS", "").split(",")
    if item.strip() and not item.strip().startswith("REPLACE_")
}
STAR_RUBLES = 1.5
DEFAULT_DEVICES = 3
# Configure the complete production list in Render as VPN_SERVERS, comma-separated.
# The three previously defined gaming locations are included as safe defaults.
SERVER_OPTIONS = [
    item.strip() for item in os.getenv(
        "VPN_SERVERS",
        "Германия — Франкфурт (Gaming),Нидерланды — Амстердам (Gaming),Польша — Варшава (Gaming)"
    ).split(",") if item.strip()
]
# YooKassa SBP checkout. Configure these three variables in Render.
YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "").strip()
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "").strip()
YOOKASSA_RETURN_URL = os.getenv("YOOKASSA_RETURN_URL", "https://t.me/").strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
HAPP_CONNECT_URL = os.getenv("HAPP_CONNECT_URL", "").strip()
HAPP_RESERVE_URL = os.getenv("HAPP_RESERVE_URL", "").strip()
SUPPORT_URL = os.getenv("SUPPORT_URL", "").strip()
GIFTS_URL = os.getenv("GIFTS_URL", "").strip()
PERSONAL_CABINET_URL = os.getenv("PERSONAL_CABINET_URL", "").strip()
BANNER_PATH = os.getenv("BANNER_PATH", "banner.png").strip()

# HAPP-compatible subscription feed. Values are VLESS/VMess/Trojan/SS share URIs
# from a separately deployed VPN node, keyed by the exact SERVER_OPTIONS label.
# Example: {"Germany — Frankfurt (Gaming)": "vless://uuid@host:443?...", ...}
try:
    HAPP_SERVER_LINKS = json.loads(os.getenv("HAPP_SERVER_LINKS_JSON", "{}"))
    if not isinstance(HAPP_SERVER_LINKS, dict):
        HAPP_SERVER_LINKS = {}
except json.JSONDecodeError:
    log.warning("HAPP_SERVER_LINKS_JSON is invalid JSON; HAPP feed disabled")
    HAPP_SERVER_LINKS = {}
app = FastAPI(title="SIX SEVEN VPN API", version="3.4.0")
bot_app: Application | None = None  # customer bot
admin_bot_app: Application | None = None  # separate admin bot

@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        yield conn
    finally:
        conn.close()

def utcnow() -> datetime:
    return datetime.now(timezone.utc)

def iso_now() -> str:
    return utcnow().isoformat()

def hash_value(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()

def make_key() -> str:
    return "S7-" + "-".join(secrets.token_hex(3).upper() for _ in range(4))

def parse_expiry(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None

def is_owner_device(device_id: str) -> bool:
    return device_id in OWNER_DEVICE_IDS

def init_db():
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript("""
        CREATE TABLE IF NOT EXISTS requests(
          id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT NOT NULL,
          note TEXT, status TEXT NOT NULL DEFAULT 'pending', created TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS licenses(
          id INTEGER PRIMARY KEY AUTOINCREMENT, key_hash TEXT UNIQUE NOT NULL,
          expires TEXT, max_devices INTEGER NOT NULL DEFAULT 3,
          revoked INTEGER NOT NULL DEFAULT 0, created TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS activations(
          key_hash TEXT NOT NULL, device_id TEXT NOT NULL, created TEXT NOT NULL,
          UNIQUE(key_hash,device_id)
        );
        CREATE TABLE IF NOT EXISTS trial_claims(
          device_id TEXT PRIMARY KEY, started TEXT NOT NULL, expires TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS orders(
          id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER NOT NULL,
          username TEXT, gb INTEGER NOT NULL, days INTEGER NOT NULL,
          servers INTEGER NOT NULL, devices INTEGER NOT NULL,
          price_rub INTEGER NOT NULL, price_stars INTEGER NOT NULL,
          status TEXT NOT NULL DEFAULT 'awaiting_payment',
          telegram_charge_id TEXT, license_id INTEGER, created TEXT NOT NULL,
          payment_provider TEXT, external_payment_id TEXT, external_payment_url TEXT,
          delivery_key TEXT
        );
        CREATE TABLE IF NOT EXISTS roles(
          tg_id INTEGER PRIMARY KEY, role TEXT NOT NULL, added_by INTEGER NOT NULL,
          created TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tariffs(
          id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
          gb INTEGER NOT NULL, days INTEGER NOT NULL, servers INTEGER NOT NULL,
          devices INTEGER NOT NULL DEFAULT 3, price_rub INTEGER NOT NULL,
          active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS owner_keys(
          id INTEGER PRIMARY KEY AUTOINCREMENT, key_hash TEXT UNIQUE NOT NULL,
          label TEXT, created TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS telegram_trial_claims(
          tg_id INTEGER PRIMARY KEY, license_id INTEGER, started TEXT NOT NULL, expires TEXT NOT NULL,
          delivery_key TEXT
        );
        CREATE TABLE IF NOT EXISTS support_tickets(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id INTEGER NOT NULL, full_name TEXT, username TEXT,
          message TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
          created TEXT NOT NULL, answered TEXT
        );
        """)
        # Seed the four agreed customer plans only when no active tariff exists.
        active_tariffs = c.execute("SELECT COUNT(*) n FROM tariffs WHERE active=1").fetchone()["n"]
        if active_tariffs == 0:
            c.executemany(
                """INSERT INTO tariffs(title,gb,days,servers,devices,price_rub,active)
                   VALUES(?,?,?,?,?,?,1)""",
                [
                    ("1 месяц", 50, 30, 1, 3, 150),
                    ("3 месяца", 50, 90, 3, 3, 350),
                    ("6 месяцев", 100, 180, 5, 3, 600),
                    ("12 месяцев", 100, 365, 5, 3, 1000),
                ],
            )
        # Safe migrations for databases created by earlier versions.
        cols = {r["name"] for r in c.execute("PRAGMA table_info(licenses)")}
        if "source_order" not in cols:
            c.execute("ALTER TABLE licenses ADD COLUMN source_order INTEGER")
        # Extend license metadata without breaking old Android clients.
        license_cols = {r["name"] for r in c.execute("PRAGMA table_info(licenses)")}
        for col, definition in (
            ("traffic_gb", "INTEGER"),
            ("server_ids", "TEXT"),
            ("unlimited_traffic", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in license_cols:
                c.execute(f"ALTER TABLE licenses ADD COLUMN {col} {definition}")
        order_cols = {r["name"] for r in c.execute("PRAGMA table_info(orders)")}
        if "server_ids" not in order_cols:
            c.execute("ALTER TABLE orders ADD COLUMN server_ids TEXT NOT NULL DEFAULT ''")
        order_cols = {r["name"] for r in c.execute("PRAGMA table_info(orders)")}
        for col, definition in (
            ("payment_provider", "TEXT"),
            ("external_payment_id", "TEXT"),
            ("external_payment_url", "TEXT"),
            ("delivery_key", "TEXT"),
        ):
            if col not in order_cols:
                c.execute(f"ALTER TABLE orders ADD COLUMN {col} {definition}")
        trial_cols = {r["name"] for r in c.execute("PRAGMA table_info(telegram_trial_claims)")}
        if "delivery_key" not in trial_cols:
            c.execute("ALTER TABLE telegram_trial_claims ADD COLUMN delivery_key TEXT")
    log.info("Database ready: %s", DB_PATH)

def round_price(raw: float) -> int:
    return max(50, int(math.ceil(raw / 50.0) * 50))

def calc_price(gb: int, days: int, servers: int, devices: int = DEFAULT_DEVICES) -> int:
    periods = max(1, math.ceil(days / 30))
    return round_price(gb + 15 * servers * periods + 20 * devices * periods + 60 * periods)

def stars_for_rubles(rub: int) -> int:
    return max(1, math.ceil(rub / STAR_RUBLES))

class DeviceIn(BaseModel):
    # Keep the same validation limits as the existing Android backend.
    device_id: str = Field(min_length=2, max_length=128)
class TrialIn(DeviceIn):
    pass
class ActivateIn(BaseModel):
    key: str = Field(min_length=4, max_length=100)
    device_id: str = Field(min_length=2, max_length=128)
class RequestIn(BaseModel):
    device_id: str = Field(min_length=2, max_length=128)
    note: str = Field(default="Запрос доступа из приложения", max_length=300)
    # New clients may send the key here; old clients remain compatible.
    key: Optional[str] = Field(default=None, min_length=4, max_length=100)

def is_owner(user_id: int) -> bool:
    return bool(OWNER_ID and user_id == OWNER_ID)

def get_role(user_id: int) -> str | None:
    if is_owner(user_id):
        return "owner"
    with db() as c:
        row = c.execute("SELECT role FROM roles WHERE tg_id=?", (user_id,)).fetchone()
    return row["role"] if row else None

def can_manage_keys(user_id: int) -> bool:
    return get_role(user_id) in ("owner", "tech")

def customer_home_keyboard():
    return ReplyKeyboardMarkup([
        [KeyboardButton("🔥 Подключиться")],
        [KeyboardButton("🛒 Создать тариф"), KeyboardButton("📦 Мои заказы")],
        [KeyboardButton("🎈 Рефералка"), KeyboardButton("💬 Поддержка")],
        [KeyboardButton("✈️ Личный кабинет"), KeyboardButton("📡 Статус серверов")],
        [KeyboardButton("🎟 Пробная неделя")],
    ], resize_keyboard=True, is_persistent=True, input_field_placeholder="Выбери действие")


def admin_home(user_id: int):
    role = get_role(user_id)
    if role == "junior":
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🆘 Отдел поддержки", callback_data="support:section")],
            [InlineKeyboardButton("🧾 Заказы", callback_data="adm:orders")],
            [InlineKeyboardButton("❔ Помощь", callback_data="adm:help")],
        ])
    rows = [
        [InlineKeyboardButton("🆘 Отдел поддержки", callback_data="support:section")],
        [InlineKeyboardButton("📊 Статистика", callback_data="adm:stats"),
         InlineKeyboardButton("🧾 Заказы", callback_data="adm:orders")],
        [InlineKeyboardButton("🔑 Ключи", callback_data="adm:keys")],
    ]
    if role == "owner":
        rows.extend([
            [InlineKeyboardButton("🎟 Тарифы", callback_data="adm:tariffs")],
            [InlineKeyboardButton("👥 Роли", callback_data="adm:roles")],
        ])
    rows.append([InlineKeyboardButton("❔ Помощь", callback_data="adm:help")])
    return InlineKeyboardMarkup(rows)

async def member_ok(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    if not user:
        return False
    if CHANNEL_ID is None:
        return False
    try:
        member = await context.bot.get_chat_member(chat_id=CHANNEL_ID, user_id=user.id)
        return member.status in ("member", "administrator", "creator")
    except Exception:
        log.exception("Channel membership check failed; CHANNEL_ID may be wrong")
        return False

async def require_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if await member_ok(update, context):
        return True
    msg = update.effective_message
    if CHANNEL_ID is None:
        await msg.reply_text(
            "⚙️ Бот ещё не настроен: владелец должен добавить числовой CHANNEL_ID в Render. "
            "После этого проверка подписки заработает."
        )
    else:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📢 Подписаться на канал", url=CHANNEL_URL)],
            [InlineKeyboardButton("✅ Я подписался — проверить", callback_data="checksub")],
        ])
        await msg.reply_text(
            "Чтобы пользоваться SIX SEVEN, подпишись на наш Telegram-канал, "
            "затем нажми «Проверить подписку».", reply_markup=kb
        )
    return False

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    if not await require_member(update, context):
        return
    greeting = (
        f"🔐 Привет, {user.first_name}!\n"
        "Сделали как для себя. По-доброму, быстро, недорого.\n"
        "⭐ Наши преимущества\n"
        "📍 Большое количество локаций\n"
        "🌐 Стабильное подключение без обрывов\n"
        "▶️ YouTube без рекламы\n"
        "🌟 Ваша подписка\n"
        "☁️ Лимит трафика: ∞\n"
        f"🔒 Лимит устройств: {DEFAULT_DEVICES}\n"
        "⚡ Срок и состояние: открой «Моя подписка»"
    )
    if os.path.isfile(BANNER_PATH):
        with open(BANNER_PATH, "rb") as banner:
            await update.effective_message.reply_photo(banner, caption=greeting, reply_markup=customer_home_keyboard())
    else:
        await update.effective_message.reply_text(greeting, reply_markup=customer_home_keyboard())


async def rules_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "📄 Правила и соглашение SIX SEVEN VPN\n"
        "Не используйте сервис для незаконной деятельности. Подписка персональная; "
        "не передавайте ключ третьим лицам и соблюдайте законодательство вашей страны."
    )


async def paysupport_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "💳 Вопросы по оплате и возвратам — напишите в поддержку бота. "
        "Укажите номер заказа и приложите подтверждение платежа."
    )


async def admin_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or update.effective_chat.type != "private" or not get_role(user.id):
        await update.effective_message.reply_text("⛔ Нет доступа к админ-панели.")
        return
    await update.effective_message.reply_text(
        "🛠 SIX SEVEN VPN — админ-панель",
        reply_markup=admin_home(user.id)
    )

async def whoami(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(f"Ваш Telegram ID: {update.effective_user.id}")

async def stats_text():
    with db() as c:
        requests_total = c.execute("SELECT COUNT(*) n FROM requests").fetchone()["n"]
        pending = c.execute("SELECT COUNT(*) n FROM requests WHERE status='pending'").fetchone()["n"]
        licenses_total = c.execute("SELECT COUNT(*) n FROM licenses").fetchone()["n"]
        active = c.execute("SELECT COUNT(*) n FROM licenses WHERE revoked=0").fetchone()["n"]
        activations = c.execute("SELECT COUNT(*) n FROM activations").fetchone()["n"]
        orders_total = c.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"]
    return ("📊 Статистика SIX SEVEN\n"
            f"Заявок приложения: {requests_total} (ожидают: {pending})\n"
            f"Заказов бота: {orders_total}\n"
            f"Лицензий: {licenses_total} (не отозвано: {active})\n"
            f"Активаций устройств: {activations}")

async def requests_text():
    with db() as c:
        rows = c.execute("SELECT id,device_id,note,status,created FROM requests ORDER BY id DESC LIMIT 10").fetchall()
    if not rows:
        return "📨 Заявок из приложения пока нет."
    lines = ["📨 Последние заявки из приложения:"]
    for r in rows:
        lines.append(f"\n#{r['id']} — {r['status']}\nУстройство: {r['device_id']}\nКомментарий: {r['note'] or '—'}\nДата: {r['created']}")
    return "\n".join(lines)

async def users_text():
    with db() as c:
        rows = c.execute("SELECT l.id,l.expires,l.max_devices,l.revoked,l.created,COUNT(a.device_id) devices FROM licenses l LEFT JOIN activations a ON a.key_hash=l.key_hash GROUP BY l.id ORDER BY l.id DESC LIMIT 10").fetchall()
    if not rows:
        return "🔑 Выданных лицензий пока нет."
    lines = ["🔑 Последние лицензии:"]
    for r in rows:
        status = "отозвана" if r["revoked"] else "активна"
        lines.append(f"\n#{r['id']} — {status}\nУстройств: {r['devices']}/{r['max_devices']}\nИстекает: {r['expires'] or 'бессрочно'}")
    return "\n".join(lines)

async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if get_role(update.effective_user.id) not in ("owner", "tech"):
        await update.effective_message.reply_text("⛔ Нет доступа."); return
    await update.effective_message.reply_text(await stats_text())

async def requests_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if get_role(update.effective_user.id) not in ("owner", "tech"):
        await update.effective_message.reply_text("⛔ Нет доступа."); return
    await update.effective_message.reply_text(await requests_text())

async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not can_manage_keys(update.effective_user.id):
        await update.effective_message.reply_text("⛔ Нет доступа."); return
    await update.effective_message.reply_text(await users_text())

async def approve_access_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.data:
        return
    if not is_owner(q.from_user.id):
        await q.answer("Только владелец может одобрять заявки.", show_alert=True)
        return
    try:
        _, request_id_s, days_s = q.data.split(":")
        request_id, days = int(request_id_s), int(days_s)
        if days not in (30, 90, 180, 365):
            raise ValueError
    except ValueError:
        await q.answer("Некорректная заявка.", show_alert=True)
        return
    key = make_key()
    expires = (utcnow() + timedelta(days=days)).isoformat()
    try:
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            req = c.execute("SELECT * FROM requests WHERE id=? AND status='pending'", (request_id,)).fetchone()
            if not req:
                c.rollback()
                await q.answer("Заявка уже обработана.", show_alert=True)
                return
            c.execute("INSERT INTO licenses(key_hash,expires,max_devices,revoked,created) VALUES(?,?,3,0,?)",
                      (hash_value(key), expires, iso_now()))
            c.execute("UPDATE requests SET status='approved' WHERE id=?", (request_id,))
            c.commit()
    except sqlite3.Error:
        log.exception("Failed to approve app access request %s", request_id)
        await q.answer("Ошибка базы данных.", show_alert=True)
        return
    await q.edit_message_text(f"✅ Заявка #{request_id} одобрена.\nКлюч на {days} дней:\n`{key}`\nУстройств: 3", parse_mode=ParseMode.MARKDOWN)
    await q.answer("Ключ создан")

async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private" or not get_role(update.effective_user.id):
        await update.effective_message.reply_text("⛔ Нет доступа.")
        return
    await update.effective_message.reply_text("🛠 SIX SEVEN — управление", reply_markup=admin_home(update.effective_user.id))

def _yookassa_request(payload: dict | None, path: str, idempotence_key: str | None = None):
    """Small stdlib-only YooKassa API client; called in a worker thread."""
    if not (YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY):
        raise RuntimeError("YooKassa is not configured: set YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY")
    url = "https://api.yookassa.ru/v3" + path
    auth = base64.b64encode(f"{YOOKASSA_SHOP_ID}:{YOOKASSA_SECRET_KEY}".encode()).decode()
    headers = {"Authorization": f"Basic {auth}", "Accept": "application/json"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if idempotence_key:
        headers["Idempotence-Key"] = idempotence_key
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=body, headers=headers, method="POST" if payload is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:1200]
        raise RuntimeError(f"YooKassa HTTP {exc.code}: {detail}") from exc


async def create_sbp_payment_for_order(query, context, data):
    """Create a RUB SBP redirect checkout and persist the external payment ID."""
    if not (YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY):
        await query.message.reply_text(
            "Оплата СБП ещё не подключена: владелец должен добавить YOOKASSA_SHOP_ID "
            "и YOOKASSA_SECRET_KEY в переменные окружения Render."
        )
        return
    gb, days, servers = int(data["gb"]), int(data["days"]), int(data["servers"])
    devices = int(data.get("devices", DEFAULT_DEVICES))
    rub = int(data.get("price_rub") or calc_price(gb, days, servers, devices))
    selected_names = [SERVER_OPTIONS[i] for i in data.get("server_ids", [])
                      if isinstance(i, int) and 0 <= i < len(SERVER_OPTIONS)]
    with db() as c:
        cur = c.execute(
            """INSERT INTO orders(tg_id,username,gb,days,servers,devices,price_rub,price_stars,
               status,created,server_ids,payment_provider)
               VALUES(?,?,?,?,?,?,?,?,'sbp_creating',?,?, 'yookassa')""",
            (query.from_user.id, query.from_user.username or "", gb, days, servers,
             devices, rub, stars_for_rubles(rub), iso_now(), json.dumps(selected_names, ensure_ascii=False))
        )
        oid = cur.lastrowid
    payload = {
        "amount": {"value": f"{rub:.2f}", "currency": "RUB"},
        "capture": True,
        "description": f"SIX SEVEN VPN order #{oid}",
        "payment_method_data": {"type": "sbp"},
        "confirmation": {"type": "redirect", "return_url": YOOKASSA_RETURN_URL},
        "metadata": {"sixseven_order_id": str(oid), "telegram_user_id": str(query.from_user.id)},
    }
    try:
        payment = await __import__("asyncio").to_thread(
            _yookassa_request, payload, "/payments", secrets.token_hex(16)
        )
        payment_id = payment.get("id")
        confirmation_url = (payment.get("confirmation") or {}).get("confirmation_url")
        if not payment_id or not confirmation_url:
            raise RuntimeError("YooKassa response lacks payment id or confirmation URL")
        with db() as c:
            c.execute("UPDATE orders SET status='sbp_pending',external_payment_id=?,external_payment_url=? WHERE id=?",
                      (payment_id, confirmation_url, oid))
        await query.message.reply_text(
            f"🧾 Заказ #{oid}: {rub} ₽\nОплати через СБП по кнопке ниже. "
            "Ключ будет выдан автоматически после подтверждения платежа.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🏦 Оплатить через СБП", url=confirmation_url)],
                [InlineKeyboardButton("🏠 Главное меню", callback_data="home")],
            ])
        )
    except Exception:
        log.exception("Could not create YooKassa SBP payment for order %s", oid)
        with db() as c:
            c.execute("UPDATE orders SET status='sbp_create_failed' WHERE id=?", (oid,))
        await query.message.reply_text("Не удалось создать СБП-счёт. Попробуй позже или напиши в поддержку.")


async def fulfill_yookassa_payment(payment_id: str):
    """Verify payment with YooKassa itself, then issue one license idempotently."""
    payment = await __import__("asyncio").to_thread(_yookassa_request, None, f"/payments/{payment_id}")
    if payment.get("status") != "succeeded":
        return {"accepted": True, "status": payment.get("status", "pending")}
    metadata = payment.get("metadata") or {}
    try:
        oid = int(metadata.get("sixseven_order_id", ""))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Payment metadata has no valid order ID")
    key = None
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if not row:
            c.rollback()
            raise HTTPException(status_code=404, detail="Order not found")
        if row["status"] == "issued":
            pending_key = row["delivery_key"] if "delivery_key" in row.keys() else None
            c.rollback()
            if pending_key:
                return {"accepted": True, "status": "issued", "order_id": oid,
                        "telegram_user_id": row["tg_id"], "key": pending_key,
                        "days": row["days"], "devices": row["devices"], "rubles": row["price_rub"]}
            return {"accepted": True, "status": "already_fulfilled", "order_id": oid}
        if row["external_payment_id"] != payment_id or row["status"] not in ("sbp_pending", "sbp_creating"):
            c.rollback()
            raise HTTPException(status_code=409, detail="Payment/order state mismatch")
        amount = (payment.get("amount") or {}).get("value")
        try:
            paid_rub = round(float(amount))
        except (TypeError, ValueError):
            c.rollback()
            raise HTTPException(status_code=400, detail="Payment amount missing")
        if paid_rub != int(row["price_rub"]) or (payment.get("currency") != "RUB"):
            c.rollback()
            raise HTTPException(status_code=400, detail="Payment amount/currency mismatch")
        key = make_key()
        expires = (utcnow() + timedelta(days=row["days"])).isoformat()
        c.execute(
            """INSERT INTO licenses(key_hash,expires,max_devices,revoked,created,source_order,
               traffic_gb,server_ids,unlimited_traffic) VALUES(?,?,?,0,?,?,?,?,0)""",
            (hash_value(key), expires, row["devices"], iso_now(), oid,
             row["gb"], row["server_ids"] or "[]")
        )
        license_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("UPDATE orders SET status='issued',license_id=?,external_payment_id=?,delivery_key=? WHERE id=?",
                  (license_id, payment_id, key, oid))
        c.commit()
    return {"accepted": True, "status": "issued", "order_id": oid,
            "telegram_user_id": row["tg_id"], "key": key, "days": row["days"],
            "devices": row["devices"], "rubles": row["price_rub"]}


async def send_invoice_for_order(query, context, data):
    gb, days, servers = data["gb"], data["days"], data["servers"]
    devices = int(data.get("devices", DEFAULT_DEVICES))
    rub = int(data.get("price_rub") or calc_price(gb, days, servers, devices))
    stars = stars_for_rubles(rub)
    with db() as c:
        cur = c.execute(
            """INSERT INTO orders(tg_id,username,gb,days,servers,devices,price_rub,
               price_stars,status,created,server_ids)
               VALUES(?,?,?,?,?,?,?,?,'awaiting_payment',?,?)""",
            (query.from_user.id, query.from_user.username or "", gb, days, servers,
             devices, rub, stars, iso_now(), json.dumps([SERVER_OPTIONS[i] for i in data.get("server_ids", []) if isinstance(i, int) and 0 <= i < len(SERVER_OPTIONS)]))
        )
        oid = cur.lastrowid
    payload = f"sixseven_order_{oid}"
    try:
        # Telegram Stars invoices must use XTR and an empty provider token.
        await context.bot.send_invoice(
            chat_id=query.from_user.id,
            title=f"SIX SEVEN VPN — заказ #{oid}",
            description=f"{gb} ГБ • {days} дней • {servers} сервер(ов) • {devices} устройства. "
                        f"Расчётная цена {rub} ₽.",
            payload=payload,
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(f"Тариф SIX SEVEN #{oid}", stars)],
        )
    except Exception:
        with db() as c:
            c.execute(
                "UPDATE orders SET status='invoice_failed' WHERE id=? AND status='awaiting_payment'",
                (oid,),
            )
        log.exception("Telegram Stars invoice creation failed for order %s (amount=%s XTR)", oid, stars)
        raise
    invoice_note = "\n".join([
        f"🧾 Заказ #{oid} создан: {rub} ₽ = {stars} ⭐.",
        "Нажми кнопку оплаты в счёте Telegram. После оплаты заказ появится у владельца.",
    ])
    await query.message.reply_text(invoice_note)

async def precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.pre_checkout_query
    try:
        oid = int(q.invoice_payload.replace("sixseven_order_", ""))
        with db() as c:
            row = c.execute("SELECT * FROM orders WHERE id=? AND tg_id=?",
                            (oid, q.from_user.id)).fetchone()
        if not row or row["status"] != "awaiting_payment":
            await q.answer(ok=False, error_message="Заказ не найден или уже обработан.")
            return
        if q.currency != "XTR" or q.total_amount != row["price_stars"]:
            await q.answer(ok=False, error_message="Сумма счёта не совпадает с заказом.")
            return
        await q.answer(ok=True)
    except Exception:
        log.exception("Pre-checkout validation failed")
        await q.answer(ok=False, error_message="Не удалось проверить заказ.")

async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    payment = update.effective_message.successful_payment
    try:
        oid = int(payment.invoice_payload.replace("sixseven_order_", ""))
    except Exception:
        await update.effective_message.reply_text(
            "Платёж получен, но номер заказа не распознан. Напиши в поддержку."
        )
        return

    key = None
    row = None
    try:
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                "SELECT * FROM orders WHERE id=? AND tg_id=?",
                (oid, update.effective_user.id)
            ).fetchone()
            if not row:
                c.rollback()
                await update.effective_message.reply_text(
                    "Платёж получен, но заказ не найден. Напиши в поддержку."
                )
                return
            if row["status"] != "awaiting_payment":
                c.rollback()
                await update.effective_message.reply_text(
                    f"Оплата заказа #{oid} уже зарегистрирована."
                )
                return
            if payment.currency != "XTR" or payment.total_amount != row["price_stars"]:
                c.rollback()
                log.error("Payment amount mismatch for order %s", oid)
                await update.effective_message.reply_text(
                    "Сумма платежа не совпала с заказом. Обратись в поддержку."
                )
                return

            key = make_key()
            expires = (utcnow() + timedelta(days=row["days"])).isoformat()
            c.execute(
                """INSERT INTO licenses(key_hash,expires,max_devices,revoked,created,source_order,
                   traffic_gb,server_ids,unlimited_traffic)
                   VALUES(?,?,?,0,?,?,?,?,0)""",
                (hash_value(key), expires, row["devices"], iso_now(), oid,
                 row["gb"], row["server_ids"] or "[]")
            )
            license_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
            c.execute(
                """UPDATE orders SET status='issued',telegram_charge_id=?,license_id=?,delivery_key=?
                   WHERE id=? AND status='awaiting_payment'""",
                (payment.telegram_payment_charge_id, license_id, key, oid)
            )
            c.commit()
    except Exception:
        log.exception("Could not fulfill paid order %s", oid)
        await update.effective_message.reply_text(
            "Платёж получен, но не удалось автоматически выдать ключ. Поддержка уже уведомлена."
        )
        if OWNER_ID:
            try:
                await context.bot.send_message(
                    OWNER_ID, f"⚠️ Ошибка автоматической выдачи ключа по оплаченному заказу #{oid}."
                )
            except Exception:
                log.exception("Could not notify owner about fulfillment error")
        return

    await update.effective_message.reply_text(
        f"🎉 Оплата прошла успешно! Заказ #{oid} активирован.\n"
        f"🔑 Твой ключ SIX SEVEN VPN:\n`{key}`\n"
        f"📅 Срок: {row['days']} дней\n"
        f"📱 Устройств: {row['devices']}\n"
        "Сохрани ключ и активируй его в приложении SIX SEVEN VPN.",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📦 Мои заказы", callback_data="myorders")],
            [InlineKeyboardButton("🏠 Главное меню", callback_data="home")]
        ])
    )
    if OWNER_ID:
        try:
            await context.bot.send_message(
                OWNER_ID,
                f"💰 Новая оплата SIX SEVEN: заказ #{oid} автоматически исполнен.\n"
                f"Пользователь: {update.effective_user.id}\n"
                f"Тариф: {row['title'] if 'title' in row.keys() else str(row['days']) + ' дней'}\n"
                f"Получено: {payment.total_amount} ⭐"
            )
        except Exception:
            log.exception("Failed to notify owner about paid order")

async def myorders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with db() as c:
        rows = c.execute(
            "SELECT id,price_rub,price_stars,status,created FROM orders WHERE tg_id=? ORDER BY id DESC LIMIT 10",
            (update.effective_user.id,)
        ).fetchall()
    if not rows:
        await update.effective_message.reply_text("У тебя пока нет заказов.")
        return
    lines = ["📦 Твои заказы:"]
    for r in rows:
        lines.append(f"#{r['id']} — {r['status']} — {r['price_rub']} ₽ ({r['price_stars']} ⭐)")
    await update.effective_message.reply_text("\n".join(lines))

async def create_trial_for_telegram(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q:
        return
    await q.answer()
    if not await member_ok(update, context):
        await q.message.reply_text(
            "Чтобы получить пробную неделю, сначала подпишись на канал:",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📢 Подписаться на канал", url=CHANNEL_URL)],
                [InlineKeyboardButton("✅ Проверить подписку", callback_data="checksub")],
            ])
        )
        return
    user_id = q.from_user.id
    now = utcnow()
    expires = now + timedelta(days=7)
    key = make_key()
    try:
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            claimed = c.execute("SELECT 1 FROM telegram_trial_claims WHERE tg_id=?", (user_id,)).fetchone()
            if claimed:
                c.rollback()
                await q.message.reply_text("Пробная неделя уже использована на этом Telegram-аккаунте.")
                return
            c.execute(
                """INSERT INTO licenses(key_hash,expires,max_devices,revoked,created,
                   traffic_gb,server_ids,unlimited_traffic)
                   VALUES(?,?,3,0,?,NULL,?,1)""",
                (hash_value(key), expires.isoformat(), iso_now(), json.dumps(["*"]))
            )
            license_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
            c.execute(
                "INSERT INTO telegram_trial_claims(tg_id,license_id,started,expires,delivery_key) VALUES(?,?,?,?,?)",
                (user_id, license_id, now.isoformat(), expires.isoformat(), key)
            )
            c.commit()
    except sqlite3.IntegrityError:
        await q.message.reply_text("Пробная неделя уже использована.")
        return
    except Exception:
        log.exception("Could not issue Telegram trial for %s", user_id)
        await q.message.reply_text("Не удалось выдать пробный ключ. Попробуй позже или напиши в поддержку.")
        return
    trial_text = "\n".join([
        "🎉 Пробная неделя активирована!",
        "",
        f"🔑 Ключ: `{key}`",
        "📅 Срок: 7 дней",
        "📊 Трафик: безлимитный",
        "🌍 Серверы: все доступные",
        "📱 Устройств: 3",
    ])
    await q.message.reply_text(trial_text, parse_mode=ParseMode.MARKDOWN)


def builder_keyboard():
    rows = []
    for i in range(0, len(SERVER_OPTIONS), 2):
        row = []
        for j in range(i, min(i + 2, len(SERVER_OPTIONS))):
            row.append(InlineKeyboardButton(SERVER_OPTIONS[j][:60], callback_data=f"builder:server:{j}"))
        rows.append(row)
    rows.append([InlineKeyboardButton("➡️ Далее", callback_data="builder:servers_done")])
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data="builder:cancel")])
    return InlineKeyboardMarkup(rows)


async def begin_builder(message, context):
    context.user_data["customer_builder"] = {"stage": "gb", "servers": []}
    await message.reply_text("🧩 Создание тарифа\nСколько ГБ трафика тебе нужно? Отправь число.")


async def customer_builder_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user=update.effective_user
    text_in=(update.effective_message.text or "").strip() if update.effective_message else ""
    menu={"🔥 Подключиться":"connect","🛒 Создать тариф":"builder","📦 Мои заказы":"orders","🎈 Рефералка":"referral","💬 Поддержка":"support","✈️ Личный кабинет":"cabinet","📡 Статус серверов":"status","🎟 Пробная неделя":"trial"}
    if text_in in menu:
        action=menu[text_in]
        if action=="orders": await myorders(update,context); return
        if action=="builder": await begin_builder(update.effective_message,context); return
        if action=="connect":
            if HAPP_CONNECT_URL: await update.effective_message.reply_text("Подключение HAPP:",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔥 Подключить",url=HAPP_CONNECT_URL)]]))
            else: await update.effective_message.reply_text("Ссылка подключения HAPP пока не настроена.")
            return
        if action=="support":
            with db() as c:
                row=c.execute("SELECT id FROM support_tickets WHERE user_id=? AND status='open' ORDER BY id DESC LIMIT 1",(user.id,)).fetchone()
                if row: tid=row["id"]
                else:
                    cur=c.execute("INSERT INTO support_tickets(user_id,full_name,username,message,status,created) VALUES(?,?,?,'Чат открыт','open',?)",(user.id,user.full_name,user.username or '',iso_now())); tid=cur.lastrowid
            context.user_data.update(support_chat_active=True,support_ticket_id=tid)
            await update.effective_message.reply_text("💬 Чат поддержки открыт. Пиши сюда. Он завершится только когда оператор закроет его."); return
        if action=="referral": await update.effective_message.reply_text("🎈 Реферальная программа скоро будет доступна."); return
        if action=="cabinet": await myorders(update,context); return
        if action=="status": await update.effective_message.reply_text("📡 Статус серверов оставлен без изменений."); return
        if action=="trial": await update.effective_message.reply_text("Пробный доступ запускается кнопкой в стартовом сообщении /start."); return
    if not context.user_data.get("support_chat_active"):
        with db() as c:
            open_row=c.execute("SELECT id FROM support_tickets WHERE user_id=? AND status='open' ORDER BY id DESC LIMIT 1",(user.id,)).fetchone()
        if open_row:
            context.user_data.update(support_chat_active=True,support_ticket_id=open_row["id"])
    if context.user_data.get("support_chat_active"):
        tid=context.user_data.get("support_ticket_id")
        with db() as c: ticket=c.execute("SELECT status FROM support_tickets WHERE id=? AND user_id=?",(tid,user.id)).fetchone() if tid else None
        if ticket and ticket["status"]=="open" and admin_bot_app and admin_bot_app.running and OWNER_ID:
            await admin_bot_app.bot.send_message(OWNER_ID,f"💬 Поддержка #{tid} | клиент {user.id}:\n{text_in}")
            with db() as c: c.execute("UPDATE support_tickets SET message=message||? WHERE id=?",("\nКлиент: "+text_in,tid))
            await update.effective_message.reply_text("Передано оператору."); return
        context.user_data["support_chat_active"]=False
        await update.effective_message.reply_text("Чат закрыт оператором. Нажми «Поддержка», чтобы открыть новый."); return
    state = context.user_data.get("customer_builder")
    if not state:
        return
    raw = (update.effective_message.text or "").strip()
    stage = state.get("stage")
    try:
        value = int(raw)
    except ValueError:
        await update.effective_message.reply_text("Отправь число, пожалуйста.")
        return
    if stage == "gb":
        if not 1 <= value <= 10000:
            await update.effective_message.reply_text("Укажи от 1 до 10000 ГБ.")
            return
        state["gb"] = value
        state["stage"] = "servers_count"
        await update.effective_message.reply_text("Сколько серверов включить в тариф? Отправь число.")
    elif stage == "servers_count":
        if not 1 <= value <= len(SERVER_OPTIONS):
            await update.effective_message.reply_text(f"Укажи число от 1 до {len(SERVER_OPTIONS)}.")
            return
        state["servers_count"] = value
        state["stage"] = "servers_select"
        await update.effective_message.reply_text(
            "Выбери серверы кнопками. Нажатие добавляет или убирает галочку:",
            reply_markup=builder_keyboard()
        )
    elif stage == "days":
        if not 1 <= value <= 3650:
            await update.effective_message.reply_text("Срок должен быть от 1 до 3650 дней.")
            return
        state["days"] = value
        state["stage"] = "devices"
        await update.effective_message.reply_text("На сколько устройств рассчитать тариф? Отправь число (1–10).")
    elif stage == "devices":
        if not 1 <= value <= 10:
            await update.effective_message.reply_text("Укажи от 1 до 10 устройств.")
            return
        state["devices"] = value
        state["stage"] = "confirm"
        await show_customer_builder_summary(update.effective_message, context)


async def show_customer_builder_summary(message, context):
    state = context.user_data["customer_builder"]
    selected = state["servers"]
    rub = calc_price(state["gb"], state["days"], len(selected), state["devices"])
    state["price_rub"] = rub
    stars = stars_for_rubles(rub)
    names = "\n".join("• " + SERVER_OPTIONS[i] for i in selected)
    await message.reply_text(
        "📋 Проверь свой тариф:\n"
        f"📊 Трафик: {state['gb']} ГБ\n"
        f"🌍 Серверы ({len(selected)}):\n{names}\n"
        f"📅 Срок: {state['days']} дней\n"
        f"📱 Устройств: {state['devices']}\n"
        f"💳 Цена: {rub} ₽ ({stars} ⭐)\nВсё верно?",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("⭐ Оплатить Telegram Stars", callback_data="builder:pay")],
            [InlineKeyboardButton("🏦 Оплатить через СБП", callback_data="builder:pay_sbp")],
            [InlineKeyboardButton("🔄 Создать заново", callback_data="builder:start")],
            [InlineKeyboardButton("❌ Отмена", callback_data="builder:cancel")],
        ])
    )


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q:
        return
    data = q.data or ""
    uid = q.from_user.id
    # Never leave Telegram's button spinner running on an unhandled callback.
    if data in ("connect", "connect:reserve"):
        await q.answer()
        if data == "connect:reserve" and HAPP_RESERVE_URL:
            await q.message.reply_text("Резервная ссылка HAPP:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🌐 Открыть резерв", url=HAPP_RESERVE_URL)]]))
            return
        if data == "connect" and HAPP_CONNECT_URL:
            await q.message.reply_text("Подключение HAPP:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔥 Открыть HAPP", url=HAPP_CONNECT_URL)]]))
            return
        if PUBLIC_BASE_URL:
            with db() as c:
                paid = c.execute("SELECT delivery_key FROM orders WHERE tg_id=? AND status='issued' AND delivery_key IS NOT NULL ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
                trial = c.execute("SELECT delivery_key FROM telegram_trial_claims WHERE tg_id=?", (uid,)).fetchone()
            personal_key = (paid["delivery_key"] if paid else None) or (trial["delivery_key"] if trial else None)
            if personal_key:
                sub_url = f"{PUBLIC_BASE_URL}/happ/{personal_key}"
                await q.message.reply_text("🔌 Персональная подписка HAPP — нажми, чтобы импортировать:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📲 Импортировать в HAPP", url=sub_url)]]))
                return
        await q.message.reply_text("HAPP ещё не настроен: добавь PUBLIC_BASE_URL и ссылки/URI действующих VPN-узлов в HAPP_SERVER_LINKS_JSON.")
        return
    if data == "subscription:info":
        await q.answer()
        with db() as c:
            orders = c.execute("SELECT id,days,status,created FROM orders WHERE tg_id=? ORDER BY id DESC LIMIT 5", (uid,)).fetchall()
            trial = c.execute("SELECT expires FROM telegram_trial_claims WHERE tg_id=?", (uid,)).fetchone()
        details = ["📱 Ваша подписка:", f"📱 Лимит устройств: {DEFAULT_DEVICES}"]
        if trial:
            details.append(f"🎁 Пробный доступ до: {trial['expires']}")
        if orders:
            details.extend([f"Заказ #{r['id']}: {r['status']} • {r['days']} дней" for r in orders])
        else:
            details.append("Покупок пока нет.")
        await q.message.reply_text("\n".join(details), reply_markup=customer_home_keyboard())
        return
    if data == "servers:status":
        await q.answer()
        await q.message.reply_text("📡 Статус серверов:\n" + "\n".join("🟢 " + name for name in SERVER_OPTIONS))
        return
    if data == "gift:info":
        await q.answer()
        await q.message.reply_text("🎁 Для оформления подарочной подписки напиши в поддержку.")
        return
    if data == "referral:info":
        await q.answer()
        await q.message.reply_text("🎈 Реферальная программа пока не включена.")
        return
    if data == "connect":
        await q.answer()
        await q.message.reply_text(
            "🔌 Чтобы подключиться к SIX SEVEN VPN, открой приложение SIX SEVEN VPN, "
            "вставь полученный ключ в поле активации и нажми «Активировать». "
            "После активации выбери сервер и включи VPN. Само VPN-соединение "
            "запускается в приложении, а не в Telegram."
        )
        return
    if data == "trial:start":
        await create_trial_for_telegram(update, context)
        return
    if data == "builder:start":
        await q.answer()
        if not await member_ok(update, context):
            await q.message.reply_text("Сначала подпишись на канал.", reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📢 Подписаться", url=CHANNEL_URL)],
                [InlineKeyboardButton("✅ Проверить подписку", callback_data="checksub")]
            ]))
            return
        await begin_builder(q.message, context)
        return
    if data == "builder:cancel":
        context.user_data.pop("customer_builder", None)
        await q.answer("Конструктор отменён")
        await q.message.reply_text("Создание тарифа отменено.", reply_markup=customer_home_keyboard())
        return
    if data.startswith("builder:server:"):
        state = context.user_data.get("customer_builder")
        if not state or state.get("stage") != "servers_select":
            await q.answer("Начни создание тарифа заново.", show_alert=True)
            return
        try:
            idx = int(data.rsplit(":", 1)[1])
            if not 0 <= idx < len(SERVER_OPTIONS):
                raise ValueError
        except ValueError:
            await q.answer("Некорректный сервер.", show_alert=True)
            return
        selected = state.setdefault("servers", [])
        if idx in selected:
            selected.remove(idx)
        elif len(selected) < state.get("servers_count", 1):
            selected.append(idx)
        else:
            await q.answer("Ты уже выбрал нужное количество серверов.", show_alert=True)
            return
        rows = []
        for i in range(0, len(SERVER_OPTIONS), 2):
            row = []
            for j in range(i, min(i + 2, len(SERVER_OPTIONS))):
                label = ("✅ " if j in selected else "") + SERVER_OPTIONS[j]
                row.append(InlineKeyboardButton(label[:60], callback_data=f"builder:server:{j}"))
            rows.append(row)
        rows.append([InlineKeyboardButton("➡️ Далее", callback_data="builder:servers_done")])
        rows.append([InlineKeyboardButton("❌ Отмена", callback_data="builder:cancel")])
        await q.answer("Выбрано: %d/%d" % (len(selected), state["servers_count"]))
        await q.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup(rows))
        return
    if data == "builder:servers_done":
        state = context.user_data.get("customer_builder")
        if not state or len(state.get("servers", [])) != state.get("servers_count"):
            await q.answer("Выбери ровно столько серверов, сколько указал.", show_alert=True)
            return
        state["stage"] = "days"
        await q.answer()
        await q.message.reply_text("На сколько дней нужен тариф? Отправь число.")
        return
    if data == "builder:pay_sbp":
        state = context.user_data.get("customer_builder")
        if not state or state.get("stage") != "confirm":
            await q.answer("Сначала собери тариф заново.", show_alert=True)
            return
        await q.answer()
        await create_sbp_payment_for_order(q, context, {
            "gb": state["gb"], "days": state["days"],
            "servers": len(state["servers"]), "devices": state["devices"],
            "price_rub": state["price_rub"], "server_ids": state["servers"],
        })
        context.user_data.pop("customer_builder", None)
        return
    if data == "builder:pay":
        state = context.user_data.get("customer_builder")
        if not state or state.get("stage") != "confirm":
            await q.answer("Сначала собери тариф заново.", show_alert=True)
            return
        await q.answer()
        try:
            await send_invoice_for_order(q, context, {
                "gb": state["gb"], "days": state["days"],
                "servers": len(state["servers"]), "devices": state["devices"],
                "price_rub": state["price_rub"],
                "server_ids": state["servers"],
            })
            context.user_data.pop("customer_builder", None)
        except Exception:
            log.exception("Customer builder invoice failed")
            await q.message.reply_text("Не удалось создать счёт. Попробуй позже.")
        return
    if data == "checksub":
        if await member_ok(update, context):
            await q.answer("Подписка подтверждена")
            await q.message.reply_text(
                "💙 Подписка подтверждена! Добро пожаловать в SIX SEVEN VPN.\n"
                "Выбери нужный раздел:",
                reply_markup=customer_home_keyboard()
            )
        else:
            await q.answer("Подписка не найдена. Подпишись и попробуй снова.", show_alert=True)
        return
    if data == "home":
        await q.answer()
        if not await member_ok(update, context):
            await q.message.reply_text("Сначала подпишись на канал.", reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📢 Подписаться", url=CHANNEL_URL)],
                [InlineKeyboardButton("✅ Проверить подписку", callback_data="checksub")]
            ]))
            return
        await q.message.reply_text(
            "💙 SIX SEVEN VPN\nВыбери нужный раздел:",
            reply_markup=customer_home_keyboard()
        )
        return
    if data == "buy:start":
        await q.answer()
        if not await member_ok(update, context):
            await q.message.reply_text("Сначала подпишись на канал.", reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📢 Подписаться", url=CHANNEL_URL)],
                [InlineKeyboardButton("✅ Проверить подписку", callback_data="checksub")]
            ]))
            return
        await begin_builder(q.message, context)
        return
    if data.startswith("set:"):
        await q.answer()
        if not await member_ok(update, context):
            await q.message.reply_text("Сначала подпишись на канал.")
            return
        _, field, val = data.split(":")
        context.user_data.setdefault("tariff", {"gb":50,"days":30,"servers":1})[field] = int(val)
        await show_builder(q.message, context)
        return
    if data == "buy:pay":
        await q.answer()
        if not await member_ok(update, context):
            await q.message.reply_text("Сначала подпишись на канал.")
            return
        try:
            await send_invoice_for_order(q, context, context.user_data["tariff"])
        except Exception:
            log.exception("Invoice creation failed")
            await q.message.reply_text("Не удалось создать счёт. Проверь настройки Telegram Stars и попробуй позже.")
        return
    if data.startswith("tariff:sbp:"):
        await q.answer()
        if not await member_ok(update, context):
            await q.message.reply_text("Сначала подпишись на канал.", reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📢 Подписаться", url=CHANNEL_URL)],
                [InlineKeyboardButton("✅ Проверить", callback_data="checksub")]
            ]))
            return
        try:
            tariff_id = int(data.rsplit(":", 1)[1])
        except ValueError:
            await q.message.reply_text("Некорректный тариф.")
            return
        with db() as c:
            r = c.execute("SELECT gb,days,servers,devices,price_rub FROM tariffs WHERE id=? AND active=1", (tariff_id,)).fetchone()
        if not r:
            await q.message.reply_text("Тариф больше недоступен.")
            return
        await create_sbp_payment_for_order(q, context, dict(r))
        return
    if data.startswith("tariff:buy:"):
        await q.answer()
        if not await member_ok(update, context):
            await q.message.reply_text("Сначала подпишись на канал.")
            return
        try:
            tariff_id = int(data.rsplit(":", 1)[1])
        except ValueError:
            await q.message.reply_text("Некорректный тариф.")
            return
        with db() as c:
            r = c.execute("SELECT gb,days,servers,devices,price_rub FROM tariffs WHERE id=? AND active=1", (tariff_id,)).fetchone()
        if not r:
            await q.message.reply_text("Тариф больше недоступен.")
            return
        await send_invoice_for_order(q, context, dict(r))
        return
    if data == "myorders":
        await q.answer()
        if not await member_ok(update, context):
            await q.message.reply_text("Сначала подпишись на канал.", reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📢 Подписаться", url=CHANNEL_URL)],
                [InlineKeyboardButton("Проверить", callback_data="checksub")]
            ]))
            return
        await myorders(update, context)
        return
    if data == "support:start":
        await q.answer()
        with db() as c:
            row=c.execute("SELECT id FROM support_tickets WHERE user_id=? AND status='open' ORDER BY id DESC LIMIT 1",(q.from_user.id,)).fetchone()
            if row: tid=row["id"]
            else:
                cur=c.execute("INSERT INTO support_tickets(user_id,full_name,username,message,status,created) VALUES(?,?,?,'Чат открыт','open',?)",(q.from_user.id,q.from_user.full_name,q.from_user.username or '',iso_now())); tid=cur.lastrowid
        context.user_data.update(support_chat_active=True,support_ticket_id=tid)
        await q.message.reply_text("💬 Чат поддержки открыт. Пиши сюда. Он завершится только после закрытия оператором.")
        return
    if data == "key:create":
        if not can_manage_keys(uid):
            await q.answer("⛔ Нет доступа к управлению ключами.", show_alert=True)
            return
        await q.answer()
        context.user_data["key_wizard"] = {"stage": "gb"}
        await q.message.reply_text("🧰 Создание ключа\nШаг 1/5 — сколько ГБ? Отправь число. Для безлимита отправь 0.")
        return

    if data.startswith("adm:"):
        role = get_role(uid)
        if not role:
            await q.answer("Нет доступа", show_alert=True); return
        section = data.split(":",1)[1]
        allowed = {
            "owner": {"stats", "orders", "requests", "keys", "tariffs", "roles", "help"},
            "tech": {"stats", "orders", "requests", "keys", "help"},
            "junior": {"orders", "help"},
        }
        if section not in allowed.get(role, set()):
            await q.answer("Недостаточно прав для этого раздела.", show_alert=True)
            return
        await q.answer()
        if section == "stats":
            with db() as c:
                n_orders = c.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"]
                paid = c.execute("SELECT COUNT(*) n FROM orders WHERE status LIKE 'paid%' OR status='issued'").fetchone()["n"]
                keys = c.execute("SELECT COUNT(*) n FROM licenses").fetchone()["n"]
            msg = f"📊 Статистика\nЗаказов: {n_orders}\nОплачено/в обработке: {paid}\nКлючей: {keys}"
        elif section == "orders":
            with db() as c:
                rows = c.execute("SELECT id,tg_id,price_rub,status FROM orders ORDER BY id DESC LIMIT 12").fetchall()
            msg = "🧾 Заказы:\n" + ("\n".join(f"#{r['id']} • {r['tg_id']} • {r['price_rub']} ₽ • {r['status']}" for r in rows) or "Пока нет.")
        elif section == "requests":
            msg = await requests_text()
        elif section == "keys":
            if not can_manage_keys(uid):
                await q.message.reply_text("⛔ Только владелец или техспециалист может управлять ключами."); return
            with db() as c:
                rows = c.execute("SELECT id,expires,revoked,max_devices FROM licenses ORDER BY id DESC LIMIT 10").fetchall()
            msg = "🔑 Последние ключи:\n" + ("\n".join(f"#{r['id']} • {'отозван' if r['revoked'] else 'активен'} • до {r['expires'] or 'бессрочно'} • устройств {r['max_devices']}" for r in rows) or "Ключей пока нет.")
        elif section == "tariffs":
            msg = "🎟 Тарифы задаются владельцем через команду:\n/tariff Название;ГБ;дни;серверы;цена₽"
        elif section == "roles":
            msg = "👥 Роли (только владелец):\n/role add TELEGRAM_ID junior\n/role add TELEGRAM_ID tech\n/role remove TELEGRAM_ID\nМладший админ: просмотр заказов.\nТехспециалист: управление ключами и рабочими разделами."
        else:
            msg = "Команды:\n/admin\n/whoami\n/role add|remove ...\n/tariff ...\n/makekey ДНИ [МЕТКА]\n/revoke ID"
        if section == "keys":
            await q.message.reply_text(
                msg,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("➕ Создать ключ вручную", callback_data="key:create")]
                ])
            )
        else:
            await q.message.reply_text(msg)
        return
    if data.startswith("payok:") or data.startswith("issue:") or data.startswith("reject:"):
        if not is_owner(uid):
            await q.answer("Только владелец может подтверждать оплату и выдачу.", show_alert=True); return
        await q.answer()
        action, oid_s = data.split(":")
        oid = int(oid_s)
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            if not row:
                c.rollback()
                await q.message.reply_text("Заказ не найден."); return
            if action == "payok":
                if row["status"] != "paid_pending_review":
                    c.rollback()
                    await q.message.reply_text("Заказ не ожидает подтверждения оплаты."); return
                c.execute("UPDATE orders SET status='payment_confirmed' WHERE id=?", (oid,))
                msg = f"Оплата заказа #{oid} подтверждена. Теперь можно отдельно выдать ключ."
            elif action == "issue":
                if row["status"] != "payment_confirmed":
                    c.rollback()
                    await q.message.reply_text("Сначала нажми «Подтвердить оплату»."); return
                key = make_key()
                expires = (utcnow() + timedelta(days=row["days"])).isoformat()
                c.execute("INSERT INTO licenses(key_hash,expires,max_devices,revoked,created,source_order) VALUES(?,?,?,0,?,?)",
                          (hash_value(key), expires, row["devices"], iso_now(), oid))
                c.execute("UPDATE orders SET status='issued',license_id=last_insert_rowid() WHERE id=?", (oid,))
                c.commit()
                msg = f"🔑 Ключ для заказа #{oid}:\n`{key}`\nСрок: {row['days']} дней • устройств: {row['devices']}"
                try:
                    await context.bot.send_message(row["tg_id"], f"🎉 Твой ключ SIX SEVEN:\n`{key}`\nСрок: {row['days']} дней. Активируй его в приложении.", parse_mode=ParseMode.MARKDOWN)
                except Exception:
                    log.exception("Could not deliver key to customer")
            else:
                if row["status"] == "issued":
                    c.rollback()
                    await q.message.reply_text("Ключ уже выдан; сначала отзови его отдельно."); return
                c.execute("UPDATE orders SET status='rejected' WHERE id=?", (oid,))
                msg = f"Заказ #{oid} отклонён."
                c.commit()
            if action == "payok":
                c.commit()
        await q.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)
        return

async def show_customer_tariffs(message):
    with db() as c:
        rows = c.execute(
            "SELECT id,title,gb,days,servers,devices,price_rub FROM tariffs "
            "WHERE active=1 ORDER BY days,price_rub,id"
        ).fetchall()
    if not rows:
        await message.reply_text("Тарифы временно недоступны. Напиши в поддержку.")
        return
    buttons = []
    for r in rows:
        stars = stars_for_rubles(int(r["price_rub"]))
        buttons.append([
            InlineKeyboardButton(f"{r['title']} — {stars} ⭐", callback_data=f"tariff:buy:{r['id']}"),
            InlineKeyboardButton(f"{r['title']} — {int(r['price_rub'])} ₽ СБП", callback_data=f"tariff:sbp:{r['id']}"),
        ])
    buttons.append([InlineKeyboardButton("🏠 Главное меню", callback_data="home")])
    await message.reply_text(
        "🎟 **Тарифы SIX SEVEN VPN**\n"
        "Выбери срок подписки. После успешной оплаты Telegram Stars ключ будет выдан автоматически.",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup(buttons)
    )

async def show_builder(message, context):
    t = context.user_data.get("tariff", {"gb":50,"days":30,"servers":1})
    rub = calc_price(t["gb"], t["days"], t["servers"])
    stars = stars_for_rubles(rub)
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("25 ГБ", callback_data="set:gb:25"),
         InlineKeyboardButton("50 ГБ", callback_data="set:gb:50"),
         InlineKeyboardButton("100 ГБ", callback_data="set:gb:100")],
        [InlineKeyboardButton("30 дней", callback_data="set:days:30"),
         InlineKeyboardButton("90 дней", callback_data="set:days:90"),
         InlineKeyboardButton("180 дней", callback_data="set:days:180")],
        [InlineKeyboardButton("1 сервер", callback_data="set:servers:1"),
         InlineKeyboardButton("3 сервера", callback_data="set:servers:3"),
         InlineKeyboardButton("5 серверов", callback_data="set:servers:5")],
        [InlineKeyboardButton(f"💳 Оплатить {stars} ⭐", callback_data="buy:pay")],
    ])
    await message.reply_text(
        f"🛒 Конструктор тарифа SIX SEVEN\n"
        f"Трафик: {t['gb']} ГБ\nСрок: {t['days']} дней\nСерверов: {t['servers']}\n"
        f"Устройств: {DEFAULT_DEVICES}\n"
        f"Цена: {rub} ₽ = {stars} ⭐\nКурс расчёта: 1 ⭐ = 1,5 ₽.\n"
        "Цена округляется вверх до ближайших 50 ₽.",
        reply_markup=kb
    )

async def role_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("⛔ Только владелец может назначать роли."); return
    args = context.args
    if len(args) == 3 and args[0] == "add":
        try: target = int(args[1])
        except ValueError:
            await update.effective_message.reply_text("ID должен быть числом."); return
        role = args[2].lower()
        if role not in ("junior", "tech") or target == OWNER_ID:
            await update.effective_message.reply_text("Роль: junior или tech. Владельца менять нельзя."); return
        with db() as c:
            c.execute("INSERT INTO roles(tg_id,role,added_by,created) VALUES(?,?,?,?) ON CONFLICT(tg_id) DO UPDATE SET role=excluded.role,added_by=excluded.added_by",
                      (target, role, OWNER_ID, iso_now()))
        await update.effective_message.reply_text(f"✅ Роль {role} назначена: {target}")
    elif len(args) == 2 and args[0] == "remove":
        try: target = int(args[1])
        except ValueError:
            await update.effective_message.reply_text("ID должен быть числом."); return
        with db() as c: c.execute("DELETE FROM roles WHERE tg_id=? AND tg_id<>?", (target, OWNER_ID))
        await update.effective_message.reply_text(f"Роль удалена для {target}, если она существовала.")
    else:
        await update.effective_message.reply_text("Использование:\n/role add ID junior\n/role add ID tech\n/role remove ID")

async def tariff_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("⛔ Только владелец может создавать тарифы."); return
    raw = " ".join(context.args)
    try:
        parts = [x.strip() for x in raw.split(";")]
        if len(parts) == 5:
            title, gb, days, servers, price = parts
            gb_i, days_i, servers_i, price_i = int(gb), int(days), int(servers), int(price)
            if not title or not (1 <= gb_i <= 10000 and 1 <= days_i <= 3650 and 1 <= servers_i <= 20 and price_i > 0):
                raise ValueError("tariff values out of range")
            with db() as c:
                c.execute("INSERT INTO tariffs(title,gb,days,servers,devices,price_rub,active) VALUES(?,?,?,?,?,?,1)",
                          (title, gb_i, days_i, servers_i, DEFAULT_DEVICES, price_i))
        elif len(parts) == 7 and parts[0].lower() == "edit":
            tariff_id, title, gb, days, servers, devices, price = parts
            tariff_id_i, gb_i, days_i, servers_i, devices_i, price_i = int(tariff_id), int(gb), int(days), int(servers), int(devices), int(price)
            if not title or not (1 <= gb_i <= 10000 and 1 <= days_i <= 3650 and 1 <= servers_i <= 20 and 1 <= devices_i <= 10 and price_i > 0):
                raise ValueError("tariff values out of range")
            with db() as c:
                cur = c.execute("UPDATE tariffs SET title=?,gb=?,days=?,servers=?,devices=?,price_rub=? WHERE id=?",
                                (title, gb_i, days_i, servers_i, devices_i, price_i, tariff_id_i))
            if not cur.rowcount:
                await update.effective_message.reply_text("Тариф с таким ID не найден.")
                return
        else:
            raise ValueError("bad tariff format")
        await update.effective_message.reply_text("✅ Тариф сохранён. Тариф сохранён.")
    except Exception:
        await update.effective_message.reply_text(
            "Формат создания:\n/tariff Название;ГБ;дни;серверы;цена₽\n"
            "Формат изменения:\n/tariff edit ID;Название;ГБ;дни;серверы;устройства;цена₽"
        )

async def makekey_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not can_manage_keys(update.effective_user.id):
        await update.effective_message.reply_text("⛔ Нет доступа к управлению ключами."); return
    try:
        days = int(context.args[0]) if context.args else 36500
        if days < 0:
            raise ValueError("days must be zero or positive")
        label = " ".join(context.args[1:]) or "manual"
        expiry = None if days == 0 or days >= 36500 else (utcnow()+timedelta(days=days)).isoformat()
        key = make_key()
        with db() as c:
            c.execute("INSERT INTO licenses(key_hash,expires,max_devices,revoked,created) VALUES(?,?,?,0,?)",
                      (hash_value(key), expiry, DEFAULT_DEVICES, iso_now()))
            c.execute("INSERT INTO owner_keys(key_hash,label,created) VALUES(?,?,?)",
                      (hash_value(key), label, iso_now()))
        await update.effective_message.reply_text(f"🔑 Создан ключ:\n`{key}`\nСрок: {expiry or 'бессрочно'}\nУстройств: {DEFAULT_DEVICES}",
                                                   parse_mode=ParseMode.MARKDOWN)
    except Exception:
        await update.effective_message.reply_text("Использование: /makekey 30 название (0 = бессрочно)")

async def revoke_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not can_manage_keys(update.effective_user.id):
        await update.effective_message.reply_text("⛔ Нет доступа."); return
    try: lid = int(context.args[0])
    except Exception:
        await update.effective_message.reply_text("Использование: /revoke ID_лицензии"); return
    with db() as c:
        cur = c.execute("UPDATE licenses SET revoked=1 WHERE id=?", (lid,))
    await update.effective_message.reply_text("Ключ отозван." if cur.rowcount else "Ключ не найден.")

async def close_support_chat_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid=update.effective_user.id if update.effective_user else 0
    if not get_role(uid): await update.effective_message.reply_text("Закрыть чат может только оператор."); return
    tid=context.user_data.get("support_reply_ticket")
    if not tid: await update.effective_message.reply_text("Сначала открой обращение и нажми «Ответить»."); return
    with db() as c:
        row=c.execute("SELECT user_id FROM support_tickets WHERE id=? AND status='open'",(tid,)).fetchone()
        if row: c.execute("UPDATE support_tickets SET status='closed',answered=? WHERE id=?",(iso_now(),tid))
    if row and bot_app and bot_app.running: await bot_app.bot.send_message(row["user_id"],f"🔒 Чат #{tid} завершён оператором. Для нового обращения нажми «Поддержка».")
    context.user_data.pop("support_reply_ticket",None)
    await update.effective_message.reply_text(f"Чат #{tid} закрыт.")


async def support_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.user_data.get("awaiting_support"):
        return
    user = update.effective_user
    body = (update.effective_message.text or "").strip()
    if not body:
        await update.effective_message.reply_text("Отправь текстовое описание проблемы.")
        return
    context.user_data["awaiting_support"] = False
    if not OWNER_ID or not admin_bot_app or not admin_bot_app.running:
        await update.effective_message.reply_text("Поддержка временно недоступна. Попробуй позже.")
        return
    try:
        with db() as c:
            cur = c.execute(
                "INSERT INTO support_tickets(user_id,full_name,username,message,status,created) VALUES(?,?,?,?, 'open',?)",
                (user.id, user.full_name, user.username or "", body, iso_now())
            )
            ticket_id = cur.lastrowid
        await admin_bot_app.bot.send_message(
            OWNER_ID,
            f"🆘 Новое обращение #{ticket_id} в поддержку SIX SEVEN VPN\n"
            f"От: {user.full_name} (ID {user.id}, @{user.username or 'нет'})\n{body}\n"
            "Открой раздел «Отдел поддержки» в меню админ-бота.",
        )
        await update.effective_message.reply_text("✅ Обращение принято. Ответ придёт сюда, в этот бот.")
    except Exception:
        log.exception("Could not save/notify support ticket")
        await update.effective_message.reply_text("Не удалось передать сообщение. Попробуй позже.")


async def support_section(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not get_role(q.from_user.id):
        if q: await q.answer("Нет доступа.", show_alert=True)
        return
    with db() as c:
        rows = c.execute(
            "SELECT id,user_id,full_name,message,status,created FROM support_tickets ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, id DESC LIMIT 30"
        ).fetchall()
    buttons = []
    for r in rows:
        status = "🆕" if r["status"] == "open" else "✅"
        preview = (r["message"] or "").replace("\n", " ")[:28]
        buttons.append([InlineKeyboardButton(
            f"{status} #{r['id']} · {r['full_name'] or r['user_id']} · {preview}",
            callback_data=f"support:ticket:{r['id']}"
        )])
    buttons.append([InlineKeyboardButton("🔄 Обновить", callback_data="support:section")])
    buttons.append([InlineKeyboardButton("⬅️ В админ-меню", callback_data="adm:home")])
    await q.answer()
    await q.message.reply_text(
        "🆘 ОТДЕЛ ПОДДЕРЖКИ\nВыбери обращение. 🆕 — ожидает ответа, ✅ — уже отвечено.",
        reply_markup=InlineKeyboardMarkup(buttons)
    )


async def support_ticket_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not get_role(q.from_user.id):
        if q: await q.answer("Нет доступа.", show_alert=True)
        return
    try:
        ticket_id = int(q.data.rsplit(":", 1)[1])
    except (ValueError, IndexError):
        await q.answer("Некорректный номер обращения.", show_alert=True)
        return
    with db() as c:
        row = c.execute("SELECT * FROM support_tickets WHERE id=?", (ticket_id,)).fetchone()
    if not row:
        await q.answer("Обращение не найдено.", show_alert=True)
        return
    context.user_data["support_reply_ticket"] = ticket_id
    await q.answer()
    await q.message.reply_text(
        f"🆘 Обращение #{ticket_id}\nОт: {row['full_name']} (ID {row['user_id']}, @{row['username'] or 'нет'})\n"
        f"Статус: {'ожидает ответа' if row['status'] == 'open' else 'отвечено'}\n{row['message']}\n"
        "Нажми «Ответить», чтобы написать клиенту.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("↩️ Ответить", callback_data=f"support:reply:{ticket_id}")
        ], [InlineKeyboardButton("🔒 Завершить чат", callback_data=f"support:close:{ticket_id}")], [InlineKeyboardButton("⬅️ К обращениям", callback_data="support:section")]])
    )


async def support_reply_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.data:
        return
    if not get_role(q.from_user.id):
        await q.answer("Нет доступа.", show_alert=True)
        return
    try:
        ticket_id = int(q.data.rsplit(":", 1)[1])
    except (ValueError, IndexError):
        await q.answer("Некорректный номер обращения.", show_alert=True)
        return
    with db() as c:
        row = c.execute("SELECT user_id FROM support_tickets WHERE id=?", (ticket_id,)).fetchone()
    if not row:
        await q.answer("Обращение не найдено.", show_alert=True)
        return
    context.user_data["support_reply_ticket"] = ticket_id
    await q.answer()
    await q.message.reply_text(f"✍️ Напиши ответ клиенту по обращению #{ticket_id} одним сообщением.")


async def admin_key_wizard_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get("key_wizard")
    if not state:
        return
    msg = update.effective_message
    user = update.effective_user
    if not user or not can_manage_keys(user.id):
        context.user_data.pop("key_wizard", None)
        return
    raw = (msg.text or "").strip()
    stage = state.get("stage")
    if stage == "servers":
        try: value = int(raw)
        except ValueError:
            await msg.reply_text("Отправь количество серверов числом.")
            return
        if not 1 <= value <= len(SERVER_OPTIONS):
            await msg.reply_text(f"Укажи число от 1 до {len(SERVER_OPTIONS)}.")
            return
        state["server_count"] = value
        state["servers"] = []
        state["stage"] = "servers_select"
        rows = []
        for i in range(0, len(SERVER_OPTIONS), 2):
            row = []
            for j in range(i, min(i+2, len(SERVER_OPTIONS))):
                row.append(InlineKeyboardButton(SERVER_OPTIONS[j], callback_data=f"admkey:server:{j}"))
            rows.append(row)
        rows.append([InlineKeyboardButton("➡️ Далее", callback_data="admkey:servers_done")])
        await msg.reply_text("Выбери нужные серверы кнопками:", reply_markup=InlineKeyboardMarkup(rows))
        return
    try: value = int(raw)
    except ValueError:
        await msg.reply_text("Отправь число.")
        return
    if stage == "gb":
        if not 0 <= value <= 10000:
            await msg.reply_text("ГБ: 0 для безлимита или от 1 до 10000.")
            return
        state["gb"] = value
        state["stage"] = "servers"
        await msg.reply_text("Шаг 2/5 — сколько серверов включить?")
    elif stage == "days":
        if not 0 <= value <= 36500:
            await msg.reply_text("Срок: от 1 до 36500 дней; 0 — бессрочно.")
            return
        state["days"] = value
        state["stage"] = "devices"
        await msg.reply_text("Шаг 5/5 — сколько устройств разрешить? (1–10)")
    elif stage == "devices":
        if not 1 <= value <= 10:
            await msg.reply_text("Укажи от 1 до 10 устройств.")
            return
        state["devices"] = value
        state["stage"] = "confirm"
        await show_admin_key_summary(msg, context)


async def show_admin_key_summary(message, context):
    st = context.user_data["key_wizard"]
    server_names = [SERVER_OPTIONS[i] for i in st["servers"]]
    await message.reply_text(
        "📋 Проверь параметры ключа:\n"
        f"📊 Трафик: {'Безлимит' if st['gb'] == 0 else str(st['gb']) + ' ГБ'}\n"
        f"🌍 Серверы: {', '.join(server_names)}\n"
        f"📅 Срок: {'Бессрочно' if st['days'] == 0 else str(st['days']) + ' дней'}\n"
        f"📱 Устройств: {st['devices']}\nВсё верно?",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Да, создать ключ", callback_data="admkey:confirm")],
            [InlineKeyboardButton("❌ Отмена", callback_data="admkey:cancel")],
        ])
    )


async def support_reply_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send an admin's reply through the customer bot without taking down either poller."""
    message = update.effective_message
    admin_user = update.effective_user
    ticket_id = context.user_data.get("support_reply_ticket")

    # This handler is registered for all text messages in the admin bot; ignore
    # messages that are not part of an active support reply.
    if not ticket_id:
        return
    if not message or not admin_user:
        return
    if not get_role(admin_user.id):
        context.user_data.pop("support_reply_ticket", None)
        await message.reply_text("⛔ Нет доступа к ответам поддержки.")
        return

    body = (message.text or "").strip()
    if not body:
        await message.reply_text("Отправь текстовый ответ одним сообщением.")
        return

    try:
        ticket_id = int(ticket_id)
        with db() as c:
            ticket = c.execute(
                "SELECT user_id, status FROM support_tickets WHERE id=?",
                (ticket_id,),
            ).fetchone()
        if not ticket:
            context.user_data.pop("support_reply_ticket", None)
            await message.reply_text("❌ Обращение уже не найдено. Открой его заново в отделе поддержки.")
            return
        if ticket["status"] != "open":
            context.user_data.pop("support_reply_ticket", None)
            await message.reply_text("Этот чат уже закрыт. Открой другое обращение.")
            return

        # The customer must receive the answer from the customer-facing bot,
        # because that is the bot the customer originally contacted.
        customer_app = bot_app
        if customer_app is None or not customer_app.running:
            await message.reply_text("⚠️ Клиентский бот сейчас не запущен. Ответ пока не отправлен.")
            return

        clean_body = body.replace("\n", "\n")
        await customer_app.bot.send_message(
            chat_id=int(ticket["user_id"]),
            text=f"💬 Ответ поддержки SIX SEVEN VPN:\n{clean_body}",
        )

        with db() as c:
            c.execute("UPDATE support_tickets SET answered=? WHERE id=? AND status='open'", (iso_now(),ticket_id))
        await message.reply_text(f"Ответ по чату #{ticket_id} отправлен. Чат остаётся открытым. Закрой его кнопкой «Завершить чат».")

    except Exception as exc:
        # Log the real traceback on Render; keep both Telegram applications alive.
        log.exception("Support reply failed (ticket=%s, admin=%s)", ticket_id, admin_user.id)
        await message.reply_text(
            "❌ Не удалось отправить ответ. Боты продолжают работать; "
            "проверь журнал Render — там записана точная причина ошибки."
        )


async def customer_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q and q.data and q.data.startswith(("adm:", "key:", "payok:", "issue:", "reject:", "approve:", "admkey:")):
        await q.answer("Эта функция доступна только в админ-боте.", show_alert=True)
        return
    try:
        await callback(update, context)
    except Exception:
        log.exception("Customer callback failed (user=%s, data=%s)",
                      q.from_user.id if q else None, q.data if q else None)
        if q:
            try:
                await q.answer("Не удалось выполнить действие. Ошибка записана в журнал Render.", show_alert=True)
            except Exception:
                pass
        elif update.effective_message:
            await update.effective_message.reply_text("Не удалось выполнить действие. Попробуй позже.")


async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q and update.effective_chat and update.effective_chat.type != "private":
        await q.answer("Админ-бот работает только в личном чате.", show_alert=True)
        return
    if q and q.data:
        if q.data.startswith("admkey:"):
            if not can_manage_keys(q.from_user.id):
                await q.answer("Нет доступа.", show_alert=True)
                return
            st = context.user_data.get("key_wizard")
            if q.data.startswith("admkey:server:"):
                try: idx = int(q.data.rsplit(":", 1)[1])
                except ValueError:
                    await q.answer("Ошибка сервера.", show_alert=True); return
                if not st or st.get("stage") != "servers_select" or idx not in range(len(SERVER_OPTIONS)):
                    await q.answer("Сценарий устарел.", show_alert=True); return
                chosen = st["servers"]
                if idx in chosen: chosen.remove(idx)
                elif len(chosen) < st["server_count"]: chosen.append(idx)
                else:
                    await q.answer("Лимит выбора достигнут.", show_alert=True); return
                rows=[]
                for i in range(0, len(SERVER_OPTIONS), 2):
                    row=[]
                    for j in range(i, min(i+2, len(SERVER_OPTIONS))):
                        row.append(InlineKeyboardButton((("✅ " if j in chosen else "") + SERVER_OPTIONS[j])[:60], callback_data=f"admkey:server:{j}"))
                    rows.append(row)
                rows.append([InlineKeyboardButton("➡️ Далее", callback_data="admkey:servers_done")])
                await q.answer(f"{len(chosen)}/{st['server_count']}")
                await q.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup(rows))
                return
            if q.data == "admkey:servers_done":
                if not st or len(st.get("servers", [])) != st.get("server_count"):
                    await q.answer("Выбери нужное количество серверов.", show_alert=True); return
                st["stage"] = "days"
                await q.answer()
                await q.message.reply_text("Шаг 4/5 — на сколько дней создать ключ? 0 — бессрочно.")
                return
            if q.data == "admkey:cancel":
                context.user_data.pop("key_wizard", None)
                await q.answer("Отменено")
                await q.message.reply_text("Создание ключа отменено.")
                return
            if q.data == "admkey:confirm":
                # Answer the callback immediately so Telegram never leaves the
                # confirmation button spinning while SQLite is being updated.
                if not st or st.get("stage") != "confirm":
                    await q.answer("Сначала собери параметры заново.", show_alert=True)
                    return
                required = ("gb", "days", "devices", "servers")
                if any(k not in st for k in required):
                    await q.answer("Не все параметры заполнены. Начни заново.", show_alert=True)
                    context.user_data.pop("key_wizard", None)
                    return
                try:
                    gb = int(st["gb"])
                    days = int(st["days"])
                    devices = int(st["devices"])
                    selected = st["servers"]
                    if not (0 <= gb <= 10000 and 0 <= days <= 36500 and 1 <= devices <= 10):
                        raise ValueError("invalid key parameters")
                    if not selected or len(selected) != len(set(selected)):
                        raise ValueError("invalid server selection")
                    if any(not isinstance(i, int) or i < 0 or i >= len(SERVER_OPTIONS) for i in selected):
                        raise ValueError("invalid server index")

                    await q.answer("Создаю ключ…")
                    key = make_key()
                    key_hash = hash_value(key)
                    expiry = None if days == 0 else (utcnow() + timedelta(days=days)).isoformat()
                    server_json = json.dumps([SERVER_OPTIONS[i] for i in selected], ensure_ascii=False)
                    with db() as c:
                        c.execute("BEGIN IMMEDIATE")
                        c.execute(
                            """INSERT INTO licenses(key_hash,expires,max_devices,revoked,created,
                               traffic_gb,server_ids,unlimited_traffic)
                               VALUES(?,?,?,0,?,?,?,?)""",
                            (key_hash, expiry, devices, iso_now(),
                             None if gb == 0 else gb, server_json, int(gb == 0))
                        )
                        c.execute(
                            "INSERT INTO owner_keys(key_hash,label,created) VALUES(?,?,?)",
                            (key_hash, "admin_builder", iso_now())
                        )
                        c.commit()
                    await q.message.reply_text(
                        f"🔑 Ключ создан успешно!\n`{key}`\n"
                        f"Трафик: {'Безлимит' if gb == 0 else str(gb) + ' ГБ'}\n"
                        f"Срок: {'Бессрочно' if days == 0 else str(days) + ' дней'}\n"
                        f"Устройств: {devices}\n"
                        f"Серверы: {len(selected)}",
                        parse_mode=ParseMode.MARKDOWN
                    )
                    context.user_data.pop("key_wizard", None)
                except Exception:
                    log.exception("Guided admin key creation failed (admin=%s)", q.from_user.id)
                    # The callback has already been answered; send a visible error
                    # and keep the wizard so the admin can retry or cancel.
                    await q.message.reply_text(
                        "❌ Не удалось создать ключ. Ошибка записана в журнал Render. "
                        "Попробуй нажать «Создать ключ» ещё раз."
                    )
                return
        if q.data == "adm:home":
            if not get_role(q.from_user.id):
                await q.answer("Нет доступа.", show_alert=True)
                return
            await q.answer()
            await q.message.reply_text("🛠 SIX SEVEN VPN — админ-панель", reply_markup=admin_home(q.from_user.id))
            return
        if q.data == "support:section":
            await support_section(update, context)
            return
        if q.data.startswith("support:ticket:"):
            await support_ticket_callback(update, context)
            return
        if q.data.startswith("support:reply:"):
            await support_reply_callback(update, context)
            return
        if q.data.startswith("support:close:"):
            if not get_role(q.from_user.id): await q.answer("Нет доступа",show_alert=True); return
            try: tid=int(q.data.rsplit(":",1)[1])
            except ValueError: await q.answer("Некорректный ID",show_alert=True); return
            with db() as c:
                row=c.execute("SELECT user_id FROM support_tickets WHERE id=? AND status='open'",(tid,)).fetchone()
                if row: c.execute("UPDATE support_tickets SET status='closed',answered=? WHERE id=?",(iso_now(),tid))
            if row and bot_app and bot_app.running: await bot_app.bot.send_message(row["user_id"],f"🔒 Чат #{tid} закрыт оператором. Для нового обращения нажми «Поддержка».")
            await q.answer("Чат закрыт"); await q.message.reply_text(f"Чат #{tid} закрыт."); return
    try:
        await callback(update, context)
    except Exception:
        log.exception("Unhandled admin callback failed (admin=%s, data=%s)",
                      q.from_user.id if q else None, q.data if q else None)
        if q:
            try:
                await q.answer("Ошибка обработки кнопки. Подробности записаны в журнал Render.", show_alert=True)
            except Exception:
                pass
        elif update.effective_message:
            await update.effective_message.reply_text("Произошла ошибка. Подробности записаны в журнал Render.")


async def telegram_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Log uncaught Telegram update errors for diagnosis without stopping polling."""
    log.error("Unhandled Telegram update error", exc_info=context.error)


async def configure_customer_bot(application: Application):
    # Клиентский бот: только пользовательские команды и сценарии.
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", start))
    application.add_handler(CommandHandler("rules", rules_command))
    application.add_handler(CommandHandler("paysupport", paysupport_command))
    application.add_handler(CommandHandler("closechat", close_support_chat_command))
    application.add_handler(PreCheckoutQueryHandler(precheckout))
    application.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, customer_builder_text), group=0)
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, support_message), group=1)
    application.add_handler(CallbackQueryHandler(customer_callback))
    application.add_error_handler(telegram_error_handler)


async def configure_admin_bot(application: Application):
    # Админские функции и ответы службы поддержки доступны только здесь.
    application.add_handler(CommandHandler("start", admin_start))
    application.add_handler(CommandHandler("admin", admin))
    application.add_handler(CommandHandler("closechat", close_support_chat_command))
    application.add_handler(CommandHandler("whoami", whoami))
    application.add_handler(CommandHandler("stats", stats_command))
    application.add_handler(CommandHandler("requests", requests_command))
    application.add_handler(CommandHandler("users", users_command))
    application.add_handler(CommandHandler("role", role_command))
    application.add_handler(CommandHandler("tariff", tariff_command))
    application.add_handler(CommandHandler("makekey", makekey_command))
    application.add_handler(CommandHandler("revoke", revoke_command))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, admin_key_wizard_text), group=0)
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, support_reply_message), group=1)
    application.add_handler(CallbackQueryHandler(admin_callback))
    application.add_error_handler(telegram_error_handler)


def polling_error_callback(error: Exception):
    # python-telegram-bot calls this for polling transport errors. Keep the
    # FastAPI process alive and make conflicts visible in Render logs.
    log.error("Telegram polling error: %s", error, exc_info=error)


async def start_application(application: Application):
    """Start one bot; clean up partially-started PTB state if startup fails."""
    try:
        await application.initialize()
        await application.start()
        if application.updater:
            await application.updater.start_polling(error_callback=polling_error_callback)
    except Exception:
        log.exception("Telegram application failed to start")
        try:
            await stop_application(application)
        except Exception:
            log.exception("Failed to clean up partially started Telegram application")
        raise


async def startup():
    global bot_app, admin_bot_app
    init_db()

    # A token may only have one polling process. A misconfigured duplicate
    # token must not be started twice inside this service.
    if BOT_TOKEN and ADMIN_BOT_TOKEN and BOT_TOKEN == ADMIN_BOT_TOKEN:
        log.error("Customer and admin bot tokens are identical; admin bot disabled to prevent getUpdates conflict")

    if BOT_TOKEN:
        try:
            candidate = Application.builder().token(BOT_TOKEN).build()
            await configure_customer_bot(candidate)
            await start_application(candidate)
            bot_app = candidate
            log.info("SIX SEVEN customer bot started")
        except Exception:
            bot_app = None
            log.exception("Customer bot failed to start; API and admin bot will continue")
    else:
        log.warning("No TELEGRAM_BOT_TOKEN: customer bot disabled; API only.")

    if ADMIN_BOT_TOKEN and ADMIN_BOT_TOKEN != BOT_TOKEN:
        if not OWNER_ID:
            log.error("ADMIN_BOT_TOKEN is set but ADMIN_TELEGRAM_ID is missing/invalid; admin access will be denied.")
        try:
            candidate = Application.builder().token(ADMIN_BOT_TOKEN).build()
            await configure_admin_bot(candidate)
            await start_application(candidate)
            admin_bot_app = candidate
            log.info("SIX SEVEN separate admin bot started")
        except Exception:
            admin_bot_app = None
            log.exception("Admin bot failed to start; API and customer bot will continue")
    elif not ADMIN_BOT_TOKEN:
        log.warning("No ADMIN_BOT_TOKEN: separate admin bot is disabled.")


async def stop_application(application: Application | None):
    if not application:
        return
    # Stop each PTB layer independently so a failure in one doesn't prevent
    # the remaining bot from being shut down cleanly.
    if application.updater and application.updater.running:
        try:
            await application.updater.stop()
        except Exception:
            log.exception("Failed to stop Telegram updater")
    if application.running:
        try:
            await application.stop()
        except Exception:
            log.exception("Failed to stop Telegram application")
    try:
        await application.shutdown()
    except Exception:
        log.exception("Failed to shut down Telegram application")


async def shutdown():
    global bot_app, admin_bot_app
    await stop_application(admin_bot_app)
    await stop_application(bot_app)
    admin_bot_app = None
    bot_app = None

@app.on_event("startup")
async def on_startup():
    try:
        await startup()
    except Exception:
        # Database initialization or other fatal startup error. Bot-specific
        # failures are isolated above and should not take the API offline.
        log.exception("Backend startup failed; API remains available.")

@app.on_event("shutdown")
async def on_shutdown():
    await shutdown()

@app.post("/payments/yookassa/webhook")
async def yookassa_webhook(request: Request):
    """YooKassa webhook endpoint. Payment details are re-fetched/authenticated server-side."""
    try:
        body = await request.json()
        event = body.get("event")
        obj = body.get("object") or {}
        payment_id = obj.get("id")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid webhook JSON")
    if event not in ("payment.succeeded", "payment.waiting_for_capture") or not payment_id:
        return {"ok": True, "ignored": True}
    result = await fulfill_yookassa_payment(str(payment_id))
    if result.get("status") == "issued" and bot_app and bot_app.running:
        try:
            await bot_app.bot.send_message(
                int(result["telegram_user_id"]),
                f"🎉 СБП оплата подтверждена! Заказ #{result['order_id']} активирован.\n"
                f"🔑 Ключ: `{result['key']}`\nСрок: {result['days']} дней\n"
                f"Устройств: {result['devices']}",
                parse_mode=ParseMode.MARKDOWN,
            )
        except Exception:
            log.exception("SBP succeeded but customer key notification failed (order=%s)", result["order_id"])
        else:
            with db() as c:
                c.execute("UPDATE orders SET delivery_key=NULL WHERE id=?", (result["order_id"],))
    if result.get("status") == "issued" and OWNER_ID and bot_app and bot_app.running:
        try:
            await bot_app.bot.send_message(OWNER_ID, f"💰 Заказ #{result['order_id']} оплачен СБП: {result['rubles']} ₽ и автоматически выдан.")
        except Exception:
            log.exception("Failed to notify owner about SBP fulfillment")
    return {"ok": True, **{k: v for k, v in result.items() if k != "key"}}


@app.get("/happ/{key}", response_class=PlainTextResponse)
def happ_subscription(key: str):
    """Return a base64-encoded HAPP-compatible subscription of configured share links."""
    kh = hash_value(key.strip().upper())
    with db() as c:
        lic = c.execute("SELECT * FROM licenses WHERE key_hash=?", (kh,)).fetchone()
    if not lic or lic["revoked"]:
        raise HTTPException(status_code=403, detail="Invalid or revoked key")
    expiry = parse_expiry(lic["expires"])
    if lic["expires"] and (not expiry or expiry <= utcnow()):
        raise HTTPException(status_code=403, detail="Subscription expired")
    if not HAPP_SERVER_LINKS:
        raise HTTPException(status_code=503, detail="VPN nodes are not configured; set HAPP_SERVER_LINKS_JSON")
    try:
        selected = json.loads(lic["server_ids"] or "[]")
    except (TypeError, json.JSONDecodeError):
        selected = []
    if not selected or "*" in selected:
        selected = list(HAPP_SERVER_LINKS.keys())
    links = []
    for name in selected:
        value = HAPP_SERVER_LINKS.get(name)
        if isinstance(value, str):
            values = [value]
        elif isinstance(value, list):
            values = value
        else:
            continue
        for uri in values:
            if isinstance(uri, str) and uri.strip().startswith(("vless://", "vmess://", "trojan://", "ss://", "hysteria2://")):
                links.append(uri.strip())
    if not links:
        raise HTTPException(status_code=503, detail="No share links configured for this license's servers")
    payload = base64.b64encode("\n".join(links).encode("utf-8")).decode("ascii")
    return PlainTextResponse(payload, media_type="text/plain; charset=utf-8")


@app.get("/")
def root():
    return {"ok": True, "service": "SIX SEVEN VPN API", "version": "3.4.0",
            "telegram_bot": bool(bot_app and bot_app.running), "admin_bot": bool(admin_bot_app and admin_bot_app.running),
            "sbp_configured": bool(YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY),
            "happ_nodes_configured": bool(HAPP_SERVER_LINKS)}

@app.get("/health")
def health():
    return {"ok": True, "service": "sixseven-license", "version": "3.4.0",
            "telegram_bot": bool(bot_app and bot_app.running), "admin_bot": bool(admin_bot_app and admin_bot_app.running),
            "sbp_configured": bool(YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY),
            "happ_nodes_configured": bool(HAPP_SERVER_LINKS)}

@app.post("/request-access")
async def request_access(data: RequestIn):
    """Legacy-compatible endpoint: access is never queued for manual approval.

    If a key is supplied, activate it immediately. If this device already has
    an active license, report active. Otherwise tell the app to submit its key
    to /activate instead of showing a misleading pending-approval state.
    """
    device_id = data.device_id.strip()
    if data.key and data.key.strip():
        return activate_license(data.key, device_id)
    if is_owner_device(device_id):
        return {"ok": True, "status": "active", "plan": "developer", "expires": None,
                "message": "Доступ разработчика активен навсегда"}
    now = utcnow()
    with db() as c:
        rows = c.execute(
            "SELECT l.expires,l.revoked FROM activations a JOIN licenses l ON l.key_hash=a.key_hash "
            "WHERE a.device_id=? ORDER BY a.rowid DESC", (device_id,)
        ).fetchall()
    for row in rows:
        expiry = parse_expiry(row["expires"])
        if not row["revoked"] and (row["expires"] is None or (expiry and expiry > now)):
            return {"ok": True, "status": "active", "plan": "user", "expires": row["expires"],
                    "message": "Доступ уже активен"}
    return {"ok": False, "status": "key_required",
            "message": "Введи ключ, полученный в Telegram-боте. Ручное подтверждение не требуется."}

@app.post("/start-trial")
@app.post("/start_trial")
def start_trial(data: TrialIn):
    if is_owner_device(data.device_id):
        return {"ok": True, "plan": "developer", "expires": None,
                "message": "Доступ разработчика активен навсегда"}
    # Serialize claims to prevent two simultaneous requests from both succeeding.
    device_id = data.device_id.strip()
    if not device_id:
        raise HTTPException(status_code=422, detail="device_id is required")
    started = utcnow()
    expires = started + timedelta(days=7)
    try:
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            existing_claim = c.execute(
                "SELECT expires FROM trial_claims WHERE device_id=?", (device_id,)
            ).fetchone()
            if existing_claim:
                c.rollback()
                raise HTTPException(status_code=409, detail={
                    "message": "Бесплатный пробный период уже использован на этом устройстве",
                    "expires": existing_claim["expires"]
                })
            c.execute(
                "INSERT INTO trial_claims(device_id,started,expires) VALUES(?,?,?)",
                (device_id, started.isoformat(), expires.isoformat())
            )
            c.commit()
    except sqlite3.IntegrityError:
        # A parallel request may have claimed the trial first.
        with db() as c:
            row = c.execute(
                "SELECT expires FROM trial_claims WHERE device_id=?", (device_id,)
            ).fetchone()
        raise HTTPException(status_code=409, detail={
            "message": "Бесплатный пробный период уже использован на этом устройстве",
            "expires": row["expires"] if row else None
        })
    return {"ok": True, "plan": "trial", "started": started.isoformat(),
            "expires": expires.isoformat(), "days": 7,
            "message": "Пробный доступ активирован на 7 дней"}

def activate_license(key: str, device_id: str):
    """Activate a bot-issued license immediately; no owner approval is involved."""
    device_id = device_id.strip()
    if is_owner_device(device_id):
        return {"ok": True, "status": "active", "plan": "developer", "expires": None,
                "max_devices": 999, "message": "Доступ разработчика активен навсегда"}
    kh = hash_value(key.strip().upper())
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        lic = c.execute("SELECT * FROM licenses WHERE key_hash=?", (kh,)).fetchone()
        if not lic or lic["revoked"]:
            c.rollback()
            raise HTTPException(status_code=403, detail="Ключ недействителен или отозван")
        expiry = parse_expiry(lic["expires"])
        if lic["expires"] and (not expiry or expiry <= utcnow()):
            c.rollback()
            raise HTTPException(status_code=403, detail="Срок действия ключа истёк")
        existing = c.execute("SELECT 1 FROM activations WHERE key_hash=? AND device_id=?",
                              (kh, device_id)).fetchone()
        count = c.execute("SELECT COUNT(*) n FROM activations WHERE key_hash=?", (kh,)).fetchone()["n"]
        if not existing and count >= lic["max_devices"]:
            c.rollback()
            raise HTTPException(status_code=403, detail=f"Достигнут лимит устройств: {lic['max_devices']}")
        c.execute("INSERT OR IGNORE INTO activations(key_hash,device_id,created) VALUES(?,?,?)",
                  (kh, device_id, iso_now()))
        c.commit()
    return {"ok": True, "status": "active", "plan": "user", "expires": lic["expires"],
            "max_devices": lic["max_devices"],
            "traffic_gb": lic["traffic_gb"] if "traffic_gb" in lic.keys() else None,
            "unlimited_traffic": bool(lic["unlimited_traffic"]) if "unlimited_traffic" in lic.keys() else False,
            "server_ids": json.loads(lic["server_ids"] or "[]") if "server_ids" in lic.keys() else [],
            "message": "Ключ успешно активирован"}

@app.post("/activate")
def activate(data: ActivateIn):
    return activate_license(data.key, data.device_id)

@app.get("/validate")
@app.post("/validate")
async def validate(request: Request, device_id: Optional[str] = None):
    if not device_id:
        try:
            body = await request.json()
            if isinstance(body, dict): device_id = body.get("device_id")
        except Exception: pass
    if not isinstance(device_id, str) or not device_id.strip():
        raise HTTPException(status_code=422, detail="device_id is required")
    device_id = device_id.strip()
    if is_owner_device(device_id):
        return {"ok": True, "plan": "developer", "expires": None}
    now = utcnow()
    with db() as c:
        rows = c.execute(
            "SELECT l.expires,l.revoked,l.traffic_gb,l.server_ids,l.unlimited_traffic FROM activations a JOIN licenses l ON l.key_hash=a.key_hash WHERE a.device_id=? ORDER BY a.rowid DESC",
            (device_id,)
        ).fetchall()
        for row in rows:
            exp = parse_expiry(row["expires"])
            if not row["revoked"] and (row["expires"] is None or (exp and exp > now)):
                return {"ok": True, "plan": "user", "expires": row["expires"],
                        "traffic_gb": row["traffic_gb"], "unlimited_traffic": bool(row["unlimited_traffic"]),
                        "server_ids": json.loads(row["server_ids"] or "[]")}
        trial = c.execute("SELECT started,expires FROM trial_claims WHERE device_id=?", (device_id,)).fetchone()
    if trial:
        exp = parse_expiry(trial["expires"])
        if exp and exp > now:
            return {"ok": True, "plan": "trial", "started": trial["started"],
                    "expires": trial["expires"], "unlimited_traffic": True,
                    "server_ids": ["*"], "message": "Пробный доступ активен"}
    return {"ok": False, "message": "Нет активной подписки или пробный период закончился"}
