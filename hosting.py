"""Telegram Hosting Manager.

This service stores customer uploads and manages plan quotas. It intentionally
NEVER executes uploaded code. Run customer workloads only in a separate,
properly isolated worker service.
"""
import os
import re
import uuid
import sqlite3
import logging
import threading
from datetime import datetime, timedelta
from pathlib import Path
from html import escape

import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from flask import Flask, jsonify

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER_ID_RAW = os.environ.get("OWNER_ID", "").strip()
PORT = int(os.environ.get("PORT", "8080"))
PAYMENT_INSTRUCTIONS = os.environ.get(
    "PAYMENT_INSTRUCTIONS",
    "Contact the support account for payment instructions."
)
SUPPORT_CONTACT = os.environ.get("SUPPORT_CONTACT", "@MEGHABHAILODDER")
UPDATES_CHANNEL = os.environ.get("UPDATES_CHANNEL", "")
MAX_TELEGRAM_DOWNLOAD = 20 * 1024 * 1024

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required")
if not OWNER_ID_RAW.isdigit():
    raise RuntimeError("OWNER_ID must be your numeric Telegram user ID")
OWNER_ID = int(OWNER_ID_RAW)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
UPLOADS_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "hosting_manager.sqlite3"
DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
logger = logging.getLogger("hosting-manager")
bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
db_lock = threading.RLock()
STARTED_AT = datetime.utcnow()

# Price/duration values are defaults and may be edited before launch.
PLAN_CATALOG = {
    "free": {
        "label": "Free", "price": 0, "duration_minutes": None,
        "storage_mb": 50, "slots": 1
    },
    "trial": {
        "label": "₹1 Trial", "price": 1, "duration_minutes": 10,
        "storage_mb": 100, "slots": 1
    },
    "basic": {
        "label": "Basic", "price": 29, "duration_minutes": 30 * 24 * 60,
        "storage_mb": 250, "slots": 3
    },
    "premium": {
        "label": "Premium", "price": 79, "duration_minutes": 30 * 24 * 60,
        "storage_mb": 1024, "slots": 10
    },
    "pro": {
        "label": "Pro", "price": 149, "duration_minutes": 30 * 24 * 60,
        "storage_mb": 3 * 1024, "slots": 25
    },
    "ultra": {
        "label": "Ultra", "price": 299, "duration_minutes": 30 * 24 * 60,
        "storage_mb": 10 * 1024, "slots": 50
    },
}

# ---------------------------------------------------------------------------
# Database and migrations
# ---------------------------------------------------------------------------
def db_connect():
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db_lock, db_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                joined_at TEXT,
                last_seen TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                filename TEXT NOT NULL,
                orig_name TEXT NOT NULL,
                path TEXT NOT NULL,
                uploaded_at TEXT NOT NULL,
                file_type TEXT,
                pid INTEGER,
                status TEXT DEFAULT 'Stored'
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_plans (
                user_id INTEGER PRIMARY KEY,
                plan TEXT NOT NULL DEFAULT 'free',
                updated_at TEXT NOT NULL,
                updated_by INTEGER,
                expires_at TEXT
            )
        """)
        # Upgrade databases created by earlier versions.
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(user_plans)")
        }
        if "expires_at" not in columns:
            conn.execute("ALTER TABLE user_plans ADD COLUMN expires_at TEXT")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS payment_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                plan TEXT NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                reviewed_at TEXT,
                reviewed_by INTEGER
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_files_user ON files(user_id)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_payments_user_status "
            "ON payment_requests(user_id, status)"
        )


init_db()


def utcnow():
    return datetime.utcnow()


def iso(dt):
    return dt.replace(microsecond=0).isoformat() + "Z"


def parse_utc(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", ""))
    except (TypeError, ValueError):
        return None


def touch_user(user):
    now = iso(utcnow())
    with db_lock, db_connect() as conn:
        conn.execute("""
            INSERT INTO users(user_id, username, joined_at, last_seen)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username, last_seen=excluded.last_seen
        """, (user.id, user.username or "", now, now))


def is_owner(user_id):
    return int(user_id) == OWNER_ID


def get_user_plan(user_id):
    if is_owner(user_id):
        return "ultra", None
    with db_lock, db_connect() as conn:
        row = conn.execute(
            "SELECT plan, expires_at FROM user_plans WHERE user_id=?",
            (int(user_id),)
        ).fetchone()
    if not row or row["plan"] not in PLAN_CATALOG:
        return "free", None
    expires = parse_utc(row["expires_at"])
    if expires and utcnow() >= expires:
        with db_lock, db_connect() as conn:
            conn.execute(
                "UPDATE user_plans SET plan='free', expires_at=NULL, updated_at=? "
                "WHERE user_id=?",
                (iso(utcnow()), int(user_id))
            )
        return "free", None
    return row["plan"], expires


def set_user_plan(user_id, plan, changed_by):
    plan = str(plan).lower().strip()
    if plan not in PLAN_CATALOG:
        return False
    details = PLAN_CATALOG[plan]
    expires = None
    if details["duration_minutes"] is not None:
        expires = iso(utcnow() + timedelta(minutes=details["duration_minutes"]))
    with db_lock, db_connect() as conn:
        conn.execute("""
            INSERT INTO user_plans(user_id, plan, updated_at, updated_by, expires_at)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                plan=excluded.plan, updated_at=excluded.updated_at,
                updated_by=excluded.updated_by, expires_at=excluded.expires_at
        """, (int(user_id), plan, iso(utcnow()), int(changed_by), expires))
    return True


def get_user_files(user_id):
    with db_lock, db_connect() as conn:
        return conn.execute(
            "SELECT id, orig_name, path, uploaded_at, file_type "
            "FROM files WHERE user_id=? ORDER BY id DESC",
            (int(user_id),)
        ).fetchall()


def get_file_record(file_id):
    with db_lock, db_connect() as conn:
        return conn.execute(
            "SELECT * FROM files WHERE id=?", (int(file_id),)
        ).fetchone()


def get_storage_used(user_id):
    total = 0
    for row in get_user_files(user_id):
        try:
            path = Path(row["path"]).resolve()
            if path.is_file() and path.is_relative_to(UPLOADS_DIR.resolve()):
                total += path.stat().st_size
        except (OSError, ValueError):
            logger.warning("Could not measure stored file for user %s", user_id)
    return total


def get_quota(user_id):
    plan, expires = get_user_plan(user_id)
    details = PLAN_CATALOG[plan]
    return (
        details["storage_mb"] * 1024 * 1024,
        details["slots"],
        plan,
        expires,
    )


def format_bytes(value):
    value = float(value)
    if value < 1024:
        return f"{int(value)} B"
    if value < 1024 ** 2:
        return f"{value / 1024:.1f} KB"
    if value < 1024 ** 3:
        return f"{value / (1024 ** 2):.2f} MB"
    return f"{value / (1024 ** 3):.2f} GB"


def safe_display_name(name):
    # Keep a display-only basename; never use it as the physical storage path.
    name = str(name or "upload.bin").replace("\\", "/").split("/")[-1]
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", name).strip(" .")
    return (name[:100] or "upload.bin")


def create_payment_request(user, plan):
    details = PLAN_CATALOG[plan]
    with db_lock, db_connect() as conn:
        cur = conn.execute("""
            INSERT INTO payment_requests(user_id, plan, amount, status, created_at)
            VALUES(?, ?, ?, 'pending', ?)
        """, (user.id, plan, details["price"], iso(utcnow())))
        return cur.lastrowid


def approve_latest_request(user_id, plan, reviewer_id):
    with db_lock, db_connect() as conn:
        row = conn.execute("""
            SELECT id FROM payment_requests
            WHERE user_id=? AND plan=? AND status='pending'
            ORDER BY id DESC LIMIT 1
        """, (int(user_id), plan)).fetchone()
        if row:
            conn.execute("""
                UPDATE payment_requests
                SET status='approved', reviewed_at=?, reviewed_by=?
                WHERE id=?
            """, (iso(utcnow()), int(reviewer_id), row["id"]))


# ---------------------------------------------------------------------------
# User commands
# ---------------------------------------------------------------------------
def main_keyboard():
    kb = InlineKeyboardMarkup()
    kb.row(
        InlineKeyboardButton("💎 Plans", callback_data="show_plans"),
        InlineKeyboardButton("👤 My Plan", callback_data="show_myplan")
    )
    kb.row(
        InlineKeyboardButton("📁 My Files", callback_data="show_files"),
        InlineKeyboardButton("🆘 Help", callback_data="show_help")
    )
    return kb


def plans_text():
    lines = ["<b>💎 Hosting Plans</b>", ""]
    for key, item in PLAN_CATALOG.items():
        duration = (
            "Ongoing" if item["duration_minutes"] is None
            else "10 minutes" if key == "trial"
            else "30 days"
        )
        price = "Free" if item["price"] == 0 else f"₹{item['price']}"
        storage = f"{item['storage_mb']} MB" if item["storage_mb"] < 1024 else f"{item['storage_mb'] // 1024} GB"
        lines.append(
            f"<b>{escape(item['label'])}</b> — {price}\n"
            f"⏳ {duration} · 💾 {storage} · 📂 {item['slots']} project slot(s)"
        )
    lines += ["", "Buy with <code>/buy PLAN</code>."]
    return "\n".join(lines)


def myplan_text(user_id):
    storage_limit, slots, plan, expires = get_quota(user_id)
    used = get_storage_used(user_id)
    files = get_user_files(user_id)
    exp_text = "No expiry" if expires is None else iso(expires)
    return (
        "<b>👤 Your Hosting Account</b>\n\n"
        f"Plan: <b>{escape(PLAN_CATALOG[plan]['label'])}</b>\n"
        f"Expiry: <code>{escape(exp_text)}</code>\n"
        f"Storage: <b>{format_bytes(used)}</b> / {format_bytes(storage_limit)}\n"
        f"Projects/files: <b>{len(files)}</b> / {slots}"
    )


@bot.message_handler(commands=["start"])
def start_command(message):
    touch_user(message.from_user)
    welcome = (
        "<b>🚀 Telegram Hosting Manager</b>\n\n"
        "Store and manage your project files, track your plan and request upgrades.\n"
        "<i>Uploads are stored privately and are not executed by this bot.</i>\n\n"
        f"Support: {escape(SUPPORT_CONTACT)}"
    )
    bot.send_message(message.chat.id, welcome, reply_markup=main_keyboard())


@bot.message_handler(commands=["help"])
def help_command(message):
    touch_user(message.from_user)
    text = (
        "<b>📚 Commands</b>\n"
        "/start — Main menu\n"
        "/id — Your Telegram ID\n"
        "/plans — Available plans\n"
        "/myplan — Plan and quota usage\n"
        "/buy PLAN — Create a payment request\n"
        "/myfiles — List your stored files\n"
        "/deletefile FILE_ID — Delete one of your files\n\n"
        "<b>Owner commands</b>\n"
        "/approve USER_ID PLAN — Approve after independently verifying payment\n"
        "/setplan USER_ID PLAN — Manually assign/reset a plan\n"
        "/stats — User and storage statistics"
    )
    bot.send_message(message.chat.id, text, reply_markup=main_keyboard())


@bot.message_handler(commands=["id"])
def id_command(message):
    touch_user(message.from_user)
    bot.reply_to(message, f"Your Telegram ID: <code>{message.from_user.id}</code>")


@bot.message_handler(commands=["plans"])
def plans_command(message):
    touch_user(message.from_user)
    bot.send_message(message.chat.id, plans_text())


@bot.message_handler(commands=["myplan"])
def myplan_command(message):
    touch_user(message.from_user)
    bot.send_message(message.chat.id, myplan_text(message.from_user.id))


@bot.message_handler(commands=["buy"])
def buy_command(message):
    touch_user(message.from_user)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        bot.reply_to(message, "Usage: <code>/buy PLAN</code>\nExample: <code>/buy trial</code>")
        return
    plan = parts[1].lower().strip()
    if plan not in PLAN_CATALOG or plan == "free":
        bot.reply_to(message, "Choose one: trial, basic, premium, pro, ultra.")
        return
    request_id = create_payment_request(message.from_user, plan)
    amount = PLAN_CATALOG[plan]["price"]
    bot.send_message(
        message.chat.id,
        f"<b>🧾 Payment request #{request_id}</b>\n"
        f"Plan: {escape(PLAN_CATALOG[plan]['label'])}\n"
        f"Amount: <b>₹{amount}</b>\n\n"
        f"{escape(PAYMENT_INSTRUCTIONS)}\n\n"
        "Your plan stays unchanged until the owner independently verifies settlement."
    )
    try:
        bot.send_message(
            OWNER_ID,
            f"<b>New payment request #{request_id}</b>\n"
            f"User: <code>{message.from_user.id}</code> "
            f"(@{escape(message.from_user.username or 'no_username')})\n"
            f"Plan: <b>{escape(plan)}</b> · Amount: ₹{amount}\n"
            f"After checking your payment-provider/bank records, use:\n"
            f"<code>/approve {message.from_user.id} {escape(plan)}</code>"
        )
    except Exception:
        logger.exception("Could not notify owner about payment request")


@bot.message_handler(commands=["myfiles"])
def myfiles_command(message):
    touch_user(message.from_user)
    files = get_user_files(message.from_user.id)
    if not files:
        bot.send_message(message.chat.id, "📁 You have no stored files yet. Send a document to upload.")
        return
    storage_limit, slots, plan, _ = get_quota(message.from_user.id)
    used = get_storage_used(message.from_user.id)
    lines = [
        "<b>📁 Your Stored Files</b>",
        f"Storage: {format_bytes(used)} / {format_bytes(storage_limit)}",
        f"Slots: {len(files)} / {slots}",
        ""
    ]
    for row in files[:50]:
        lines.append(
            f"#{row['id']} · <b>{escape(row['orig_name'])}</b> "
            f"({escape(row['file_type'] or 'file')})"
        )
    lines.append("\nDelete with <code>/deletefile FILE_ID</code>.")
    bot.send_message(message.chat.id, "\n".join(lines))


@bot.message_handler(commands=["deletefile"])
def deletefile_command(message):
    touch_user(message.from_user)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[1].isdigit():
        bot.reply_to(message, "Usage: <code>/deletefile FILE_ID</code>")
        return
    file_id = int(parts[1])
    row = get_file_record(file_id)
    if not row or int(row["user_id"]) != message.from_user.id:
        bot.reply_to(message, "File not found.")
        return
    try:
        path = Path(row["path"]).resolve()
        if path.is_relative_to(UPLOADS_DIR.resolve()) and path.is_file():
            path.unlink()
    except OSError:
        logger.exception("Could not remove stored upload %s", file_id)
        bot.reply_to(message, "Could not delete the stored file. Please contact support.")
        return
    with db_lock, db_connect() as conn:
        conn.execute("DELETE FROM files WHERE id=? AND user_id=?", (file_id, message.from_user.id))
    bot.reply_to(message, f"🗑 File <code>#{file_id}</code> deleted.")


# ---------------------------------------------------------------------------
# Owner commands
# ---------------------------------------------------------------------------
@bot.message_handler(commands=["approve"])
def approve_command(message):
    if not is_owner(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit() or parts[2].lower() not in PLAN_CATALOG or parts[2].lower() == "free":
        bot.reply_to(message, "Usage: <code>/approve USER_ID PLAN</code>")
        return
    user_id, plan = int(parts[1]), parts[2].lower()
    # Manual approval is intentionally gated by the owner verifying the
    # settlement in their bank/payment-provider dashboard first.
    set_user_plan(user_id, plan, message.from_user.id)
    approve_latest_request(user_id, plan, message.from_user.id)
    bot.reply_to(message, f"✅ Activated <b>{escape(plan)}</b> for <code>{user_id}</code>.")
    try:
        bot.send_message(user_id, f"✅ Your <b>{escape(plan.title())}</b> plan is active.\n{myplan_text(user_id)}")
    except Exception:
        logger.info("Could not DM plan activation to user %s", user_id)


@bot.message_handler(commands=["setplan"])
def setplan_command(message):
    if not is_owner(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit() or parts[2].lower() not in PLAN_CATALOG:
        bot.reply_to(message, "Usage: <code>/setplan USER_ID free|trial|basic|premium|pro|ultra</code>")
        return
    user_id, plan = int(parts[1]), parts[2].lower()
    set_user_plan(user_id, plan, message.from_user.id)
    bot.reply_to(message, f"✅ Set <b>{escape(plan)}</b> for <code>{user_id}</code>.")
    try:
        bot.send_message(user_id, f"Your plan was updated.\n{myplan_text(user_id)}")
    except Exception:
        pass


@bot.message_handler(commands=["stats"])
def stats_command(message):
    if not is_owner(message.from_user.id):
        return
    with db_lock, db_connect() as conn:
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        file_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        pending = conn.execute(
            "SELECT COUNT(*) FROM payment_requests WHERE status='pending'"
        ).fetchone()[0]
    total_bytes = 0
    for user_dir in UPLOADS_DIR.iterdir():
        if user_dir.is_dir():
            for path in user_dir.rglob("*"):
                try:
                    if path.is_file() and not path.is_symlink():
                        total_bytes += path.stat().st_size
                except OSError:
                    pass
    bot.reply_to(
        message,
        "<b>📊 Hosting Manager Stats</b>\n"
        f"Users: {users}\nFiles: {file_count}\n"
        f"Pending payment requests: {pending}\n"
        f"Stored data: {format_bytes(total_bytes)}"
    )


# ---------------------------------------------------------------------------
# Private file storage (no execution, no extraction)
# ---------------------------------------------------------------------------
@bot.message_handler(content_types=["document"])
def document_handler(message):
    user = message.from_user
    touch_user(user)
    storage_limit, slot_limit, plan, _ = get_quota(user.id)
    existing = get_user_files(user.id)
    incoming = int(message.document.file_size or 0)

    if slot_limit and len(existing) >= slot_limit:
        bot.reply_to(message, f"❌ Your {escape(plan.title())} plan allows {slot_limit} file/project slot(s).")
        return
    if incoming <= 0 or incoming > MAX_TELEGRAM_DOWNLOAD:
        bot.reply_to(message, "❌ File size is empty or exceeds this bot's Telegram download limit (20 MB).")
        return
    used = get_storage_used(user.id)
    if used + incoming > storage_limit:
        bot.reply_to(
            message,
            f"❌ Storage quota exceeded.\nUsed: {format_bytes(used)}\n"
            f"Limit: {format_bytes(storage_limit)}"
        )
        return

    original_name = safe_display_name(message.document.file_name)
    user_dir = UPLOADS_DIR / str(user.id)
    user_dir.mkdir(parents=True, exist_ok=True)
    stored_name = uuid.uuid4().hex
    stored_path = user_dir / stored_name

    try:
        file_info = bot.get_file(message.document.file_id)
        if file_info.file_size and file_info.file_size > MAX_TELEGRAM_DOWNLOAD:
            bot.reply_to(message, "❌ File exceeds the download limit.")
            return
        data = bot.download_file(file_info.file_path)
        if len(data) > MAX_TELEGRAM_DOWNLOAD:
            bot.reply_to(message, "❌ File exceeds the download limit.")
            return
        if used + len(data) > storage_limit:
            bot.reply_to(message, "❌ Downloaded file exceeds your remaining storage quota.")
            return
        with open(stored_path, "xb") as output:
            output.write(data)
        with db_lock, db_connect() as conn:
            cur = conn.execute("""
                INSERT INTO files(user_id, username, filename, orig_name, path,
                                  uploaded_at, file_type, pid, status)
                VALUES(?, ?, ?, ?, ?, ?, ?, NULL, 'Stored')
            """, (
                user.id, user.username or "", stored_name, original_name,
                str(stored_path), iso(utcnow()), Path(original_name).suffix.lower()
            ))
            file_id = cur.lastrowid
    except Exception:
        try:
            stored_path.unlink(missing_ok=True)
        except OSError:
            pass
        logger.exception("Upload failed for user %s", user.id)
        bot.reply_to(message, "❌ Upload failed. Please try again.")
        return

    bot.reply_to(
        message,
        f"✅ <b>File stored privately.</b>\n"
        f"Name: <b>{escape(original_name)}</b>\n"
        f"File ID: <code>{file_id}</code>\n"
        f"Size: {format_bytes(len(data))}\n\n"
        "This bot stores files only; it does not run uploaded code."
    )


# ---------------------------------------------------------------------------
# Telegram inline menu
# ---------------------------------------------------------------------------
@bot.callback_query_handler(func=lambda call: True)
def callback_handler(call):
    user_id = call.from_user.id
    touch_user(call.from_user)
    try:
        if call.data == "show_plans":
            bot.send_message(call.message.chat.id, plans_text())
        elif call.data == "show_myplan":
            bot.send_message(call.message.chat.id, myplan_text(user_id))
        elif call.data == "show_files":
            bot.send_message(call.message.chat.id, "Use /myfiles to view your stored uploads.")
        elif call.data == "show_help":
            bot.send_message(call.message.chat.id, "Use /help to see all commands.")
        bot.answer_callback_query(call.id)
    except Exception:
        logger.exception("Callback handling failed")
        try:
            bot.answer_callback_query(call.id, "Something went wrong.")
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Health server
# ---------------------------------------------------------------------------
app = Flask(__name__)


@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "service": "Telegram Hosting Manager",
        "status": "ok",
        "mode": "private-file-storage",
        "code_execution": False,
    }), 200


@app.route("/health", methods=["GET"])
def health():
    with db_lock, db_connect() as conn:
        user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        file_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    return jsonify({
        "status": "healthy",
        "uptime_seconds": int((utcnow() - STARTED_AT).total_seconds()),
        "users": user_count,
        "files": file_count,
        "database": "connected",
    }), 200


def run_health_server():
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False, threaded=True)


def main():
    import threading
    threading.Thread(target=run_health_server, daemon=True, name="health-server").start()
    logger.info("Telegram Hosting Manager started; file execution is disabled.")
    bot.infinity_polling(timeout=60, long_polling_timeout=50, skip_pending=True)


if __name__ == "__main__":
    main()
