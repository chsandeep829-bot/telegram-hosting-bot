import os
import sys
import subprocess
import threading
import time
import shutil
import zipfile
import tarfile
import sqlite3
import ast
import importlib
import html as html_lib
import logging
import requests
from datetime import datetime

# ============================================================
# ===== ENV CONFIG ============================================
# ============================================================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER_ID = int(os.environ.get("OWNER_ID", "6237093545"))
UPDATES_CHANNEL = os.environ.get("UPDATES_CHANNEL", "")
SUPPORT_CONTACT = os.environ.get("SUPPORT_CONTACT", "@MEGHABHAILODDER")
RENDER_URL = os.environ.get("RENDER_URL", "").strip()
PORT = int(os.environ.get("PORT", "8080"))

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required")

# ============================================================
# ===== AUTO INSTALL ==========================================
# ============================================================
def _install_packages():
    packages = {
        "telebot": "pyTelegramBotAPI",
        "requests": "requests",
        "psutil": "psutil",
        "flask": "flask",
    }
    for module, pip_name in packages.items():
        try:
            importlib.import_module(module)
        except ImportError:
            print(f"📦 Installing {pip_name}...")
            try:
                subprocess.check_call([sys.executable, "-m", "pip", "install", pip_name])
            except Exception as e:
                print(f"❌ Failed {pip_name}: {e}")

_install_packages()

import psutil
import telebot
from telebot.types import (
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton,
)
from flask import Flask, jsonify

# ============================================================
# ===== LOGGING ===============================================
# ============================================================
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# ============================================================
# ===== CONFIG ================================================
# ============================================================
CPU_THRESHOLD = 95.0
MEMORY_THRESHOLD = 95.0
MAX_RUNNING_PROCESSES = 30

DEFAULT_SLOT_MB = 50
DEFAULT_SLOT_FILES = 1

# Simple plan tiers. These are hosting quotas, not payment entitlements.
# Only the owner can assign a paid tier; connect a verified payment provider
# before automating upgrades.
PLAN_CATALOG = {
    "free": {"storage_mb": 50, "files": 1, "label": "Free"},
    "starter": {"storage_mb": 250, "files": 3, "label": "Starter"},
    "pro": {"storage_mb": 1024, "files": 10, "label": "Pro"},
}

MAX_LOG_SIZE_BYTES = 50 * 1024 * 1024
SELF_PING_INTERVAL = 180  # ⭐ প্রতি ৩ মিনিট পর পর নিজেকে পিং করবে

# ============================================================
# ===== PATHS =================================================
# ============================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "siamdata.db")
UPLOADS_DIR = os.path.join(DATA_DIR, "uploads")
LOGS_DIR = os.path.join(DATA_DIR, "logs")
TEMP_DIR = os.path.join(DATA_DIR, "temp")

for d in [DATA_DIR, UPLOADS_DIR, LOGS_DIR, TEMP_DIR]:
    os.makedirs(d, exist_ok=True)

START_TIME = datetime.utcnow()

# ============================================================
# ===== DATABASE ==============================================
# ============================================================
conn = sqlite3.connect(DB_PATH, check_same_thread=False)
conn.row_factory = sqlite3.Row
db_lock = threading.Lock()

STDLIB = set(sys.builtin_module_names) | {
    "os", "sys", "time", "json", "re", "math", "random", "datetime", "collections",
    "itertools", "functools", "threading", "subprocess", "socket", "asyncio",
    "typing", "pathlib", "shutil", "hashlib", "base64", "logging", "argparse",
    "csv", "sqlite3", "urllib", "http", "email", "html", "xml", "io", "glob",
    "tempfile", "traceback", "warnings", "weakref", "zipfile", "tarfile",
    "string", "textwrap", "unicodedata", "uuid", "secrets", "platform",
    "statistics", "decimal", "fractions", "numbers", "cmath", "copy", "pickle",
    "struct", "binascii", "zlib", "gzip", "bz2", "lzma", "codecs", "locale",
    "gettext", "calendar", "zoneinfo", "heapq", "bisect", "array", "queue",
}

PIP_WHITELIST = {
    "requests", "aiohttp", "httpx", "flask", "fastapi", "uvicorn", "django",
    "pyrogram", "telethon", "telebot", "pyTelegramBotAPI", "aiogram",
    "python-dotenv", "dotenv", "pytz", "numpy", "pandas", "pillow", "PIL",
    "beautifulsoup4", "bs4", "lxml", "pyyaml", "yaml", "pydantic", "sqlalchemy",
    "redis", "pymongo", "psutil", "colorama", "rich", "tqdm", "openpyxl",
    "moviepy", "ffmpeg-python", "gTTS", "pydub", "yt-dlp", "pytube",
    "instaloader", "tweepy", "discord.py", "python-telegram-bot",
    "selenium", "playwright", "pyppeteer", "fake-useragent", "python-dateutil",
}

PIP_NAME_MAP = {
    'telebot': 'pyTelegramBotAPI',
    'PIL': 'Pillow',
    'cv2': 'opencv-python',
    'Crypto': 'pycryptodome',
    'bs4': 'beautifulsoup4',
    'yaml': 'pyyaml',
    'dotenv': 'python-dotenv',
}

def init_db():
    with db_lock:
        cur = conn.cursor()
        cur.execute('''CREATE TABLE IF NOT EXISTS files (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT,
            filename TEXT, orig_name TEXT, path TEXT, uploaded_at TEXT,
            file_type TEXT, pid INTEGER, status TEXT DEFAULT 'Stopped')''')
        cur.execute('''CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, file_id INTEGER,
            started_at TEXT, finished_at TEXT, pid INTEGER, log_path TEXT, exit_code INTEGER)''')
        cur.execute('''CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY, username TEXT, joined_at TEXT, last_seen TEXT)''')
        cur.execute('''CREATE TABLE IF NOT EXISTS admins (
            user_id INTEGER PRIMARY KEY, added_at TEXT, added_by INTEGER)''')
        cur.execute('''CREATE TABLE IF NOT EXISTS banned_users (
            user_id INTEGER PRIMARY KEY, banned_at TEXT, banned_by INTEGER)''')
        cur.execute('''CREATE TABLE IF NOT EXISTS bot_settings (
            key TEXT PRIMARY KEY, value TEXT)''')
        cur.execute("""CREATE TABLE IF NOT EXISTS user_plans (
            user_id INTEGER PRIMARY KEY, plan TEXT NOT NULL DEFAULT 'free',
            updated_at TEXT NOT NULL, updated_by INTEGER
        )""")
        cur.execute("INSERT OR IGNORE INTO bot_settings (key, value) VALUES ('locked', '0')")
        conn.commit()

init_db()

# ============================================================
# ===== HELPERS ===============================================
# ============================================================
def format_bytes(b):
    if b < 1024:
        return f"{b} B"
    if b < 1024 * 1024:
        return f"{b/1024:.1f} KB"
    if b < 1024 * 1024 * 1024:
        return f"{b/1024/1024:.2f} MB"
    return f"{b/1024/1024/1024:.2f} GB"

# ============================================================
# ===== ADMIN / BAN / LOCK ====================================
# ============================================================
def is_admin(user_id):
    uid = int(user_id)
    if uid == OWNER_ID:
        return True
    with db_lock:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM admins WHERE user_id=?", (uid,))
        return cur.fetchone() is not None

def add_admin(user_id, added_by):
    uid = int(user_id)
    if uid == OWNER_ID:
        return False, "owner"
    with db_lock:
        cur = conn.cursor()
        cur.execute("INSERT OR IGNORE INTO admins (user_id, added_at, added_by) VALUES (?, ?, ?)",
                    (uid, datetime.utcnow().isoformat(), int(added_by)))
        changed = cur.rowcount > 0
        conn.commit()
    return changed, "added" if changed else "exists"

def remove_admin(user_id):
    uid = int(user_id)
    if uid == OWNER_ID:
        return False, "owner"
    with db_lock:
        cur = conn.cursor()
        cur.execute("DELETE FROM admins WHERE user_id=?", (uid,))
        changed = cur.rowcount > 0
        conn.commit()
    return changed, "removed" if changed else "not_found"

def list_admins():
    with db_lock:
        cur = conn.cursor()
        cur.execute("SELECT user_id, added_at, added_by FROM admins ORDER BY added_at DESC")
        return cur.fetchall()

def is_banned(user_id):
    with db_lock:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM banned_users WHERE user_id=?", (int(user_id),))
        return cur.fetchone() is not None

def ban_user(user_id, banned_by):
    if int(user_id) == OWNER_ID:
        return False
    with db_lock:
        cur = conn.cursor()
        cur.execute("INSERT OR REPLACE INTO banned_users (user_id, banned_at, banned_by) VALUES (?, ?, ?)",
                    (int(user_id), datetime.utcnow().isoformat(), int(banned_by)))
        conn.commit()
    return True

def unban_user(user_id):
    with db_lock:
        cur = conn.cursor()
        cur.execute("DELETE FROM banned_users WHERE user_id=?", (int(user_id),))
        changed = cur.rowcount > 0
        conn.commit()
    return changed

def list_banned_users():
    with db_lock:
        cur = conn.cursor()
        cur.execute("SELECT user_id, banned_at, banned_by FROM banned_users ORDER BY banned_at DESC")
        return cur.fetchall()

def is_bot_locked():
    with db_lock:
        cur = conn.cursor()
        cur.execute("SELECT value FROM bot_settings WHERE key='locked'")
        row = cur.fetchone()
        return bool(row and str(row[0]) == '1')

def set_bot_locked(locked, changed_by):
    with db_lock:
        cur = conn.cursor()
        cur.execute("INSERT OR REPLACE INTO bot_settings (key, value) VALUES ('locked', ?)",
                    ('1' if locked else '0',))
        conn.commit()
    logger.info("Bot %s by %s", "locked" if locked else "unlocked", changed_by)

def admin_panel_kb():
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("🚫 Ban User", callback_data="admin_ban"),
           InlineKeyboardButton("✅ Unban User", callback_data="admin_unban"))
    kb.row(InlineKeyboardButton("➕ Add Admin", callback_data="admin_add"),
           InlineKeyboardButton("➖ Remove Admin", callback_data="admin_remove"))
    kb.row(InlineKeyboardButton("👮 Admin List", callback_data="admin_list"))
    kb.row(InlineKeyboardButton("📋 Banned Users", callback_data="admin_banned_list"))
    kb.row(InlineKeyboardButton("🔒 Lock Bot", callback_data="admin_lock"),
           InlineKeyboardButton("🔓 Unlock Bot", callback_data="admin_unlock"))
    kb.row(InlineKeyboardButton("📦 Set User Slot", callback_data="admin_setslot"))
    return kb

# ============================================================
# ===== CUSTOM SLOT SYSTEM ====================================
# ============================================================
def set_custom_slot(user_id, mb, files):
    with db_lock:
        cur = conn.cursor()
        cur.execute("INSERT OR REPLACE INTO bot_settings (key, value) VALUES (?, ?)",
                    (f"slot_mb_{int(user_id)}", str(int(mb))))
        cur.execute("INSERT OR REPLACE INTO bot_settings (key, value) VALUES (?, ?)",
                    (f"slot_files_{int(user_id)}", str(int(files))))
        conn.commit()

def clear_custom_slot(user_id):
    with db_lock:
        cur = conn.cursor()
        cur.execute("DELETE FROM bot_settings WHERE key=?", (f"slot_mb_{int(user_id)}",))
        cur.execute("DELETE FROM bot_settings WHERE key=?", (f"slot_files_{int(user_id)}",))
        conn.commit()

def get_user_plan(user_id):
    if int(user_id) == OWNER_ID:
        return "owner"
    with db_lock:
        cur = conn.cursor()
        cur.execute("SELECT plan FROM user_plans WHERE user_id=?", (int(user_id),))
        row = cur.fetchone()
    return row[0] if row and row[0] in PLAN_CATALOG else "free"

def set_user_plan(user_id, plan, changed_by):
    plan = str(plan).lower().strip()
    if plan not in PLAN_CATALOG:
        return False
    with db_lock:
        cur = conn.cursor()
        cur.execute("INSERT OR REPLACE INTO user_plans (user_id, plan, updated_at, updated_by) VALUES (?, ?, ?, ?)",
                    (int(user_id), plan, datetime.utcnow().isoformat(), int(changed_by)))
        conn.commit()
    return True

def get_user_slot(user_id):
    uid = int(user_id)
    if uid == OWNER_ID:
        return 0, 0  # unlimited
    # Explicit per-user slot overrides the plan quota.
    with db_lock:
        cur = conn.cursor()
        cur.execute("SELECT value FROM bot_settings WHERE key=?", (f"slot_mb_{uid}",))
        row_mb = cur.fetchone()
        cur.execute("SELECT value FROM bot_settings WHERE key=?", (f"slot_files_{uid}",))
        row_files = cur.fetchone()
    if row_mb is not None:
        try:
            mb = int(row_mb[0])
            files = int(row_files[0]) if row_files else DEFAULT_SLOT_FILES
            return mb * 1024 * 1024, files
        except (TypeError, ValueError):
            logger.warning("Invalid custom slot for user %s", uid)
    plan = PLAN_CATALOG.get(get_user_plan(uid), PLAN_CATALOG["free"])
    return plan["storage_mb"] * 1024 * 1024, plan["files"]

def get_user_storage_used(user_id):
    total = 0
    for f in list_user_files(user_id):
        rec = get_file_record(f["id"])
        if not rec:
            continue
        p = rec["path"]
        try:
            if os.path.isdir(p):
                for root, _, fs in os.walk(p):
                    for name in fs:
                        try: total += os.path.getsize(os.path.join(root, name))
                        except: pass
            elif os.path.exists(p):
                total += os.path.getsize(p)
        except Exception:
            pass
    return total

# ============================================================
# ===== FILE DB HELPERS =======================================
# ============================================================
def add_file_record(user_id, username, filename, orig_name, path, file_type):
    with db_lock:
        cur = conn.cursor()
        cur.execute("INSERT INTO files (user_id, username, filename, orig_name, path, uploaded_at, file_type) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (user_id, username, filename, orig_name, path, datetime.utcnow().isoformat(), file_type))
        conn.commit()
        return cur.lastrowid

def list_user_files(user_id):
    with db_lock:
        cur = conn.cursor()
        cur.execute("SELECT id, filename, orig_name, uploaded_at, file_type, status, pid FROM files WHERE user_id=? ORDER BY id DESC",
                    (user_id,))
        return cur.fetchall()

def get_file_record(file_id):
    with db_lock:
        cur = conn.cursor()
        cur.execute("SELECT * FROM files WHERE id=?", (file_id,))
        return cur.fetchone()

def remove_file_record(file_id):
    with db_lock:
        cur = conn.cursor()
        cur.execute("DELETE FROM files WHERE id=?", (file_id,))
        conn.commit()

def record_run_start(file_id, pid, log_path):
    with db_lock:
        cur = conn.cursor()
        cur.execute("INSERT INTO runs (file_id, started_at, pid, log_path) VALUES (?, ?, ?, ?)",
                    (file_id, datetime.utcnow().isoformat(), pid, log_path))
        conn.commit()
        return cur.lastrowid

def record_run_finish(run_id, exit_code):
    with db_lock:
        cur = conn.cursor()
        cur.execute("UPDATE runs SET finished_at=?, exit_code=? WHERE id=?",
                    (datetime.utcnow().isoformat(), exit_code, run_id))
        conn.commit()

def update_file_status(file_id, pid, status):
    with db_lock:
        cur = conn.cursor()
        cur.execute("UPDATE files SET pid=?, status=? WHERE id=?", (pid, status, file_id))
        conn.commit()

# ============================================================
# ===== PROCESS TRACKING ======================================
# ============================================================
processes = {}
proc_lock = threading.Lock()

def get_system_load():
    try:
        cpu = psutil.cpu_percent(interval=0.1)
        mem = psutil.virtual_memory().percent
        with proc_lock:
            pc = len(processes)
        return float(cpu), float(mem), int(pc)
    except Exception as e:
        logger.error(f"System load: {e}")
        return 0.0, 0.0, 0

def should_stop_due_to_load():
    load, memory, pc = get_system_load()
    if pc >= MAX_RUNNING_PROCESSES:
        return True, f"Too many processes ({pc}/{MAX_RUNNING_PROCESSES})"
    if load >= CPU_THRESHOLD:
        return True, f"High CPU ({load}%)"
    if memory >= MEMORY_THRESHOLD:
        return True, f"High RAM ({memory}%)"
    return False, None

# ============================================================
# ===== FILE TYPE / ARCHIVE ===================================
# ============================================================
def get_file_type(filename):
    if not filename:
        return "unknown"
    name = filename.lower()
    if name.endswith(".py"):
        return "python"
    if name.endswith(".js"):
        return "javascript"
    if name.endswith(".zip"):
        return "zip"
    if any(name.endswith(ext) for ext in [".tar", ".tar.gz", ".tgz"]):
        return "archive"
    return "unknown"

def _is_safe_path(base, target):
    base = os.path.realpath(base)
    target = os.path.realpath(target)
    return target == base or target.startswith(base + os.sep)

def extract_archive(file_path, extract_dir):
    """Extract ZIP/TAR archives after rejecting traversal and special files."""
    MAX_ARCHIVE_FILES = 5000
    MAX_EXTRACTED_BYTES = 250 * 1024 * 1024
    try:
        os.makedirs(extract_dir, exist_ok=True)
        if file_path.lower().endswith(".zip"):
            with zipfile.ZipFile(file_path, "r") as zf:
                infos = zf.infolist()
                if len(infos) > MAX_ARCHIVE_FILES:
                    return False, "Archive contains too many files"
                total = sum(i.file_size for i in infos)
                if total > MAX_EXTRACTED_BYTES:
                    return False, "Archive expands beyond the 250 MB safety limit"
                for info in infos:
                    name = info.filename.replace("\\", "/")
                    if name.startswith("/") or not _is_safe_path(extract_dir, os.path.join(extract_dir, name)):
                        return False, f"Unsafe path: {info.filename}"
                    # ZIP symlinks are represented in the Unix mode bits.
                    mode = (info.external_attr >> 16) & 0xFFFF
                    if (mode & 0o170000) == 0o120000:
                        return False, f"Symbolic links are not allowed: {info.filename}"
                zf.extractall(extract_dir)
        elif file_path.lower().endswith((".tar.gz", ".tgz", ".tar")):
            mode = "r:gz" if file_path.lower().endswith((".tar.gz", ".tgz")) else "r:"
            with tarfile.open(file_path, mode) as tf:
                members = tf.getmembers()
                if len(members) > MAX_ARCHIVE_FILES:
                    return False, "Archive contains too many files"
                total = sum(m.size for m in members if m.isfile())
                if total > MAX_EXTRACTED_BYTES:
                    return False, "Archive expands beyond the 250 MB safety limit"
                for member in members:
                    if member.name.startswith("/") or not _is_safe_path(extract_dir, os.path.join(extract_dir, member.name)):
                        return False, f"Unsafe path: {member.name}"
                    if not (member.isfile() or member.isdir()):
                        return False, f"Special files and links are not allowed: {member.name}"
                tf.extractall(extract_dir, members=[m for m in members if m.isfile() or m.isdir()])
        else:
            return False, "Unsupported archive"
        return True, None
    except Exception as e:
        return False, str(e)

def find_main_file(directory):
    priority = ["main.py", "bot.py", "app.py", "server.py", "index.py", "script.py",
                "main.js", "bot.js", "app.js", "server.js", "index.js", "script.js"]
    for f in priority:
        fp = os.path.join(directory, f)
        if os.path.isfile(fp):
            return fp
    for root, _, files in os.walk(directory):
        for f in priority:
            if f in files:
                return os.path.join(root, f)
    for root, _, files in os.walk(directory):
        for f in files:
            if f.endswith(".py") or f.endswith(".js"):
                return os.path.join(root, f)
    return None

# ============================================================
# ===== PIP HELPERS ===========================================
# ============================================================
def _is_safe_pkg(pkg):
    name = pkg.split('==')[0].split('>=')[0].split('<=')[0].split('~=')[0].split('[')[0].strip()
    return name.lower() in {p.lower() for p in PIP_WHITELIST}

def install_requirements_from_file(req_path, chat_id, fname):
    try:
        if not os.path.exists(req_path):
            return False, "requirements.txt not found"
        with open(req_path) as f:
            reqs = [l.strip() for l in f if l.strip() and not l.startswith('#')]
        if not reqs:
            return True, "No requirements"
        ok, fail, skip = 0, [], []
        for pkg in reqs:
            if not _is_safe_pkg(pkg):
                skip.append(pkg); continue
            try:
                r = subprocess.run([sys.executable, "-m", "pip", "install", pkg],
                                   capture_output=True, text=True, timeout=120)
                if r.returncode == 0: ok += 1
                else: fail.append(pkg)
            except Exception as e:
                fail.append(f"{pkg} ({e})")
        msg = f"Installed {ok}"
        if fail: msg += f", failed {len(fail)}"
        if skip: msg += f", skipped {len(skip)}"
        return len(fail) == 0, msg
    except Exception as e:
        return False, str(e)

def extract_imports(file_path):
    imports = set()
    try:
        with open(file_path, encoding='utf-8') as f:
            content = f.read()
        tree = ast.parse(content)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    imports.add(a.name.split('.')[0])
            elif isinstance(node, ast.ImportFrom):
                if node.module and node.level == 0:
                    imports.add(node.module.split('.')[0])
    except Exception as e:
        logger.error(f"Parse imports: {e}")
    return imports

def install_missing_imports(imports, chat_id, fname):
    missing = []
    for m in imports:
        if m in STDLIB: continue
        try: importlib.import_module(m)
        except ImportError: missing.append(m)
    if not missing:
        return True, "All imports available"
    ok, fail, skip = 0, [], []
    for m in missing:
        pip_name = PIP_NAME_MAP.get(m, m)
        if not _is_safe_pkg(pip_name):
            skip.append(m); continue
        try:
            r = subprocess.run([sys.executable, "-m", "pip", "install", pip_name],
                               capture_output=True, text=True, timeout=120)
            if r.returncode == 0: ok += 1
            else: fail.append(m)
        except Exception as e:
            fail.append(f"{m} ({e})")
    msg = f"Installed {ok}"
    if fail: msg += f", failed {len(fail)}"
    if skip: msg += f", skipped {len(skip)}"
    return len(fail) == 0, msg

# ============================================================
# ===== LOG CLEANUP ===========================================
# ============================================================
def cleanup_old_logs():
    try:
        total, items = 0, []
        for f in os.listdir(LOGS_DIR):
            fp = os.path.join(LOGS_DIR, f)
            if os.path.isfile(fp):
                sz = os.path.getsize(fp)
                items.append((fp, sz, os.path.getmtime(fp)))
                total += sz
        if total > MAX_LOG_SIZE_BYTES:
            items.sort(key=lambda x: x[2])
            for fp, sz, _ in items:
                try:
                    os.remove(fp); total -= sz
                    if total <= MAX_LOG_SIZE_BYTES * 0.8: break
                except Exception: pass
    except Exception as e:
        logger.error(f"Log cleanup: {e}")

# ============================================================
# ===== BOT INIT ==============================================
# ============================================================
bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

def main_menu_kb(user_id=None):
    kb = ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    kb.add(KeyboardButton("📢 Updates Channel"))
    kb.add(KeyboardButton("📤 Upload File"), KeyboardButton("📁 My Files"))
    kb.add(KeyboardButton("⚡ Bot Speed"), KeyboardButton("📊 Statistics"))
    kb.add(KeyboardButton("📞 Contact Owner"))
    # শুধু Owner এবং Admin রা Install Package বাটন দেখতে পাবে
    if user_id and is_admin(user_id):
        kb.add(KeyboardButton("📦 Install Package"))
    return kb

def file_actions_kb(file_id, is_running=False):
    kb = InlineKeyboardMarkup()
    if is_running:
        kb.row(InlineKeyboardButton("🔴 Stop", callback_data=f"stop:{file_id}"),
               InlineKeyboardButton("🔁 Restart", callback_data=f"restart:{file_id}"))
    else:
        kb.row(InlineKeyboardButton("▶️ Start", callback_data=f"start:{file_id}"),
               InlineKeyboardButton("🔁 Restart", callback_data=f"restart:{file_id}"))
    kb.row(InlineKeyboardButton("🗑 Delete", callback_data=f"delete:{file_id}"),
           InlineKeyboardButton("📜 Logs", callback_data=f"logs:{file_id}"))
    kb.row(InlineKeyboardButton("⬅️ Back", callback_data="back_to_files"))
    return kb

# ============================================================
# ===== OWNER SLOT COMMANDS ===================================
# ============================================================
@bot.message_handler(commands=['setslot'])
def setslot_command(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "❌ Owner only."); return
    parts = message.text.split()
    if len(parts) != 4 or not parts[1].isdigit() or not parts[2].isdigit() or not parts[3].isdigit():
        bot.reply_to(message, "📖 Usage: <code>/setslot USER_ID MB FILES</code>")
        return
    target = int(parts[1])
    mb = int(parts[2])
    files = int(parts[3])
    set_custom_slot(target, mb, files)
    mb_text = "♾️ Unlimited" if mb == 0 else f"{mb} MB"
    files_text = "♾️ Unlimited" if files == 0 else f"{files} file(s)"
    bot.reply_to(message, f"✅ Slot set: <code>{target}</code> → {mb_text} / {files_text}")
    try:
        bot.send_message(target, f"🎁 <b>Slot upgraded!</b>\n📦 {mb_text}\n📁 {files_text}")
    except Exception: pass

@bot.message_handler(commands=['resetslot'])
def resetslot_command(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "❌ Owner only."); return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        bot.reply_to(message, "Usage: <code>/resetslot USER_ID</code>"); return
    target = int(parts[1])
    clear_custom_slot(target)
    bot.reply_to(message, f"✅ Reset to default ({DEFAULT_SLOT_MB} MB)")

@bot.message_handler(commands=['checkslot'])
def checkslot_command(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "❌ Owner only."); return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        bot.reply_to(message, "Usage: <code>/checkslot USER_ID</code>"); return
    target = int(parts[1])
    slot_bytes, files = get_user_slot(target)
    used = get_user_storage_used(target)
    mb_text = "♾️ Unlimited" if slot_bytes == 0 else format_bytes(slot_bytes)
    files_text = "♾️ Unlimited" if files == 0 else f"{files}"
    bot.reply_to(message,
        f"📊 <b>Slot info</b> <code>{target}</code>\n\n"
        f"📦 Size: <b>{mb_text}</b>\n📁 Files: <b>{files_text}</b>\n"
        f"💾 Used: <b>{format_bytes(used)}</b>\n📄 Count: <b>{len(list_user_files(target))}</b>")

@bot.message_handler(commands=['getfile'])
def getfile_command(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "❌ Owner only."); return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        bot.reply_to(message, "Usage: <code>/getfile FILE_ID</code>"); return
    rec = get_file_record(int(parts[1]))
    if not rec:
        bot.reply_to(message, "❌ Not found"); return
    path = rec["path"]
    try:
        if os.path.isdir(path):
            zip_path = os.path.join(TEMP_DIR, f"owner_get_{int(parts[1])}.zip")
            with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
                for root, _, fs in os.walk(path):
                    for f in fs:
                        full = os.path.join(root, f)
                        rel = os.path.relpath(full, path)
                        zf.write(full, rel)
            if os.path.getsize(zip_path) <= 50 * 1024 * 1024:
                with open(zip_path, 'rb') as f:
                    bot.send_document(OWNER_ID, f, caption=f"📄 <b>{html_lib.escape(rec['orig_name'])}</b>")
            else:
                bot.reply_to(message, "❌ ZIP > 50 MB.")
            os.remove(zip_path)
        elif os.path.exists(path):
            if os.path.getsize(path) <= 50 * 1024 * 1024:
                with open(path, 'rb') as f:
                    bot.send_document(OWNER_ID, f, caption=f"📄 <b>{html_lib.escape(rec['orig_name'])}</b>")
            else:
                bot.reply_to(message, "❌ File > 50 MB.")
        else:
            bot.reply_to(message, "❌ File not on disk")
    except Exception as e:
        bot.reply_to(message, f"❌ {e}")

# ============================================================
# ===== ADMIN COMMANDS ========================================
# ============================================================
@bot.message_handler(commands=['addadmin'])
def add_admin_command(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "❌ Owner only."); return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        bot.reply_to(message, "Usage: <code>/addadmin USER_ID</code>"); return
    ok, status = add_admin(int(parts[1]), message.from_user.id)
    if status == "owner": bot.reply_to(message, "ℹ️ Owner already admin.")
    elif ok: bot.reply_to(message, f"✅ <code>{parts[1]}</code> added.")
    else: bot.reply_to(message, "ℹ️ Already admin.")

@bot.message_handler(commands=['removeadmin'])
def remove_admin_command(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "❌ Owner only."); return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        bot.reply_to(message, "Usage: <code>/removeadmin USER_ID</code>"); return
    ok, status = remove_admin(int(parts[1]))
    if status == "owner": bot.reply_to(message, "❌ Owner cannot be removed.")
    elif ok: bot.reply_to(message, f"✅ <code>{parts[1]}</code> removed.")
    else: bot.reply_to(message, "ℹ️ Not an admin.")

@bot.message_handler(commands=['admins'])
def admins_command(message):
    if not is_admin(message.from_user.id):
        bot.reply_to(message, "❌ Admin only."); return
    rows = list_admins()
    text = f"👑 <b>Owner</b>\n<code>{OWNER_ID}</code>\n\n👮 <b>Admins</b>\n"
    text += "\n".join(f"• <code>{r['user_id']}</code>" for r in rows) if rows else "No additional admins."
    bot.send_message(message.chat.id, text, reply_markup=admin_panel_kb())

@bot.message_handler(commands=['lockbot'])
def lock_bot_command(message):
    if not is_admin(message.from_user.id):
        bot.reply_to(message, "❌ Admin only."); return
    set_bot_locked(True, message.from_user.id)
    bot.reply_to(message, "🔒 <b>Bot locked.</b>")

@bot.message_handler(commands=['unlockbot'])
def unlock_bot_command(message):
    if not is_admin(message.from_user.id):
        bot.reply_to(message, "❌ Admin only."); return
    set_bot_locked(False, message.from_user.id)
    bot.reply_to(message, "🔓 <b>Bot unlocked.</b>")

@bot.message_handler(commands=['botstatus'])
def bot_status_command(message):
    if not is_admin(message.from_user.id):
        bot.reply_to(message, "❌ Admin only."); return
    status = "🔒 Locked" if is_bot_locked() else "🔓 Unlocked"
    bot.send_message(message.chat.id, f"🤖 <b>Status:</b> {status}", reply_markup=admin_panel_kb())

@bot.message_handler(func=lambda m: bool(m.from_user) and is_banned(m.from_user.id))
def banned_handler(message):
    bot.reply_to(message, "🚫 <b>You are banned.</b>")

@bot.message_handler(func=lambda m: bool(m.from_user) and is_bot_locked() and not is_admin(m.from_user.id))
def locked_handler(message):
    bot.reply_to(message, "🔒 <b>Bot is locked.</b>")

@bot.message_handler(commands=['admin'])
def admin_handler(message):
    if not is_admin(message.from_user.id):
        bot.reply_to(message, "❌ Admin only."); return
    bot.send_message(message.chat.id, "🛠 <b>Admin Panel</b>", reply_markup=admin_panel_kb())

@bot.message_handler(commands=['ban'])
def ban_command(message):
    if not is_admin(message.from_user.id):
        bot.reply_to(message, "❌ Admin only."); return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        bot.reply_to(message, "Usage: <code>/ban USER_ID</code>"); return
    if ban_user(int(parts[1]), message.from_user.id):
        bot.reply_to(message, f"🚫 <code>{parts[1]}</code> banned.")
    else:
        bot.reply_to(message, "❌ Owner cannot be banned.")

@bot.message_handler(commands=['unban'])
def unban_command(message):
    if not is_admin(message.from_user.id):
        bot.reply_to(message, "❌ Admin only."); return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        bot.reply_to(message, "Usage: <code>/unban USER_ID</code>"); return
    if unban_user(int(parts[1])):
        bot.reply_to(message, f"✅ <code>{parts[1]}</code> unbanned.")
    else:
        bot.reply_to(message, "ℹ️ Not banned.")

@bot.message_handler(commands=['banned'])
def banned_list_command(message):
    if not is_admin(message.from_user.id):
        bot.reply_to(message, "❌ Admin only."); return
    rows = list_banned_users()
    if not rows:
        bot.send_message(message.chat.id, "📋 <b>Banned</b>\n\nNone."); return
    text = "📋 <b>Banned Users</b>\n\n" + "\n".join(
        f"🚫 <code>{r['user_id']}</code> — {r['banned_at'][:19]}" for r in rows)
    bot.send_message(message.chat.id, text)

@bot.message_handler(commands=['help'])
def help_handler(message):
    if is_banned(message.from_user.id):
        bot.reply_to(message, "🚫 Banned."); return
    if is_bot_locked() and not is_admin(message.from_user.id):
        bot.reply_to(message, "🔒 Locked."); return
    text = ("📖 <b>Commands</b>\n\n/start /myfiles /profile /plans /stats /ping /id /help")
    if is_admin(message.from_user.id):
        text += ("\n\n🛠 <b>Admin</b>\n/admin /ban /unban /banned "
                 "/addadmin /removeadmin /admins /lockbot /unlockbot /botstatus")
    if message.from_user.id == OWNER_ID:
        text += ("\n\n👑 <b>Owner</b>\n/setslot USER_ID MB FILES\n/resetslot USER_ID\n"
                 "/checkslot USER_ID\n/setplan USER_ID free|starter|pro\n/getfile FILE_ID")
    bot.send_message(message.chat.id, text,
                     reply_markup=admin_panel_kb() if is_admin(message.from_user.id) else main_menu_kb(message.from_user.id))

@bot.message_handler(commands=['myfiles'])
def myfiles_command(message):
    send_files_list(message.chat.id, message.from_user.id)

@bot.message_handler(commands=['plans'])
def plans_command(message):
    current = get_user_plan(message.from_user.id)
    lines = ["💎 <b>Hosting Plans</b>", ""]
    for key, plan in PLAN_CATALOG.items():
        mark = " ✓ current" if current == key else ""
        lines.append(f"<b>{plan['label']}</b>{mark} — {plan['storage_mb']} MB · {plan['files']} file(s)")
    lines += ["", "Plan changes are assigned by the owner. A plan label does not confirm payment."]
    bot.send_message(message.chat.id, "\n".join(lines))

@bot.message_handler(commands=['setplan'])
def setplan_command(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "❌ Owner only."); return
    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit() or parts[2].lower() not in PLAN_CATALOG:
        bot.reply_to(message, "Usage: <code>/setplan USER_ID free|starter|pro</code>"); return
    set_user_plan(int(parts[1]), parts[2].lower(), message.from_user.id)
    bot.reply_to(message, f"✅ Plan set for <code>{parts[1]}</code>: <b>{PLAN_CATALOG[parts[2].lower()]['label']}</b>")
    try:
        plan = PLAN_CATALOG[parts[2].lower()]
        bot.send_message(int(parts[1]), f"💎 Your plan is now <b>{plan['label']}</b>\n📦 {plan['storage_mb']} MB · 📁 {plan['files']} file(s)")
    except Exception:
        pass

@bot.message_handler(commands=['profile'])
def profile_command(message):
    u = message.from_user
    files = list_user_files(u.id)
    role = "👑 Owner" if u.id == OWNER_ID else ("👮 Admin" if is_admin(u.id) else "👤 User")
    plan_key = get_user_plan(u.id)
    plan_name = "Owner" if plan_key == "owner" else PLAN_CATALOG[plan_key]["label"]
    slot_bytes, slot_files = get_user_slot(u.id)
    used = get_user_storage_used(u.id)
    size_txt = "♾️ Unlimited" if slot_bytes == 0 else format_bytes(slot_bytes)
    file_txt = "♾️ Unlimited" if slot_files == 0 else f"{slot_files}"
    if slot_bytes == 0:
        bar = "♾️"
    else:
        pct = min(100, int(used / slot_bytes * 100))
        filled = int(pct / 10)
        bar = "█" * filled + "░" * (10 - filled) + f" {pct}%"
    bot.send_message(message.chat.id,
        f"👤 <b>Profile</b>\n\n"
        f"🆔 <code>{u.id}</code>\n"
        f"✳️ @{html_lib.escape(u.username or 'N/A')}\n"
        f"🎖 {role} · 💎 {plan_name}\n\n"
        f"📦 Slot: <b>{size_txt}</b>\n"
        f"📁 Files: <b>{len(files)}/{file_txt}</b>\n"
        f"💾 Used: <b>{format_bytes(used)}</b>\n"
        f"📊 {bar}")

@bot.message_handler(commands=['stats'])
def stats_command(message):
    stats_handler(message)

@bot.message_handler(commands=['ping'])
def ping_command(message):
    t0 = time.perf_counter()
    msg = bot.send_message(message.chat.id, "🏓...")
    lat = (time.perf_counter() - t0) * 1000
    try:
        bot.edit_message_text(f"🏓 <b>Pong!</b> {lat:.0f} ms", message.chat.id, msg.message_id)
    except Exception:
        bot.send_message(message.chat.id, f"🏓 <b>Pong!</b> {lat:.0f} ms")

@bot.message_handler(commands=['id'])
def id_command(message):
    bot.send_message(message.chat.id, f"🆔 <code>{message.from_user.id}</code>")

@bot.message_handler(commands=['start'])
def start_handler(message):
    u = message.from_user
    with db_lock:
        cur = conn.cursor()
        now = datetime.utcnow().isoformat()
        cur.execute("INSERT INTO users (user_id, username, joined_at, last_seen) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, last_seen=excluded.last_seen",
                    (u.id, u.username or "", now, now))
        conn.commit()
    files = list_user_files(u.id)
    slot_bytes, slot_files = get_user_slot(u.id)
    size_txt = "♾️ Unlimited" if slot_bytes == 0 else format_bytes(slot_bytes)
    file_txt = "♾️" if slot_files == 0 else f"{slot_files}"
    if files:
        f = files[0]
        em = "🟢" if f["status"] == "Running" else "🔴"
        slot_status = (f"📦 Slot: <b>{size_txt}</b>\n"
                       f"📁 {len(files)}/{file_txt} · {em}")
    else:
        slot_status = (f"📦 Slot: <b>{size_txt}</b>\n"
                       f"📁 Files: 0/{file_txt}")
    text = f"""
🔥 <b>24x7 HOSTING BOT</b>

👋 Welcome <b>{html_lib.escape(u.first_name or 'User')}</b>
🆔 <code>{u.id}</code>
✳️ @{u.username or 'N/A'}

{slot_status}

🤖 Host Python & JS · Auto-install · 24/7 · Logs
"""
    try:
        photos = bot.get_user_profile_photos(u.id)
        if photos.total_count > 0:
            bot.send_photo(message.chat.id, photos.photos[0][0].file_id,
                           caption=text, reply_markup=main_menu_kb(u.id))
        else:
            bot.send_message(message.chat.id, text, reply_markup=main_menu_kb(u.id))
    except Exception:
        bot.send_message(message.chat.id, text, reply_markup=main_menu_kb(u.id))

@bot.message_handler(func=lambda m: m.text == "📢 Updates Channel")
def updates_handler(message):
    bot.send_message(message.chat.id, f"📢 t.me/{UPDATES_CHANNEL}")

@bot.message_handler(func=lambda m: m.text == "📞 Contact Owner")
def contact_handler(message):
    bot.send_message(message.chat.id, f"📞 {SUPPORT_CONTACT}")

# ============================================================
# ===== INSTALL PACKAGE FEATURE ===============================
# ============================================================
@bot.message_handler(func=lambda m: m.text == "📦 Install Package")
def install_pkg_handler(message):
    if not is_admin(message.from_user.id):
        return
    msg = bot.send_message(message.chat.id, 
        "📦 <b>Install Package</b>\n\n"
        "প্যাকেজের নাম লিখে পাঠান (যেমন: <code>requests</code> বা <code>pyrogram</code>):")
    bot.register_next_step_handler(msg, process_install_pkg)

def process_install_pkg(message):
    if not message.from_user or not is_admin(message.from_user.id):
        return
    pkg_name = (message.text or "").strip()
    if not pkg_name or not _is_safe_pkg(pkg_name):
        bot.reply_to(message, "❌ Package not on the approved allowlist. Ask the owner to review it first.")
        return

    msg = bot.reply_to(message, f"⏳ <b>{html_lib.escape(pkg_name)}</b> ইনস্টল হচ্ছে, অপেক্ষা করুন...")
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", pkg_name],
            capture_output=True, text=True, timeout=180
        )
        if result.returncode == 0:
            bot.edit_message_text(f"✅ <b>{pkg_name}</b> সফলভাবে ইনস্টল হয়েছে!", message.chat.id, msg.message_id)
        else:
            err = result.stderr[-1000:] if result.stderr else "Unknown error"
            bot.edit_message_text(f"❌ <b>ইনস্টল ব্যর্থ!</b>\n\n<pre>{html_lib.escape(err)}</pre>", message.chat.id, msg.message_id)
    except Exception as e:
        bot.edit_message_text(f"❌ <b>Error:</b> {e}", message.chat.id, msg.message_id)

# ============================================================
# ===== OTHER HANDLERS ========================================
# ============================================================
@bot.message_handler(func=lambda m: m.text == "⚡ Bot Speed")
def speed_handler(message):
    cpu, mem, pc = get_system_load()
    td = datetime.utcnow() - START_TIME
    d = td.days
    rem = td.seconds
    h = rem // 3600
    m = (rem % 3600) // 60
    bot.send_message(message.chat.id,
        f"⚡ <b>System</b>\nCPU {cpu:.1f}%\nRAM {mem:.1f}%\n"
        f"Procs {pc}/{MAX_RUNNING_PROCESSES}\nUptime {d}d {h}h {m}m")

@bot.message_handler(func=lambda m: m.text == "📊 Statistics")
def stats_handler(message):
    with db_lock:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(DISTINCT user_id) FROM files")
        users = cur.fetchone()[0] or 0
        cur.execute("SELECT COUNT(*) FROM files")
        files = cur.fetchone()[0] or 0
        cur.execute("SELECT COUNT(*) FROM files WHERE status='Running'")
        running = cur.fetchone()[0] or 0
    cpu, mem, _ = get_system_load()
    bot.send_message(message.chat.id,
        f"📊 <b>Stats</b>\n👥 Users: {users}\n📁 Files: {files}\n🚀 Running: {running}\n"
        f"⚡ CPU: {cpu:.1f}%\n💾 RAM: {mem:.1f}%")

@bot.message_handler(func=lambda m: m.text == "📁 My Files")
def my_files_handler(message):
    send_files_list(message.chat.id, message.from_user.id)

def send_files_list(chat_id, user_id):
    files = list_user_files(user_id)
    slot_bytes, slot_files = get_user_slot(user_id)
    used = get_user_storage_used(user_id)
    size_txt = "♾️ Unlimited" if slot_bytes == 0 else format_bytes(slot_bytes)
    file_txt = "♾️" if slot_files == 0 else f"{slot_files}"
    if not files:
        bot.send_message(chat_id, f"📁 <b>Your Slot</b>\n\n📦 Size: <b>{size_txt}</b>\n📁 Files: <b>0/{file_txt}</b>\n\n🔓 Empty — ready to upload.")
        return
    kb = InlineKeyboardMarkup()
    for f in files:
        fid, fn, orig, _, ft, st, _ = f
        em = "🟢" if st == "Running" else "🔴"
        kb.add(InlineKeyboardButton(f"{em} {orig} ({ft})", callback_data=f"manage:{fid}"))
    bot.send_message(chat_id, f"📁 <b>Your Files</b>\n\n📦 Used: <b>{format_bytes(used)}</b> / {size_txt}\n📄 Files: <b>{len(files)}</b> / {file_txt}", reply_markup=kb)

@bot.message_handler(func=lambda m: m.text == "📤 Upload File")
def upload_handler(message):
    u = message.from_user
    existing = list_user_files(u.id)
    slot_bytes, slot_files = get_user_slot(u.id)
    size_txt = "♾️ Unlimited" if slot_bytes == 0 else format_bytes(slot_bytes)
    file_txt = "♾️ Unlimited" if slot_files == 0 else f"{slot_files}"
    if slot_files != 0 and len(existing) >= slot_files:
        bot.send_message(message.chat.id, f"❌ <b>Slot full!</b>\n\n📁 {len(existing)}/{slot_files}\n\nDelete a file first.")
        return
    bot.send_message(message.chat.id, f"📤 <b>Upload File</b>\n\n📦 Size: <b>{size_txt}</b>\n📁 Files: <b>{file_txt}</b>\n\nAllowed: .py, .js, .zip")

def get_path_size(path):
    total = 0
    try:
        if os.path.isfile(path):
            return os.path.getsize(path)
        for root, _, names in os.walk(path):
            for name in names:
                fp = os.path.join(root, name)
                try:
                    if os.path.isfile(fp) and not os.path.islink(fp):
                        total += os.path.getsize(fp)
                except OSError:
                    continue
    except OSError:
        pass
    return total

@bot.message_handler(content_types=['document'])
def document_handler(message):
    u = message.from_user
    slot_bytes, slot_files = get_user_slot(u.id)
    existing = list_user_files(u.id)
    incoming = message.document.file_size or 0

    if slot_files != 0 and len(existing) >= slot_files:
        bot.reply_to(message, f"❌ <b>Slot full!</b>\n\n📁 {len(existing)}/{slot_files}\n\n🗑 Delete a file first.")
        return
    if slot_bytes != 0 and incoming > slot_bytes:
        bot.reply_to(message, f"❌ <b>Too big!</b>\n\n📤 {format_bytes(incoming)}\n📦 Slot: {format_bytes(slot_bytes)}")
        return
    if slot_bytes != 0:
        used = get_user_storage_used(u.id)
        if used + incoming > slot_bytes:
            bot.reply_to(message, f"❌ <b>Storage full!</b>\n\n📦 {format_bytes(slot_bytes)}\n📊 {format_bytes(used)}\n🆓 {format_bytes(max(0, slot_bytes - used))}")
            return

    try:
        fi = bot.get_file(message.document.file_id)
        data = bot.download_file(fi.file_path)
    except Exception as e:
        bot.reply_to(message, f"❌ Download: {e}"); return

    supplied_name = message.document.file_name or "upload.bin"
    orig = os.path.basename(supplied_name.replace("\\", "/"))
    orig = "".join(ch for ch in orig if ch.isalnum() or ch in "._- ")[:100].strip(" .") or "upload.bin"
    ftype = get_file_type(orig)
    if ftype not in ("python", "javascript", "zip", "archive"):
        bot.reply_to(message, "❌ Unsupported file. Upload .py, .js, .zip, .tar, .tar.gz or .tgz only.")
        return
    udir = os.path.join(UPLOADS_DIR, str(u.id))
    os.makedirs(udir, exist_ok=True)
    safe = f"{int(time.time())}_{orig}"
    fpath = os.path.join(udir, safe)

    try:
        with open(fpath, 'wb') as f:
            f.write(data)
    except Exception as e:
        bot.reply_to(message, f"❌ Save: {e}"); return

    final_path = fpath
    extracted = None

    if ftype in ["zip", "archive"]:
        try:
            if orig.lower().endswith(".zip"):
                with zipfile.ZipFile(fpath, 'r') as zf:
                    uncompressed = sum(i.file_size for i in zf.infolist())
                    if slot_bytes != 0 and uncompressed > slot_bytes:
                        bot.reply_to(message, f"❌ <b>ZIP too large!</b>\n\n📦 Extract: {format_bytes(uncompressed)}\n📊 Max: {format_bytes(slot_bytes)}")
                        try: os.remove(fpath)
                        except: pass
                        return
        except Exception as e:
            logger.error(f"ZIP check: {e}")

        bot.reply_to(message, "📦 Extracting...")
        extracted = os.path.join(TEMP_DIR, f"ext_{u.id}_{int(time.time())}")
        os.makedirs(extracted, exist_ok=True)
        ok, err = extract_archive(fpath, extracted)
        if not ok:
            bot.reply_to(message, f"❌ {err}")
            try: os.remove(fpath)
            except: pass
            return
        main_file = find_main_file(extracted)
        if not main_file:
            bot.reply_to(message, "❌ No main file.")
            try:
                shutil.rmtree(extracted, ignore_errors=True)
                os.remove(fpath)
            except: pass
            return
        final_path = extracted
        ftype = get_file_type(main_file)
        extracted_size = get_path_size(final_path)
        if slot_bytes != 0 and get_user_storage_used(u.id) + extracted_size > slot_bytes:
            shutil.rmtree(extracted, ignore_errors=True)
            try: os.remove(fpath)
            except OSError: pass
            bot.reply_to(message, "❌ Extracted project exceeds your storage quota.")
            return
        bot.reply_to(message, f"✅ Main: {os.path.basename(main_file)}")

    fid = add_file_record(u.id, u.username, safe, orig, final_path, ftype)

    # Uploaded user files stay in that user's private workspace; no silent owner forwarding.
    # Require an explicit Start action from the file-management screen.
    bot.reply_to(message, f"✅ <b>Uploaded privately.</b>\nFile ID: <code>{fid}</code>\nUse 📁 My Files and tap Start when you are ready to run it.")

# ============================================================
# ===== PROCESS START / STOP ==================================
# ============================================================
def _sanitized_env():
    env = os.environ.copy()
    for k in ["BOT_TOKEN", "OWNER_ID", "RENDER_URL"]:
        env.pop(k, None)
    return env

def start_file_process(file_id, chat_id, requester_id=None):
    rec = get_file_record(file_id)
    if not rec:
        bot.send_message(chat_id, "❌ Not found"); return
    if requester_id is not None and rec["user_id"] != requester_id and not is_admin(requester_id):
        bot.send_message(chat_id, "❌ Access denied"); return
    with proc_lock:
        ex = processes.get(file_id)
        if ex and ex['process'].poll() is None:
            bot.send_message(chat_id, "⚠️ Already running."); return
    stop, reason = should_stop_due_to_load()
    if stop:
        bot.send_message(chat_id, f"⚠️ {reason}"); return
    fpath = rec["path"]
    orig = rec["orig_name"]
    if os.path.isdir(fpath):
        mf = find_main_file(fpath)
        if not mf:
            bot.send_message(chat_id, "❌ No main file"); return
        target = mf
        wdir = os.path.dirname(mf)
    else:
        if not os.path.exists(fpath):
            bot.send_message(chat_id, f"❌ Missing: {fpath}"); return
        target = fpath
        wdir = os.path.dirname(fpath)
    ext = os.path.splitext(target)[1].lower()
    if ext == ".py":
        req = os.path.join(wdir, "requirements.txt")
        if os.path.exists(req):
            bot.send_message(chat_id, "📦 requirements.txt...")
            ok, msg = install_requirements_from_file(req, chat_id, orig)
            bot.send_message(chat_id, f"{'✅' if ok else '⚠️'} {msg}")
        bot.send_message(chat_id, "🔍 imports...")
        imps = extract_imports(target)
        if imps:
            ok, msg = install_missing_imports(imps, chat_id, orig)
            bot.send_message(chat_id, f"📦 {msg}")
    if ext == ".py":
        cmd = [sys.executable, target]
    elif ext == ".js":
        if not shutil.which("node"):
            bot.send_message(chat_id, "❌ Node.js missing"); return
        cmd = ["node", target]
    else:
        bot.send_message(chat_id, f"❌ Unsupported: {ext}"); return
    lname = f"file_{file_id}_{int(time.time())}.log"
    lpath = os.path.join(LOGS_DIR, lname)
    try:
        with open(lpath, 'w') as lf:
            proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT,
                                   cwd=wdir, text=True, env=_sanitized_env(),
                                   start_new_session=True)
        rid = record_run_start(file_id, proc.pid, lpath)
        update_file_status(file_id, proc.pid, "Running")
        with proc_lock:
            processes[file_id] = {'process': proc, 'run_id': rid, 'log_path': lpath}
        bot.send_message(chat_id, f"✅ <b>{html_lib.escape(orig)}</b>\nPID <code>{proc.pid}</code>\nLog <code>{lname}</code>")
        def monitor():
            try: code = proc.wait()
            except Exception: code = -1
            finally:
                update_file_status(file_id, None, "Stopped")
                record_run_finish(rid, code)
                with proc_lock: processes.pop(file_id, None)
                if code != 0:
                    try: bot.send_message(chat_id, f"⚠️ <b>{html_lib.escape(orig)}</b> exit {code}")
                    except: pass
        threading.Thread(target=monitor, daemon=True).start()
    except Exception as e:
        logger.error(f"Start fail: {e}")
        bot.send_message(chat_id, f"❌ {e}")

def stop_file_process(file_id):
    stopped = False
    with proc_lock:
        info = processes.get(file_id)
    if info:
        p = info['process']
        try:
            if p.poll() is None:
                p.terminate()
                try: p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill(); p.wait()
                stopped = True
        except Exception as e:
            logger.error(f"Stop: {e}")
        with proc_lock: processes.pop(file_id, None)
    update_file_status(file_id, None, "Stopped")
    return stopped

def get_file_logs(file_id, lines=50):
    try:
        with proc_lock:
            info = processes.get(file_id)
        if info and os.path.exists(info['log_path']):
            with open(info['log_path']) as f:
                c = f.readlines()
            return ''.join(c[-lines:]) if c else "Empty"
        with db_lock:
            cur = conn.cursor()
            cur.execute("SELECT log_path FROM runs WHERE file_id=? ORDER BY started_at DESC LIMIT 1", (file_id,))
            row = cur.fetchone()
        if row and row[0] and os.path.exists(row[0]):
            with open(row[0]) as f:
                c = f.readlines()
            return ''.join(c[-lines:]) if c else "Empty"
        return "No log"
    except Exception as e:
        return f"Error: {e}"

# ============================================================
# ===== CALLBACK HANDLER ======================================
# ============================================================
@bot.callback_query_handler(func=lambda call: True)
def callback_handler(call):
    data = call.data
    chat_id = call.message.chat.id
    uid = call.from_user.id

    if data == "admin_add":
        if uid != OWNER_ID: bot.answer_callback_query(call.id, "Owner only"); return
        bot.answer_callback_query(call.id)
        msg = bot.send_message(chat_id, "➕ User ID:")
        bot.register_next_step_handler(msg, process_admin_add); return
    if data == "admin_remove":
        if uid != OWNER_ID: bot.answer_callback_query(call.id, "Owner only"); return
        bot.answer_callback_query(call.id)
        msg = bot.send_message(chat_id, "➖ Admin ID:")
        bot.register_next_step_handler(msg, process_admin_remove); return
    if data == "admin_list":
        if not is_admin(uid): bot.answer_callback_query(call.id, "Admin only"); return
        bot.answer_callback_query(call.id)
        rows = list_admins()
        text = f"👑 <code>{OWNER_ID}</code>\n\n👮 Admins:\n"
        text += "\n".join(f"• <code>{r['user_id']}</code>" for r in rows) if rows else "None."
        bot.send_message(chat_id, text, reply_markup=admin_panel_kb()); return
    if data == "admin_ban":
        if not is_admin(uid): bot.answer_callback_query(call.id, "Admin only"); return
        bot.answer_callback_query(call.id)
        msg = bot.send_message(chat_id, "🚫 User ID:")
        bot.register_next_step_handler(msg, process_admin_ban); return
    if data == "admin_unban":
        if not is_admin(uid): bot.answer_callback_query(call.id, "Admin only"); return
        bot.answer_callback_query(call.id)
        msg = bot.send_message(chat_id, "✅ User ID:")
        bot.register_next_step_handler(msg, process_admin_unban); return
    if data == "admin_banned_list":
        if not is_admin(uid): bot.answer_callback_query(call.id, "Admin only"); return
        bot.answer_callback_query(call.id)
        rows = list_banned_users()
        if not rows: bot.send_message(chat_id, "📋 None.", reply_markup=admin_panel_kb())
        else:
            text = "📋 <b>Banned</b>\n\n" + "\n".join(f"🚫 <code>{r['user_id']}</code> — {r['banned_at'][:19]}" for r in rows)
            bot.send_message(chat_id, text, reply_markup=admin_panel_kb())
        return
    if data in ("admin_lock", "admin_unlock"):
        if not is_admin(uid): bot.answer_callback_query(call.id, "Admin only"); return
        locked = data == "admin_lock"
        set_bot_locked(locked, uid)
        bot.answer_callback_query(call.id, "Locked" if locked else "Unlocked")
        bot.send_message(chat_id, f"🤖 {'🔒 Locked' if locked else '🔓 Unlocked'}", reply_markup=admin_panel_kb()); return
    if data == "admin_setslot":
        if uid != OWNER_ID: bot.answer_callback_query(call.id, "Owner only"); return
        bot.answer_callback_query(call.id)
        bot.send_message(chat_id, "📦 <b>Set Slot</b>\n\n<code>/setslot USER_ID MB FILES</code>\n<code>/setslot 123456 500 3</code>\n<code>/setslot 123456 0 0</code> unlimited")
        return
    if data == "back_to_files":
        try: bot.delete_message(chat_id, call.message.message_id)
        except: pass
        send_files_list(chat_id, uid); return

    try:
        if data.startswith("manage:"):
            fid = int(data.split(":")[1])
            show_file_management(chat_id, fid, uid, call.message.message_id)
        elif data.startswith("start:"):
            fid = int(data.split(":")[1])
            bot.answer_callback_query(call.id, "Starting...")
            start_file_process(fid, chat_id, requester_id=uid)
            time.sleep(1)
            show_file_management(chat_id, fid, uid, call.message.message_id)
        elif data.startswith("stop:"):
            fid = int(data.split(":")[1])
            rec = get_file_record(fid)
            if rec and (rec["user_id"] == uid or is_admin(uid)):
                bot.answer_callback_query(call.id, "Stopping...")
                stop_file_process(fid)
                bot.send_message(chat_id, "⏹ Stopped")
                time.sleep(1)
                show_file_management(chat_id, fid, uid, call.message.message_id)
            else: bot.answer_callback_query(call.id, "Denied")
        elif data.startswith("restart:"):
            fid = int(data.split(":")[1])
            rec = get_file_record(fid)
            if rec and (rec["user_id"] == uid or is_admin(uid)):
                bot.answer_callback_query(call.id, "Restarting...")
                stop_file_process(fid)
                time.sleep(2)
                start_file_process(fid, chat_id, requester_id=uid)
                time.sleep(1)
                show_file_management(chat_id, fid, uid, call.message.message_id)
            else: bot.answer_callback_query(call.id, "Denied")
        elif data.startswith("delete:"):
            fid = int(data.split(":")[1])
            rec = get_file_record(fid)
            if not rec or (rec["user_id"] != uid and not is_admin(uid)):
                bot.answer_callback_query(call.id, "Denied"); return
            bot.answer_callback_query(call.id, "Deleting...")
            stop_file_process(fid)
            try:
                if os.path.isdir(rec["path"]): shutil.rmtree(rec["path"], ignore_errors=True)
                elif os.path.exists(rec["path"]): os.remove(rec["path"])
            except Exception as e: logger.error(f"Delete: {e}")
            remove_file_record(fid)
            bot.send_message(chat_id, "🗑 Deleted")
            send_files_list(chat_id, uid)
        elif data.startswith("logs:"):
            fid = int(data.split(":")[1])
            rec = get_file_record(fid)
            if not rec or (rec["user_id"] != uid and not is_admin(uid)):
                bot.answer_callback_query(call.id, "Denied"); return
            bot.answer_callback_query(call.id, "Loading...")
            logs = get_file_logs(fid)
            if len(logs) > 4000: logs = "... (truncated) ...\n" + logs[-4000:]
            bot.send_message(chat_id, f"📄 <b>{html_lib.escape(rec['orig_name'])}</b>\n\n<pre>{html_lib.escape(logs)}</pre>")
    except Exception as e:
        bot.answer_callback_query(call.id, "Error")
        logger.error(f"Callback: {e}")

def process_admin_add(msg):
    if not msg or not msg.from_user or msg.from_user.id != OWNER_ID: return
    v = (msg.text or '').strip()
    if not v.isdigit(): bot.reply_to(msg, "❌ Invalid"); return
    ok, s = add_admin(int(v), msg.from_user.id)
    bot.reply_to(msg, "✅ Added" if ok else f"ℹ️ {s}")

def process_admin_remove(msg):
    if not msg or not msg.from_user or msg.from_user.id != OWNER_ID: return
    v = (msg.text or '').strip()
    if not v.isdigit(): bot.reply_to(msg, "❌ Invalid"); return
    ok, s = remove_admin(int(v))
    bot.reply_to(msg, "✅ Removed" if ok else f"ℹ️ {s}")

def process_admin_ban(msg):
    if not msg or not msg.from_user or not is_admin(msg.from_user.id): return
    v = (msg.text or '').strip()
    if not v.isdigit(): bot.reply_to(msg, "❌ Invalid"); return
    if ban_user(int(v), msg.from_user.id): bot.reply_to(msg, f"🚫 <code>{v}</code> banned.")
    else: bot.reply_to(msg, "❌ Owner cannot be banned.")

def process_admin_unban(msg):
    if not msg or not msg.from_user or not is_admin(msg.from_user.id): return
    v = (msg.text or '').strip()
    if not v.isdigit(): bot.reply_to(msg, "❌ Invalid"); return
    if unban_user(int(v)): bot.reply_to(msg, f"✅ <code>{v}</code> unbanned.")
    else: bot.reply_to(msg, "ℹ️ Not banned.")

def show_file_management(chat_id, file_id, uid, mid=None):
    rec = get_file_record(file_id)
    if not rec:
        bot.send_message(chat_id, "❌ Not found"); return
    if rec["user_id"] != uid and not is_admin(uid):
        bot.send_message(chat_id, "❌ Denied"); return
    with proc_lock:
        running = file_id in processes and processes[file_id]['process'].poll() is None
    st = "🟢 Running" if running else "🔴 Stopped"
    pid = f"\nPID: {rec['pid']}" if rec['pid'] else ""
    text = (f"⚙️ <b>File</b>\n\n📁 {html_lib.escape(rec['orig_name'])}\n"
            f"📊 {rec['file_type']}\n📈 {st}{pid}\n⏰ {rec['uploaded_at'][:16]}")
    kb = file_actions_kb(file_id, running)
    if mid:
        try: bot.edit_message_text(text, chat_id, mid, reply_markup=kb); return
        except: pass
    bot.send_message(chat_id, text, reply_markup=kb)

# ============================================================
# ===== AUTO REFRESH / KEEP-ALIVE =============================
# ============================================================
app = Flask(__name__)

@app.route("/")
def home():
    return f"OK — Hosting Bot alive at {datetime.utcnow().isoformat()}", 200

@app.route("/health")
def health():
    cpu, mem, pc = get_system_load()
    return jsonify({"status": "ok", "uptime": str(datetime.utcnow() - START_TIME), "cpu": cpu, "memory": mem, "processes": pc, "locked": is_bot_locked()}), 200

def _keep_alive_server():
    try:
        logger.info(f"🌐 Flask on port {PORT}")
        app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False, threaded=True)
    except Exception as e:
        logger.error(f"Flask: {e}")

def _self_ping_worker():
    if not RENDER_URL:
        logger.warning("⚠️ RENDER_URL not set — self-ping disabled")
        return
    logger.info(f"🔄 Self-ping every {SELF_PING_INTERVAL}s → {RENDER_URL}")
    time.sleep(30)
    while True:
        try:
            r = requests.get(RENDER_URL, timeout=15)
            logger.info(f"✅ Ping {r.status_code} @ {datetime.utcnow().isoformat()}")
        except Exception as e:
            logger.error(f"❌ Ping failed: {e}")
        time.sleep(SELF_PING_INTERVAL)

def _process_watchdog():
    while True:
        time.sleep(120)
        try:
            with proc_lock:
                dead = [fid for fid, i in processes.items() if i['process'].poll() is not None]
            for fid in dead:
                logger.info(f"🧹 Cleaning zombie {fid}")
                with proc_lock: processes.pop(fid, None)
                update_file_status(fid, None, "Stopped")
            cleanup_old_logs()
        except Exception as e:
            logger.error(f"Watchdog: {e}")

def _heartbeat():
    while True:
        try:
            with db_lock:
                cur = conn.cursor()
                cur.execute("INSERT OR REPLACE INTO bot_settings (key, value) VALUES ('last_heartbeat', ?)", (datetime.utcnow().isoformat(),))
                conn.commit()
        except Exception as e: logger.error(f"Heartbeat: {e}")
        time.sleep(3600)

def start_background_services():
    # Process objects do not survive a service restart; clear stale DB statuses.
    try:
        with db_lock:
            cur = conn.cursor()
            cur.execute("UPDATE files SET pid=NULL, status='Stopped' WHERE status='Running'")
            conn.commit()
    except Exception as e:
        logger.error("Startup reconciliation: %s", e)
    threading.Thread(target=_keep_alive_server, daemon=True, name="Flask").start()
    threading.Thread(target=_self_ping_worker, daemon=True, name="Ping").start()
    threading.Thread(target=_process_watchdog, daemon=True, name="Watchdog").start()
    threading.Thread(target=_heartbeat, daemon=True, name="Heartbeat").start()
    logger.info("✅ Background services started")

# ============================================================
# ===== START BOT =============================================
# ============================================================
def start_bot():
    logger.info("Starting bot polling...")
    while True:
        try:
            bot.infinity_polling(timeout=60, long_polling_timeout=50)
        except Exception as e:
            logger.error(f"Polling: {e}")
            time.sleep(5)

if __name__ == "__main__":
    logger.info("🚀 Starting Hosting Bot...")
    start_background_services()
    start_bot()
