import os
import re
import uuid
import html
import sqlite3
import logging
from pathlib import Path
from datetime import datetime, timedelta, timezone

import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from flask import Flask, jsonify

# Configuration: set BOT_TOKEN and OWNER_ID as environment variables.
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER_ID = int(os.environ.get("OWNER_ID", "0"))
PORT = int(os.environ.get("PORT", "8080"))
PAYMENT_INSTRUCTIONS = os.environ.get(
    "PAYMENT_INSTRUCTIONS",
    "Contact the bot owner for payment instructions."
)
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is required")
if OWNER_ID <= 0:
    raise RuntimeError("Set OWNER_ID to your Telegram numeric user ID")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR / "data"))
UPLOAD_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "hosting.sqlite3"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
log = logging.getLogger("hosting-bot")

# Limits are storage quotas only. This bot stores uploaded projects; it does
# NOT execute customer code. Run projects only in separately isolated workers.
PLANS = {
    "free":    {"label": "Free",    "price": 0,   "days": None, "minutes": None, "mb": 50,    "projects": 1},
    "trial":   {"label": "Trial",   "price": 1,   "days": None, "minutes": 10,   "mb": 100,   "projects": 1},
    "basic":   {"label": "Basic",   "price": 29,  "days": 30,   "minutes": None, "mb": 250,   "projects": 3},
    "premium": {"label": "Premium", "price": 79,  "days": 30,   "minutes": None, "mb": 1024,  "projects": 10},
    "pro":     {"label": "Pro",     "price": 149, "days": 30,   "minutes": None, "mb": 3072,  "projects": 25},
    "ultra":   {"label": "Ultra",   "price": 299, "days": 30,   "minutes": None, "mb": 10240, "projects": 50},
}

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
app = Flask(__name__)


def now_utc():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat()


def db():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS subscriptions (
            user_id INTEGER PRIMARY KEY,
            plan TEXT NOT NULL DEFAULT 'free',
            expires_at TEXT,
            updated_at TEXT NOT NULL,
            approved_by INTEGER
        );
        CREATE TABLE IF NOT EXISTS files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            original_name TEXT NOT NULL,
            stored_name TEXT NOT NULL UNIQUE,
            size_bytes INTEGER NOT NULL,
            uploaded_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS payment_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            plan TEXT NOT NULL,
            amount INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            reviewed_at TEXT,
            reviewed_by INTEGER
        );
        """)
        con.commit()


def is_admin(user_id):
    return int(user_id) == OWNER_ID


def ensure_user(user):
    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO users(user_id, username, created_at) VALUES(?,?,?)",
            (user.id, user.username or "", iso(now_utc()))
        )
        con.execute(
            "INSERT OR IGNORE INTO subscriptions(user_id, plan, updated_at) VALUES(?,?,?)",
            (user.id, "free", iso(now_utc()))
        )
        con.execute("UPDATE users SET username=? WHERE user_id=?",
                    (user.username or "", user.id))


def subscription(user_id):
    with db() as con:
        row = con.execute(
            "SELECT plan, expires_at FROM subscriptions WHERE user_id=?",
            (int(user_id),)
        ).fetchone()
    if not row:
        return "free", None
    plan = row["plan"]
    expiry = row["expires_at"]
    if plan not in PLANS:
        return "free", None
    if expiry:
        try:
            if datetime.fromisoformat(expiry) <= now_utc():
                with db() as con:
                    con.execute(
                        "UPDATE subscriptions SET plan='free', expires_at=NULL, updated_at=? WHERE user_id=?",
                        (iso(now_utc()), int(user_id))
                    )
                return "free", None
        except ValueError:
            return "free", None
    return plan, expiry


def set_plan(user_id, plan, approved_by):
    if plan not in PLANS:
        raise ValueError("Unknown plan")
    duration = PLANS[plan]["minutes"]
    if duration:
        expiry = iso(now_utc() + timedelta(minutes=duration))
    elif PLANS[plan]["days"]:
        expiry = iso(now_utc() + timedelta(days=PLANS[plan]["days"]))
    else:
        expiry = None
    with db() as con:
        con.execute(
            """INSERT INTO subscriptions(user_id,plan,expires_at,updated_at,approved_by)
               VALUES(?,?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan,
               expires_at=excluded.expires_at, updated_at=excluded.updated_at,
               approved_by=excluded.approved_by""",
            (int(user_id), plan, expiry, iso(now_utc()), int(approved_by))
        )


def file_usage(user_id):
    with db() as con:
        row = con.execute(
            "SELECT COALESCE(SUM(size_bytes),0) AS bytes, COUNT(*) AS count FROM files WHERE user_id=?",
            (int(user_id),)
        ).fetchone()
    return int(row["bytes"]), int(row["count"])


def plan_text(user_id):
    plan, expiry = subscription(user_id)
    p = PLANS[plan]
    used, count = file_usage(user_id)
    exp = f"\nExpires: <code>{html.escape(expiry[:19])} UTC</code>" if expiry else ""
    return (
        f"<b>{p['label']} Plan</b>\n"
        f"Storage: {used / 1024 / 1024:.2f} / {p['mb']} MB\n"
        f"Projects: {count} / {p['projects']}{exp}"
    )


def safe_filename(name):
    name = Path(name or "upload.bin").name
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:100]
    return name or "upload.bin"


def user_files(user_id):
    with db() as con:
        return con.execute(
            "SELECT id, original_name, size_bytes, uploaded_at FROM files WHERE user_id=? ORDER BY id DESC",
            (int(user_id),)
        ).fetchall()


def main_keyboard():
    from telebot.types import ReplyKeyboardMarkup, KeyboardButton
    kb = ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row(KeyboardButton("📦 Plans"), KeyboardButton("👤 My Plan"))
    kb.row(KeyboardButton("📁 My Files"), KeyboardButton("💳 Buy Plan"))
    return kb


@bot.message_handler(commands=["start", "help"])
def start(message):
    ensure_user(message.from_user)
    bot.reply_to(
        message,
        "🚀 <b>Telegram Hosting Manager</b>\n\n"
        "Upload project files for storage and manage your hosting plan.\n"
        "This bot stores files; it does not run uploaded code.\n\n"
        "Commands: /plans /myplan /buy PLAN /myfiles /id",
        reply_markup=main_keyboard()
    )


@bot.message_handler(commands=["id"])
def get_id(message):
    bot.reply_to(message, f"Your Telegram ID: <code>{message.from_user.id}</code>")


@bot.message_handler(commands=["plans"])
def plans(message):
    lines = ["💎 <b>Available plans</b>", ""]
    for key, p in PLANS.items():
        price = "Free" if p["price"] == 0 else f"₹{p['price']}"
        period = "10 minutes" if p["minutes"] else ("30 days" if p["days"] else "ongoing")
        lines.append(
            f"<b>{p['label']}</b> — {price} / {period}\n"
            f"Storage: {p['mb']} MB · Projects: {p['projects']}\n"
        )
    lines.append("Paid plans activate only after the owner verifies payment.")
    bot.reply_to(message, "\n".join(lines))


@bot.message_handler(commands=["myplan"])
def myplan(message):
    ensure_user(message.from_user)
    bot.reply_to(message, plan_text(message.from_user.id))


@bot.message_handler(commands=["buy"])
def buy(message):
    ensure_user(message.from_user)
    parts = (message.text or "").split()
    if len(parts) != 2 or parts[1].lower() not in PLANS or parts[1].lower() == "free":
        bot.reply_to(message, "Usage: /buy trial|basic|premium|pro|ultra")
        return
    key = parts[1].lower()
    p = PLANS[key]
    with db() as con:
        cur = con.execute(
            "INSERT INTO payment_requests(user_id,plan,amount,created_at) VALUES(?,?,?,?)",
            (message.from_user.id, key, p["price"], iso(now_utc()))
        )
        request_id = cur.lastrowid
    bot.reply_to(
        message,
        f"🧾 Request #{request_id} created for <b>{p['label']}</b> (₹{p['price']}).\n\n"
        f"{html.escape(PAYMENT_INSTRUCTIONS)}\n\n"
        "After payment, wait for owner verification. Do not send passwords or banking PINs."
    )
    try:
        bot.send_message(
            OWNER_ID,
            f"New plan request #{request_id}\nUser: <code>{message.from_user.id}</code>\n"
            f"Plan: <b>{key}</b> · Amount: ₹{p['price']}\n"
            f"Review with /approve {message.from_user.id} {key}"
        )
    except Exception:
        log.exception("Could not notify owner about request")


@bot.message_handler(commands=["approve"])
def approve(message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit() or parts[2].lower() not in PLANS:
        bot.reply_to(message, "Usage: /approve USER_ID trial|basic|premium|pro|ultra")
        return
    target, key = int(parts[1]), parts[2].lower()
    if key == "free":
        bot.reply_to(message, "Use /setplan USER_ID free to reset a plan.")
        return
    # Manual approval is intentionally owner-only. Verify the payment in your
    # payment provider/bank dashboard before running this command.
    set_plan(target, key, message.from_user.id)
    with db() as con:
        con.execute(
            """UPDATE payment_requests SET status='approved', reviewed_at=?, reviewed_by=?
               WHERE user_id=? AND plan=? AND status='pending'""",
            (iso(now_utc()), message.from_user.id, target, key)
        )
    bot.reply_to(message, f"✅ Activated {key} for <code>{target}</code>.")
    try:
        bot.send_message(target, f"Your <b>{PLANS[key]['label']}</b> plan is active.\n{plan_text(target)}")
    except Exception:
        pass


@bot.message_handler(commands=["setplan"])
def admin_setplan(message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit() or parts[2].lower() not in PLANS:
        bot.reply_to(message, "Usage: /setplan USER_ID free|trial|basic|premium|pro|ultra")
        return
    set_plan(int(parts[1]), parts[2].lower(), message.from_user.id)
    bot.reply_to(message, f"Updated plan for <code>{parts[1]}</code>.")


@bot.message_handler(commands=["myfiles"])
def myfiles(message):
    ensure_user(message.from_user)
    rows = user_files(message.from_user.id)
    if not rows:
        bot.reply_to(message, "No files uploaded yet.")
        return
    lines = ["📁 <b>Your stored files</b>"]
    for row in rows[:30]:
        lines.append(
            f"#{row['id']} · {html.escape(row['original_name'])} · "
            f"{row['size_bytes'] / 1024:.1f} KB"
        )
    bot.reply_to(message, "\n".join(lines))


@bot.message_handler(commands=["deletefile"])
def delete_file(message):
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        bot.reply_to(message, "Usage: /deletefile FILE_ID")
        return
    file_id = int(parts[1])
    with db() as con:
        row = con.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        if not row or (row["user_id"] != message.from_user.id and not is_admin(message.from_user.id)):
            bot.reply_to(message, "File not found.")
            return
        path = UPLOAD_DIR / row["stored_name"]
        try:
            path.unlink(missing_ok=True)
        except OSError:
            log.exception("Could not delete stored file")
        con.execute("DELETE FROM files WHERE id=?", (file_id,))
    bot.reply_to(message, "🗑 File deleted.")


@bot.message_handler(content_types=["document"])
def receive_document(message):
    ensure_user(message.from_user)
    user_id = message.from_user.id
    plan, _ = subscription(user_id)
    limits = PLANS[plan]
    doc = message.document
    size = int(doc.file_size or 0)
    used, count = file_usage(user_id)
    if count >= limits["projects"]:
        bot.reply_to(message, "Project limit reached. Use /plans to view upgrades.")
        return
    if size <= 0 or used + size > limits["mb"] * 1024 * 1024:
        bot.reply_to(message, "Storage quota exceeded or file is empty.")
        return
    original = safe_filename(doc.file_name or "upload.bin")
    stored = f"{user_id}_{uuid.uuid4().hex}_{original}"
    destination = UPLOAD_DIR / stored
    try:
        info = bot.get_file(doc.file_id)
        data = bot.download_file(info.file_path)
        if len(data) != size:
            log.warning("Telegram file size mismatch for user %s", user_id)
        if used + len(data) > limits["mb"] * 1024 * 1024:
            bot.reply_to(message, "Storage quota exceeded.")
            return
        destination.write_bytes(data)
        with db() as con:
            con.execute(
                "INSERT INTO files(user_id,original_name,stored_name,size_bytes,uploaded_at) VALUES(?,?,?,?,?)",
                (user_id, original, stored, len(data), iso(now_utc()))
            )
        bot.reply_to(message, f"✅ Stored <b>{html.escape(original)}</b>\n{len(data) / 1024:.1f} KB")
    except Exception:
        destination.unlink(missing_ok=True)
        log.exception("Upload failed")
        bot.reply_to(message, "Upload failed. Please try again.")


@bot.message_handler(func=lambda m: m.text in ("📦 Plans", "👤 My Plan", "📁 My Files", "💳 Buy Plan"))
def menu_buttons(message):
    if message.text == "📦 Plans":
        plans(message)
    elif message.text == "👤 My Plan":
        myplan(message)
    elif message.text == "📁 My Files":
        myfiles(message)
    else:
        bot.reply_to(message, "Choose a plan with /buy trial, /buy basic, /buy premium, /buy pro, or /buy ultra.")


@app.get("/")
def home():
    return jsonify({"service": "telegram-hosting-manager", "status": "ok"})


@app.get("/health")
def health():
    return jsonify({"status": "healthy"}), 200


def run_web():
    app.run(host="0.0.0.0", port=PORT, use_reloader=False)


if __name__ == "__main__":
    init_db()
    import threading
    threading.Thread(target=run_web, daemon=True).start()
    log.info("Bot started")
    bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
