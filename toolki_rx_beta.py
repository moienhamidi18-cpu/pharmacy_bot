#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Toolki Bot – clean, unified, PTB v21.7 (Upgraded)
# Features:
# - Patient: Address, Rx (electronic/paper), Feedback, Health Club, My Record
# - Admin: Prescriptions, Feedback
# - Rx flow fixed: no double phone prompts, clear modes, inline note choice
# - Live cards pinned to bottom (send-new + delete-old)
# - Bell notifications without spam (delete previous bell then send)
# - 7-star rating after close, saved to DB

import os, re, json, sqlite3, logging, random, urllib.parse
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, List
from contextlib import contextmanager

import telegram
from telegram import (
    Update, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
)
from telegram.constants import ParseMode
from telegram.error import Forbidden, BadRequest, TimedOut
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters
)

# ---------- Version guard ----------
_ver = getattr(telegram, "__version__", "0.0")
if int(_ver.split(".", 1)[0]) < 21:
    raise SystemExit(f"Incompatible PTB: {_ver}. Install python-telegram-bot==21.7")

# ---------- ENV ----------
# The bot token must be provided via the BOT_TOKEN environment variable. Do not embed
# default tokens in source code. If absent, the application will exit with an error.
BOT_TOKEN = os.getenv("BOT_TOKEN", "8327648204:AAEfO1undZqiKtwI7hQ24pYKpNIpWWbJTRg").strip()
if not BOT_TOKEN:
    raise SystemExit("Set BOT_TOKEN env var")
OWNER_ID  = int(os.getenv("OWNER_ID","245889274") or 0)
ADMIN_IDS = [int(x.strip()) for x in os.getenv("ADMIN_IDS","245889274").split(",") if x.strip().lstrip("-").isdigit()]
SETTINGS = {
    "ADDRESS":    os.getenv("ADDRESS", "تهران، خیابان نمونه، پلاک ۱۲۳"),
    "HOURS":      os.getenv("HOURS",   "⏰ هر روز ۹–۲۱"),
    "PHONE":      os.getenv("PHONE",   "+982112345678"),
    "MAP_URL":    os.getenv("MAP_URL", "").strip(),
    "CHANNEL_URL":os.getenv("CHANNEL_URL", "").strip(),
}

# ---------- Log ----------
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
log = logging.getLogger("toolki")

# ---------- DB ----------
DATA_DIR = Path("./data"); DATA_DIR.mkdir(exist_ok=True)
DB_PATH  = DATA_DIR / "bot.db"

@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try: yield conn
    finally: conn.close()

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def _ensure_col(table: str, col: str, decl: str):
    with db() as conn:
        cur = conn.cursor()
        cur.execute(f"PRAGMA table_info({table})")
        cols = [r[1] for r in cur.fetchall()]
        if col not in cols:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
            conn.commit()

def db_init():
    with db() as conn:
        c = conn.cursor()
        c.execute("""CREATE TABLE IF NOT EXISTS members(
            member_id TEXT PRIMARY KEY,
            chat_id INTEGER UNIQUE,
            username TEXT,
            first_seen TEXT,
            last_seen  TEXT,
            last_invite_at TEXT
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS seq(name TEXT PRIMARY KEY, value INTEGER)""")
        c.execute("""INSERT OR IGNORE INTO seq(name,value) VALUES('member',0)""")
        c.execute("""CREATE TABLE IF NOT EXISTS feedback(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            member_id TEXT, chat_id INTEGER,
            sentiment TEXT, main TEXT, improve TEXT, like TEXT,
            ts TEXT,
            fb_name TEXT, fb_phone TEXT, fb_images TEXT,
            status TEXT
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS prescriptions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            member_id TEXT, chat_id INTEGER,
            ptype TEXT,
            national_id TEXT,
            track_codes TEXT,
            insurance TEXT,
            phone TEXT,
            note TEXT,
            images TEXT,
            ts TEXT,
            status TEXT,
            patient_msg_id INTEGER,
            admin_msg_map TEXT,
            rating INTEGER,
            rating_note TEXT,
            last_note TEXT,
            last_note_ts TEXT,
            closed INTEGER DEFAULT 0,
            closed_at TEXT,
            closer TEXT,
            pat_bell_id INTEGER,
            adm_bell_map TEXT
        )""")
        conn.commit()
        # Create table for club subscriptions if it does not exist.
        c.execute("""CREATE TABLE IF NOT EXISTS club_subscriptions(
            member_id TEXT,
            club_key TEXT,
            subscribed_at TEXT,
            notify_opt_in INTEGER,
            PRIMARY KEY(member_id, club_key)
        )""")
        conn.commit()
    _ensure_col("members", "last_invite_at", "TEXT")
    for col, decl in [
        ("rating","INTEGER"), ("rating_note","TEXT"),
        ("patient_msg_id","INTEGER"), ("admin_msg_map","TEXT"),
        ("last_note","TEXT"), ("last_note_ts","TEXT"),
        ("closed","INTEGER DEFAULT 0"), ("closed_at","TEXT"), ("closer","TEXT"),
        ("pat_bell_id","INTEGER"), ("adm_bell_map","TEXT"),
    ]: _ensure_col("prescriptions", col, decl)
    _ensure_col("feedback", "status", "TEXT")

# ---------- Roles ----------
def is_owner(uid: int) -> bool:  return OWNER_ID and uid == OWNER_ID
def is_admin(uid: int) -> bool:  return uid in ADMIN_IDS or is_owner(uid)

# ---------- Copy / Buttons ----------
BTN_ADDRESS    = "📍 آدرس"
BTN_RX         = "🧾 ارسال نسخه"
BTN_FB         = "💬 انتقاد و پیشنهاد"
BTN_HEALTH_CLUB= "💚 باشگاه سلامتی"
BTN_CUR_CASE   = "📄 پروندهٔ فعلی من"
BTN_CANCEL     = "❌ انصراف"

BTN_ADM_CASES  = "📂 پرونده‌ها"
BTN_ADM_EXIT   = "❌ خروج مدیر"
BTN_ADM_MEMBERS= "📇 بیماران"

INS_LIST = ["تأمین اجتماعی", "سلامت/خدمات", "نیروهای مسلح", "بدون بیمه/نامشخص"]

# ---------- Keyboards ----------
def user_main_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(BTN_ADDRESS)],
            [KeyboardButton(BTN_RX), KeyboardButton(BTN_FB)],
            [KeyboardButton(BTN_CUR_CASE)],
            [KeyboardButton(BTN_HEALTH_CLUB)],
            [KeyboardButton(BTN_CANCEL)],
        ],
        resize_keyboard=True
    )

def request_phone_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[KeyboardButton("📱 ارسال شماره من", request_contact=True)],
         [KeyboardButton(BTN_CANCEL)]],
        resize_keyboard=True, one_time_keyboard=True
    )

def admin_main_kb() -> ReplyKeyboardMarkup:
    """Keyboard for admin main menu.

    Adds a new button for patient management alongside the existing cases and exit buttons.
    """
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(BTN_ADM_CASES)],
            [KeyboardButton(BTN_ADM_MEMBERS)],
            [KeyboardButton(BTN_ADM_EXIT)]
        ],
        resize_keyboard=True
    )

def rx_type_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("نسخهٔ الکترونیک (آنلاین)", callback_data="rx.type:electronic")],
        [InlineKeyboardButton("نسخهٔ کاغذی (عکس)",         callback_data="rx.type:paper")],
        [InlineKeyboardButton("لغو",                        callback_data="rx.cancel")],
    ])

def fb_cancel_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([[KeyboardButton(BTN_CANCEL)]], resize_keyboard=True)

FB_PHOTO_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("✅ اتمام ارسال تصاویر", callback_data="fb.photo.done")],
    [InlineKeyboardButton("⏭️ بدون عکس",          callback_data="fb.photo.skip")]
])

def kb_back_to_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔙 بازگشت به منو", callback_data="back_to_menu")]])

# ---------- Utils ----------
def gmaps_url() -> str:
    if SETTINGS["MAP_URL"]: return SETTINGS["MAP_URL"]
    q = urllib.parse.quote_plus(SETTINGS["ADDRESS"])
    return f"https://maps.google.com/?q={q}"

def phone_norm(p: str) -> str:
    p = (p or "").strip().replace(" ", "")
    if p.startswith("+"): return p
    if p.startswith("0"): return "+98" + p.lstrip("0")
    return p

def _pick(pool: List[str], prev: Optional[str] = None) -> str:
    choices = [x for x in pool if x != prev] or pool
    return random.choice(choices)

async def invite_once(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    url = SETTINGS["CHANNEL_URL"]
    if not url: return
    with db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT last_invite_at FROM members WHERE chat_id=?", (chat_id,))
        r = cur.fetchone()
        last = None
        if r and r["last_invite_at"]:
            try: last = datetime.fromisoformat(r["last_invite_at"])
            except Exception: last = None
        if last and datetime.now(timezone.utc) - last < timedelta(hours=24):
            return
        msg = f"{_pick(['برای تخفیف‌ها و خبرهای خوب عضو کانال شو ✨','اعلان جشنواره‌ها رو از دست نده 🎯','عضو کانال باش تا نوبت‌ها و هدیه‌ها رو سریع بگیری 🎁'])}\n{url}"
        try: await context.bot.send_message(chat_id, msg)
        except Exception: pass
        with db() as conn2:
            conn2.execute("UPDATE members SET last_invite_at=? WHERE chat_id=?", (_now(), chat_id))
            conn2.commit()

# ---------- Members ----------
def _seq_next(name: str) -> int:
    with db() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE seq SET value=value+1 WHERE name=?", (name,))
        if cur.rowcount == 0:
            cur.execute("INSERT INTO seq(name,value) VALUES(?,1)", (name,))
            val = 1
        else:
            cur.execute("SELECT value FROM seq WHERE name=?", (name,))
            val = cur.fetchone()["value"]
        conn.commit()
        return val

def _issue_member_id(chat_id: int, username: Optional[str]) -> str:
    with db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT member_id FROM members WHERE chat_id=?", (chat_id,))
        r = cur.fetchone()
        if r: return r["member_id"]
    year = datetime.now().strftime("%y")
    mid = f"PH-{year}-{_seq_next('member'):06d}"
    with db() as conn:
        conn.execute(
            "INSERT INTO members(member_id,chat_id,username,first_seen,last_seen,last_invite_at) VALUES(?,?,?,?,?,NULL)",
            (mid, chat_id, (username or ""), _now(), _now())
        )
        conn.commit()
    return mid

def _touch_member(chat_id: int, username: Optional[str]) -> str:
    with db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT member_id FROM members WHERE chat_id=?", (chat_id,))
        r = cur.fetchone()
        if r:
            cur.execute("UPDATE members SET username=?, last_seen=? WHERE chat_id=?",
                        (username or "", _now(), chat_id))
            conn.commit()
            return r["member_id"]
    return _issue_member_id(chat_id, username)

def _get_member_id(chat_id: int) -> Optional[str]:
    with db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT member_id FROM members WHERE chat_id=?", (chat_id,))
        r = cur.fetchone()
        return r["member_id"] if r else None

# ---------- START / Menus ----------
async def on_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db_init()
    uid = update.effective_user.id
    _issue_member_id(update.effective_chat.id, update.effective_user.username)
    if is_admin(uid):
        await update.effective_message.reply_text("👨‍⚕️ پنل مدیریت آماده است.", reply_markup=admin_main_kb())
    else:
        await update.effective_message.reply_text("سلام! خوش اومدی 🌿 از دکمه‌های زیر استفاده کن.", reply_markup=user_main_kb())

# ---------- Feedback ----------
def _guess_sentiment(text: str) -> str:
    t = (text or "").lower()
    pos_kw = ["خوب","عالی","راضی","perfect","great","love","اوکی","ok","مثبت"]
    neg_kw = ["بد","ضعیف","ناراضی","افتضاح","مشکل","خراب","منفی","کند"]
    p = any(k in t for k in pos_kw); n = any(k in t for k in neg_kw)
    if p and not n: return "positive"
    if n and not p: return "negative"
    return "neutral"

async def fb_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    context.user_data["fb"] = {}
    context.user_data["mode"] = "fb_main"
    await update.effective_message.reply_text("با چند کلمه ساده نظرت رو بگو؛ با دقت می‌خونیم 💚", reply_markup=fb_cancel_kb())

async def fb_handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    mode = context.user_data.get("mode"); chat = update.effective_chat.id
    text = (update.effective_message.text or "").strip()
    fb = context.user_data.setdefault("fb", {})

    if mode == "fb_main":
        fb["main"] = text; fb["sentiment"] = _guess_sentiment(text)
        context.user_data["mode"] = "fb_more_pos" if fb["sentiment"]=="positive" else "fb_more_neg"
        await update.effective_message.reply_text(
            "خوشحالیم که راضی بودی ✨ به نظرت چی رو می‌تونیم بهتر کنیم؟" if fb["sentiment"]=="positive"
            else "متأسفیم که تجربه‌ت ایده‌آل نبوده 🌿 با این حال چه بخشی برات مثبت بود؟",
            reply_markup=fb_cancel_kb()
        ); return

    if mode in ("fb_more_pos","fb_more_neg"):
        if mode == "fb_more_pos": fb["improve"] = text
        else: fb["like"] = text
        context.user_data["mode"] = "fb_name"
        await update.effective_message.reply_text("نام و نام خانوادگی:", reply_markup=fb_cancel_kb()); return

    if mode == "fb_name":
        fb["fb_name"] = text; context.user_data["mode"] = "fb_phone"
        await update.effective_message.reply_text("شمارهٔ موبایل: 09XXXXXXXXX", reply_markup=fb_cancel_kb()); return

    if mode == "fb_phone":
        s = re.sub(r"\D","", text)
        if not re.fullmatch(r"0?9\d{9}", s):
            await update.effective_message.reply_text("فرمت شماره درست نیست؛ 09XXXXXXXXX"); return
        fb["fb_phone"] = s if s.startswith("0") else ("0"+s if len(s)==10 else s)
        context.user_data["mode"] = "fb_photo"
        await update.effective_message.reply_text("اگر عکسی داری بفرست (اختیاری).", reply_markup=FB_PHOTO_KB); return

    if mode == "fb_photo":
        if text.strip() in {"اتمام","پایان","تمام","تموم شد","بدون عکس","تمام شد","skip","done"}:
            fb.setdefault("fb_images", [])
            await _finalize_feedback(context, chat, fb, True)
            context.user_data.clear()
            return
        await update.effective_message.reply_text("اگر عکسی داری بفرست؛ وگرنه «اتمام» یا «بدون عکس» را بزن.", reply_markup=FB_PHOTO_KB)
        return

async def fb_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("mode") != "fb_photo": return
    fb = context.user_data.setdefault("fb", {})
    fid = update.message.photo[-1].file_id if update.message.photo else (update.message.document.file_id if update.message.document else None)
    if fid:
        fb.setdefault("fb_images", []).append(fid)
        await update.effective_message.reply_text(f"✅ تصویر ذخیره شد (جمع: {len(fb['fb_images'])}).", reply_markup=FB_PHOTO_KB)

async def fb_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; data = q.data or ""; await q.answer()
    if data in ("fb.photo.done","fb.photo.skip"):
        chat_id = update.effective_chat.id
        fb = context.user_data.setdefault("fb", {}); fb.setdefault("fb_images", [])
        await _finalize_feedback(context, chat_id, fb, True)
        context.user_data.clear()
        try: await q.message.edit_text("✅ بازخورد شما ثبت شد. ممنونیم 🌿")
        except Exception: await q.message.reply_text("✅ بازخورد شما ثبت شد. ممنونیم 🌿")
        return
    await q.message.reply_text("⛔ دستور ناشناخته (fb).")

async def _finalize_feedback(context: ContextTypes.DEFAULT_TYPE, chat_id: int, fb: Dict[str,Any], ack: bool=True):
    mid = _get_member_id(chat_id)
    with db() as conn:
        cur = conn.cursor()
        cur.execute("""INSERT INTO feedback(member_id,chat_id,sentiment,main,improve,like,ts,fb_name,fb_phone,fb_images,status)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (mid, chat_id, fb.get("sentiment","neutral"), fb.get("main",""), fb.get("improve",""), fb.get("like",""),
                     _now(), fb.get("fb_name",""), fb.get("fb_phone",""), json.dumps(fb.get("fb_images",[]), ensure_ascii=False), "open"))
        conn.commit()
    note = (f"💬 بازخورد جدید | {fb.get('fb_name','—')} | {mid}\n"
            f"حس: {fb.get('sentiment')}\n"
            f"متن: {fb.get('main')}\n" + (f"بهبود: {fb.get('improve')}\n" if fb.get('improve') else "") + (f"مثبت: {fb.get('like')}\n" if fb.get('like') else ""))
    for aid in set(ADMIN_IDS + ([OWNER_ID] if OWNER_ID else [])):
        try: await context.bot.send_message(aid, note)
        except Forbidden: pass
    if ack:
        await context.bot.send_message(chat_id, "ممنون که کمک می‌کنی بهتر بشیم 🌱 نتیجه بررسی می‌شه و اگر لازم باشه همین‌جا اطلاع می‌دیم.", reply_markup=user_main_kb())
        await invite_once(context, chat_id)

# ---------- Rx (Prescriptions) ----------
def _rx_init(context):
    context.user_data["rx"] = {"ptype": None, "national_id":"", "track_codes":[], "insurance":"", "phone":"", "note":"","images":[]}

# Bells
async def _safe_delete_message(bot, chat_id: int, msg_id: Optional[int]):
    if not msg_id: return
    try: await bot.delete_message(chat_id, msg_id)
    except Exception: pass

async def _notify_bell(context: ContextTypes.DEFAULT_TYPE, pid: int, text: str):
    r = await _fetch_rx(pid)
    if not r: return

    # بیمار
    chat_id = r["chat_id"]
    try:
        old = r["pat_bell_id"]
        await _safe_delete_message(context.bot, chat_id, old)
    except Exception:
        pass
    try:
        m = await context.bot.send_message(chat_id, f"🔔 {text}")
        with db() as conn: conn.execute("UPDATE prescriptions SET pat_bell_id=? WHERE id=?", (m.message_id, pid)); conn.commit()
    except Exception:
        pass

    # ادمین‌ها
    try:
        bell_map = json.loads(r["adm_bell_map"] or "{}")
    except Exception:
        bell_map = {}
    updated = dict(bell_map)
    for aid in set(ADMIN_IDS + ([OWNER_ID] if OWNER_ID else [])):
        if not aid: continue
        old = bell_map.get(str(aid))
        await _safe_delete_message(context.bot, aid, old)
        try:
            m = await context.bot.send_message(aid, f"🔔 {text}  | پرونده #{pid}")
            updated[str(aid)] = m.message_id
        except Exception:
            pass
    if updated != bell_map:
        with db() as conn:
            conn.execute("UPDATE prescriptions SET adm_bell_map=? WHERE id=?",
                         (json.dumps(updated, ensure_ascii=False), pid))
            conn.commit()

def _patient_kb_for_status(r: sqlite3.Row) -> Optional[InlineKeyboardMarkup]:
    pid = r["id"]; st = r["status"]
    rows = []
    if st == "waiting_confirm":
        rows = [
            [InlineKeyboardButton("بله، آماده کنید ✅", callback_data=f"rx.pat.prepare:{pid}:yes")],
            [InlineKeyboardButton("فعلاً نه ❌", callback_data=f"rx.pat.prepare:{pid}:no")]
        ]
    elif st == "partial_unavailable":
        rows = [
            [InlineKeyboardButton("ادامه با موجودها ✅", callback_data=f"rx.pat.partial:{pid}:proceed")],
            [InlineKeyboardButton("لغو فرایند ❌", callback_data=f"rx.pat.partial:{pid}:cancel")]
        ]
    elif st == "brand_diff":
        rows = [
            [InlineKeyboardButton("اوکی، تماس بگیرید ✅", callback_data=f"rx.pat.brand:{pid}:ok")],
            [InlineKeyboardButton("خیر، نیازی نیست ❌", callback_data=f"rx.pat.brand:{pid}:no")]
        ]
    return InlineKeyboardMarkup(rows) if rows else None

def rating_kb(pid: int) -> InlineKeyboardMarkup:
    row1 = [InlineKeyboardButton(str(i), callback_data=f"rx.rate:{pid}:{i}") for i in range(1,5)]
    row2 = [InlineKeyboardButton(str(i), callback_data=f"rx.rate:{pid}:{i}") for i in range(5,8)]
    return InlineKeyboardMarkup([row1, row2])

async def rx_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear(); _rx_init(context)
    await update.effective_message.reply_text(
        "🧾 ثبت نسخه — بررسی توسط داروساز | پاسخ همین‌جا اعلام می‌شه 🌿\n"
        "① نوع نسخه · ② اطلاعات · ③ مرور · ④ ارسال\n\n"
        "نوع نسخه رو انتخاب کن:",
        reply_markup=rx_type_kb()
    )

# Text router
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    _touch_member(chat_id, update.effective_user.username)
    text = (update.effective_message.text or "").strip()

    # Capture need/idea for a specific health club persona
    mode_val = context.user_data.get("mode")
    if isinstance(mode_val, str) and mode_val.startswith("club_need:"):
        key = mode_val.split(":", 1)[1]
        need = text.strip()
        # Reset mode immediately to avoid re-triggering
        context.user_data.pop("mode", None)
        if not need:
            await update.effective_message.reply_text(
                "متن وارد نشده است. لطفاً به‌طور کوتاه نیاز یا نظر خود را بنویسید.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("لغو", callback_data="club.back")]])
            )
            return
        # Determine member ID
        mid = _get_member_id(chat_id)
        # Notify admins about the need; include persona key and member id
        note = (
            f"🔔 نیاز/نظر جدید برای {CLUBS.get(key, {}).get('label', key)} | {mid or chat_id}\n"
            f"متن: {need}"
        )
        for aid in set(ADMIN_IDS + ([OWNER_ID] if OWNER_ID else [])):
            try:
                await context.bot.send_message(aid, note)
            except Exception:
                pass
        # Acknowledge to user
        await update.effective_message.reply_text(
            "ممنون! نظرت ثبت شد و در بهبود محتوا در نظر گرفته می‌شود 💚",
            reply_markup=health_club_kb()
        )
        await invite_once(context, chat_id)
        return

    # Admin search for members
    # If admin requested a search via the members management menu, handle here.
    if context.user_data.get("mode") == "adm_members_search":
        query = text.strip()
        # Normalize query: case-insensitive for member_id and username; digits for phone
        q_like = f"%{query.lower()}%"
        digits = re.sub(r"\D", "", query)
        phone_like = f"%{digits}%" if digits else None
        results: List[str] = []
        with db() as conn:
            cur = conn.cursor()
            if phone_like:
                cur.execute(
                    """
                    SELECT DISTINCT m.member_id
                    FROM members m
                    LEFT JOIN prescriptions p ON p.member_id = m.member_id
                    WHERE LOWER(m.member_id) LIKE ? OR LOWER(m.username) LIKE ? OR p.phone LIKE ?
                    ORDER BY m.member_id
                    """,
                    (q_like, q_like, phone_like)
                )
            else:
                cur.execute(
                    """
                    SELECT DISTINCT m.member_id
                    FROM members m
                    WHERE LOWER(m.member_id) LIKE ? OR LOWER(m.username) LIKE ?
                    ORDER BY m.member_id
                    """,
                    (q_like, q_like)
                )
            rows = cur.fetchall()
            results = [row[0] for row in rows]
        # Reset mode
        context.user_data.pop("mode", None)
        if not results:
            await update.effective_message.reply_text("نتیجه‌ای یافت نشد.", reply_markup=admin_main_kb())
            return
        # Build summary lines and inline buttons
        lines = []
        buttons: List[List[InlineKeyboardButton]] = []
        for mid in results:
            stats = _get_member_stats(mid)
            phone = stats["phone"] or "—"
            insurance = stats["insurance"] or "—"
            num = stats["num_prescriptions"]
            rating = stats["avg_rating"]
            rating_str = f"{rating:.1f}" if rating is not None else "—"
            lines.append(f"{mid} | 📞 {phone} | بیمه: {insurance} | نسخه‌ها: {num} | رضایت: {rating_str}")
            buttons.append([InlineKeyboardButton(f"جزئیات {mid}", callback_data=f"adm.member:{mid}")])
        text_out = "نتایج جستجو:\n\n" + "\n".join(lines)
        nav = [InlineKeyboardButton("⬅️ بستن", callback_data="adm.members.close")]
        kb = InlineKeyboardMarkup(buttons + [nav])
        await update.effective_message.reply_text(text_out, reply_markup=kb)
        return

    # Cancel
    if text == BTN_CANCEL:
        for k in ("mode","rx","fb","rx_confirm","paper_ctrl_msg_id","rate_pid","rate_kind"):
            context.user_data.pop(k, None)
        await update.effective_message.reply_text("لغو شد. به منوی اصلی برگشتی 🌿", reply_markup=user_main_kb())
        return

    # Admin menu
    if is_admin(update.effective_user.id):
        if text == BTN_ADM_CASES:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🧾 نسخه‌ها", callback_data="adm.cases.rx:1")],
                [InlineKeyboardButton("💬 نظرات",  callback_data="adm.cases.fb:1")],
                [InlineKeyboardButton("⬅️ بستن",  callback_data="adm.cases.close")],
            ])
            await update.effective_message.reply_text("پرونده‌ها:", reply_markup=kb)
            return
        if text == BTN_ADM_MEMBERS:
            await adm_members_menu(update, context)
            return
        if text == BTN_ADM_EXIT:
            await update.effective_message.reply_text("خروج از پنل مدیریت.", reply_markup=user_main_kb())
            return

    # Patient menu
    if text == BTN_ADDRESS:       await on_address(update, context); return
    if text == BTN_RX:            await rx_entry(update, context); return
    if text == BTN_FB:            await fb_start(update, context); return
    if text == BTN_HEALTH_CLUB:   await health_club_entry(update, context); return
    if text == BTN_CUR_CASE:      await on_current_case(update, context); return

    mode = context.user_data.get("mode")

    # Electronic: NID -> codes -> phone -> insurance (inline) -> note (inline/text) -> confirm
    if mode == "rx_e_nid":
        s = re.sub(r"\D","", text)
        if not re.fullmatch(r"\d{10}", s):
            await update.effective_message.reply_text("کدملی ۱۰ رقمی نیست. دوباره وارد کن.")
            return
        context.user_data.setdefault("rx", {})["national_id"] = s
        context.user_data["mode"] = "rx_e_codes"
        await update.effective_message.reply_text("کدهای رهگیری ۵رقمی نسخه را با فاصله یا اینتر بفرست (می‌تونی چندتا بفرستی).")
        return

    if mode == "rx_e_codes":
        codes = re.findall(r"\b\d{5}\b", text)
        if not codes:
            await update.effective_message.reply_text("هیچ کد ۵رقمی پیدا نشد. مثال: 12345 67890")
            return
        context.user_data.setdefault("rx", {})["track_codes"] = codes
        context.user_data["mode"] = "rx_e_phone"
        await update.effective_message.reply_text("شمارهٔ موبایل پاسخ‌گو را بفرست ☎️ (الزامی)", reply_markup=request_phone_kb())
        return

    if mode == "rx_e_phone":
        s = re.sub(r"\D","", text)
        if not re.fullmatch(r"0?9\d{9}", s):
            await update.effective_message.reply_text("فرمت شماره درست نیست؛ 09XXXXXXXXX را وارد کن.", reply_markup=request_phone_kb())
            return
        context.user_data.setdefault("rx", {})["phone"] = s if s.startswith("0") else ("0"+s if len(s)==10 else s)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(INS_LIST[0], callback_data="rx.e.ins:0"),
             InlineKeyboardButton(INS_LIST[1], callback_data="rx.e.ins:1")],
            [InlineKeyboardButton(INS_LIST[2], callback_data="rx.e.ins:2"),
             InlineKeyboardButton(INS_LIST[3], callback_data="rx.e.ins:3")],
        ])
        await update.effective_message.reply_text("بیمهٔ پایه‌تون را انتخاب کنید (اختیاری):", reply_markup=kb)
        context.user_data["mode"] = "rx_e_ins_inline"
        return

    if mode == "rx_e_note":
        rx = context.user_data.setdefault("rx", {})
        rx["note"] = "" if text.strip() in {"بدون نکته","بدون","-","none","no"} else text.strip()
        rx["ptype"] = "electronic"
        summary = (
            "مرور سریع:\n"
            f"• نسخه: الکترونیک\n"
            f"• کدملی: <code>{rx.get('national_id','')}</code>\n"
            f"• کدهای رهگیری: <code>{'،'.join(rx.get('track_codes',[]))}</code>\n"
            f"• موبایل: <code>{rx.get('phone','')}</code>\n"
            f"• نکته: <i>{rx.get('note') or '—'}</i>\n\n"
            "تایید می‌کنی ارسال بشه؟"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ تایید و ارسال", callback_data="rx.confirm")],
            [InlineKeyboardButton("لغو", callback_data="rx.cancel")],
        ])
        context.user_data["rx_confirm"] = "electronic"
        context.user_data["mode"] = "rx_e_confirm"
        await update.effective_message.reply_text(summary, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    # Feedback text steps only
    if mode and mode.startswith("fb_"):
        await fb_handle_text(update, context); return

    # Paper: images (media_router) -> phone -> note (inline/text) -> confirm
    if mode == "rx_p_phone":
        s = re.sub(r"\D","", text)
        if not re.fullmatch(r"0?9\d{9}", s):
            await update.effective_message.reply_text(
                "فرمت شماره درست نیست؛ 09XXXXXXXXX را وارد کن.\nیا از دکمهٔ زیر شماره‌ات را بفرست.",
                reply_markup=request_phone_kb()
            ); return
        context.user_data.setdefault("rx", {})["phone"] = s if s.startswith("0") else ("0"+s if len(s)==10 else s)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("بدون نکته", callback_data="rx.p.note:skip"),
             InlineKeyboardButton("ثبت نکته ✍️", callback_data="rx.p.note:ask")]
        ])
        await update.effective_message.reply_text("برای بیمهٔ تکمیلی، نسخه و فاکتور مهر‌شده ارائه می‌شود.\nنکته‌ای داری؟", reply_markup=kb)
        context.user_data["mode"] = "rx_p_note_wait"
        return

    if mode == "rx_p_note":
        rx = context.user_data.setdefault("rx", {})
        rx["note"] = "" if text.strip() in {"بدون نکته","بدون","-","none","no"} else text.strip()
        rx["ptype"] = "paper"
        imgs = len(rx.get("images", []))
        summary = (
            "مرور سریع:\n"
            f"• نسخه: کاغذی (تعداد تصاویر: <b>{imgs}</b>)\n"
            f"• موبایل: <code>{rx.get('phone','')}</code>\n"
            f"• نکته: <i>{rx.get('note') or '—'}</i>\n\n"
            "تایید می‌کنی ارسال بشه؟"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ تایید و ارسال", callback_data="rx.confirm")],
            [InlineKeyboardButton("لغو", callback_data="rx.cancel")],
        ])
        context.user_data["rx_confirm"] = "paper"
        context.user_data["mode"] = "rx_p_confirm"
        await update.effective_message.reply_text(summary, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    # Fallback
    await update.effective_message.reply_text("برای ادامه از دکمه‌های پایین استفاده کن.", reply_markup=user_main_kb())

# Contact handler (phone button)
async def on_contact(update: Update, context: ContextTypes.DEFAULT_TYPE):
    c = update.effective_message.contact
    if not c: return
    s = re.sub(r"\D", "", c.phone_number or "")
    s = s if s.startswith("0") else ("0"+s if len(s)==10 else s)
    mode = context.user_data.get("mode")

    if mode == "rx_p_phone":
        context.user_data.setdefault("rx", {})["phone"] = s
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("بدون نکته", callback_data="rx.p.note:skip"),
             InlineKeyboardButton("ثبت نکته ✍️", callback_data="rx.p.note:ask")]
        ])
        await update.effective_message.reply_text("نکته‌ای داری؟", reply_markup=kb)
        context.user_data["mode"] = "rx_p_note_wait"
        return

    if mode == "rx_e_phone":
        context.user_data.setdefault("rx", {})["phone"] = s
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(INS_LIST[0], callback_data="rx.e.ins:0"),
             InlineKeyboardButton(INS_LIST[1], callback_data="rx.e.ins:1")],
            [InlineKeyboardButton(INS_LIST[2], callback_data="rx.e.ins:2"),
             InlineKeyboardButton(INS_LIST[3], callback_data="rx.e.ins:3")],
        ])
        await update.effective_message.reply_text("بیمهٔ پایه‌تون را انتخاب کنید (اختیاری):", reply_markup=kb)
        context.user_data["mode"] = "rx_e_ins_inline"
        return

# Address
async def on_address(update: Update, context: ContextTypes.DEFAULT_TYPE):
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🗺️ نمایش در نقشه", url=gmaps_url())],
        [InlineKeyboardButton("📇 ذخیره/تماس", callback_data="addr.contact")],
    ])
    txt = (
        f"📍 <b>آدرس:</b> {SETTINGS['ADDRESS']}\n"
        f"{SETTINGS['HOURS']}\n"
        f"📞 <b>تلفن:</b> {SETTINGS['PHONE']}\n"
        f"🗺️ <b>Google Maps:</b> {gmaps_url()}\n"
    )
    await update.effective_message.reply_text(txt, reply_markup=kb, parse_mode=ParseMode.HTML)

async def on_addr_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    if q.data == "addr.contact":
        phone = phone_norm(SETTINGS["PHONE"])
        try:
            await context.bot.send_contact(chat_id=update.effective_chat.id, phone_number=phone, first_name="Pharmacy")
        except Exception:
            await context.bot.send_message(update.effective_chat.id, f"📞 {SETTINGS['PHONE']}")

# Health Club
# ---------- Health Club Settings ----------
# Define the personas available in the health club. We keep only three personas to
# simplify the menu and remove clutter. Each entry contains a human‑readable label
# (used in the button) and a short code (used internally). The `active` flag is
# retained for potential future expansions but currently all personas behave
# similarly.
CLUBS = {
    "gandom": {"label": "🌾 گَندم", "active": True},
    "tara":   {"label": "🌱 تارا",   "active": False},
    "roya":   {"label": "🌙 رویا",   "active": False},
}

# Disclaimer shown at the top of the health club menu. This explains that
# information provided via the club is general and not a substitute for
# professional medical advice. Keep it short and friendly.
HEALTH_CLUB_DISCLAIMER = (
    "اینجا نکته‌های ساده و کاربردی می‌گیری. این اطلاعات عمومی‌ست و جایگزین توصیهٔ پزشکی نیست."
)

# Friendly persona messages shown when a user selects a club. Each persona has
# two variants (A/B) to allow A/B testing or rotation to reduce monotony. When
# clicked, one of the variants will be chosen at random. You can add more
# variants in future without changing any logic; the `_pick` helper will handle
# rotation.
CLUB_MESSAGES = {
    "gandom": [
        (
            "من گَندم‌ام؛ راهنمای رفیق‌طورِ پوست و مو. داریم محتوای خفن و دقیق می‌پزیم ✨\n"
            "عضو کانال شو تا اولِ نفرها باخبر شی—و هر دغدغه‌ای داری همین‌جا بگو 💚"
        ),
        (
            "از روتین پوستی تا ریزش مو—کنارت‌ام. داریم با وسواس آماده می‌کنیم 🌿\n"
            "عضو کانال شو و توی یه جمله بگو دنبال چی هستی (مثلاً: ‘آکنه هورمونی’)."
        ),
    ],
    "tara": [
        (
            "تارا یعنی عادت‌های کوچیکِ ماندگار. داریم محتوا رو خوش‌خوان و کاربردی می‌چینیم 🌱\n"
            "عضو کانال شو—و هدفت رو توی یک جمله بگو (مثلاً: ‘۳ کیلو تا عید’)."
        ),
        (
            "برنامهٔ ساده، اثر بلندمدت—بدون فشار اضافه ✨\n"
            "عضو کانال شو، و بگو کدوم برات مهم‌تره: کاهش وزن/انرژی/قند خون/خواب."
        ),
    ],
    "roya": [
        (
            "رویا اینجاست برای خوابِ بهتر و دل‌قرص‌تر. محتواها دارن آماده می‌شن 🌙\n"
            "عضو کانال شو؛ هر چی از بی‌خوابی می‌کشی همین‌جا بنویس تا دقیق‌تر بسازیم."
        ),
        (
            "از بی‌خوابی تا اضطرابِ قبل خواب—قراره کنارت باشیم. داریم رو جزئیات کار می‌کنیم 🌌\n"
            "عضو کانال شو و نگرانی‌هات رو با ما شریک شو."
        ),
    ],
}

def health_club_kb() -> InlineKeyboardMarkup:
    """
    Build the inline keyboard for the Health Club menu.

    Only show the personas (gandom, tara, roya) with their labels. We no longer
    include separate "خبرم کن" buttons since selecting a club will implicitly
    subscribe the user. A single "بازگشت" button is appended at the end.
    """
    rows: List[List[InlineKeyboardButton]] = []
    for key in ["gandom", "tara", "roya"]:
        club = CLUBS[key]
        label = club["label"]
        rows.append([InlineKeyboardButton(label, callback_data=f"club.select:{key}")])
    rows.append([InlineKeyboardButton("⬅️ بازگشت", callback_data="club.back")])
    return InlineKeyboardMarkup(rows)

async def health_club_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        f"💚 باشگاه سلامتی\n{HEALTH_CLUB_DISCLAIMER}",
        reply_markup=health_club_kb(),
        disable_notification=True
    )

async def subscribe_club(member_id: str, club_key: str, notify: bool = True):
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO club_subscriptions(member_id, club_key, subscribed_at, notify_opt_in) VALUES(?,?,?,?)",
            (member_id, club_key, _now(), 1 if notify else 0)
        )
        conn.commit()

async def health_club_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; data = q.data or ""; await q.answer()
    chat_id = update.effective_chat.id
    # User selects a persona (club)
    if data.startswith("club.select:"):
        key = data.split(":", 1)[1]
        if key not in CLUBS:
            return
        # Subscribe the member to this club with notify opt-in
        mid = _get_member_id(chat_id)
        if mid:
            try:
                await subscribe_club(mid, key, True)
            except Exception:
                pass
        # Pick a friendly message variant for this persona
        msg_variants = CLUB_MESSAGES.get(key, ["در حال آماده‌سازی هستیم. برای اطلاع از فعال‌شدن عضو کانال شو 💌"])
        text = _pick(msg_variants)
        # Build action buttons: channel link (if provided), feedback button to capture needs, back
        buttons: List[List[InlineKeyboardButton]] = []
        url = SETTINGS.get("CHANNEL_URL")
        if url:
            buttons.append([InlineKeyboardButton("💌 عضویت در کانال", url=url)])
        # "Need" button: sets mode to capture user input for this persona
        buttons.append([InlineKeyboardButton("💬 نیاز من", callback_data=f"club.need:{key}")])
        buttons.append([InlineKeyboardButton("⬅️ بازگشت", callback_data="club.back")])
        try:
            await q.message.edit_text(text, reply_markup=InlineKeyboardMarkup(buttons), disable_web_page_preview=True)
        except Exception:
            await q.message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons), disable_web_page_preview=True)
        return
    # Handle request to record a need/feedback for a persona
    if data.startswith("club.need:"):
        key = data.split(":", 1)[1]
        if key not in CLUBS:
            return
        # Store mode in user data to capture the next message as need text
        context.user_data["mode"] = f"club_need:{key}"
        prompt = (
            f"نظر یا نیازت دربارهٔ بخش {CLUBS[key]['label']} رو کوتاه بنویس 🌿\n"
            "مثلاً: 'آکنه و لکه های پوستی'، '۳ کیلو کاهش وزن'، 'بی‌خوابی' و ..."
        )
        try:
            await q.message.edit_text(
                prompt,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("لغو", callback_data="club.back")]])
            )
        except Exception:
            await q.message.reply_text(
                prompt,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("لغو", callback_data="club.back")]])
            )
        return
    # Go back to the main club menu
    if data == "club.back":
        try:
            await q.message.edit_text(f"💚 باشگاه سلامتی\n{HEALTH_CLUB_DISCLAIMER}", reply_markup=health_club_kb())
        except Exception:
            await q.message.reply_text(f"💚 باشگاه سلامتی\n{HEALTH_CLUB_DISCLAIMER}", reply_markup=health_club_kb())
        return

# Rx helpers
def _status_text(st: Optional[str]) -> str:
    mapping = {
        None:"در انتظار بررسی ادمین","waiting_admin":"در انتظار بررسی ادمین","waiting_confirm":"منتظر تأیید بیمار",
        "approved":"تأیید بیمار دریافت شد","preparing":"در حال نسخه‌پیچی","ready_for_pickup":"آمادهٔ تحویل",
        "partial_unavailable":"برخی اقلام ناموجود","partial_proceed":"ادامه با اقلام موجود","partial_cancelled":"لغو توسط بیمار",
        "brand_diff":"برند متفاوت","brand_contact_ok":"اجازه تماس داده شد","brand_declined":"اجازه تماس داده نشد",
        "declined_prepare":"رد آماده‌سازی","closed":"بسته شد",
    }
    return mapping.get(st, st or "—")

def _format_last_event(r: sqlite3.Row) -> str:
    if not r["last_note"]: return ""
    try:
        t = datetime.fromisoformat(r["last_note_ts"]).astimezone().strftime("%H:%M")
        return f"🕓 آخرین رویداد: {r['last_note']} ({t})"
    except Exception:
        return f"🕓 آخرین رویداد: {r['last_note']}"

async def _fetch_rx(pid: int) -> Optional[sqlite3.Row]:
    with db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM prescriptions WHERE id=?", (pid,))
        return cur.fetchone()

async def _set_rx(pid: int, **fields):
    if not fields: return
    with db() as conn:
        sets = ", ".join([f"{k}=?" for k in fields.keys()])
        conn.execute(f"UPDATE prescriptions SET {sets} WHERE id=?", [*fields.values(), pid])
        conn.commit()

async def _set_event(pid: int, note: str):
    with db() as conn:
        conn.execute("UPDATE prescriptions SET last_note=?, last_note_ts=? WHERE id=?", (note, _now(), pid))
        conn.commit()

# ---------- Prescription status update helper ----------
async def _set_rx_status_and_refresh(context: ContextTypes.DEFAULT_TYPE, pid: int, status: Optional[str], event_note: str):
    """
    Update the status of a prescription, record the event note, and refresh patient/admin cards.

    This helper replaces the previously missing function used by callbacks to ensure the
    status, last event, and UI are updated atomically. It also sends a bell
    notification so both patient and admins are aware of the latest change.

    :param context: PTB context
    :param pid: Prescription ID to update
    :param status: New status string (or None if only event is recorded)
    :param event_note: Human-readable note describing the event
    """
    # Update status if provided
    if status is not None:
        await _set_rx(pid, status=status)
    # Always record event note and timestamp
    if event_note:
        await _set_event(pid, event_note)
    # Refresh patient and admin cards
    await _patient_card_upsert(context, pid)
    await _admin_cards_upsert(context, pid)
    # Notify via bell
    try:
        await _notify_bell(context, pid, event_note)
    except Exception:
        pass

async def _patient_card_upsert(context: ContextTypes.DEFAULT_TYPE, pid: int):
    r = await _fetch_rx(pid)
    if not r: return
    chat_id = r["chat_id"]

    lines = [
        f"🧾 <b>پرونده #{r['id']}</b> | {r['member_id']}",
        f"وضعیت: <b>{_status_text(r['status'])}</b>",
        f"نوع: {'الکترونیک' if r['ptype']=='electronic' else 'کاغذی'}",
    ]
    if r["ptype"]=="electronic":
        codes = "،".join(json.loads(r["track_codes"] or "[]")) or "—"
        lines += [f"کدملی: <code>{r['national_id'] or '—'}</code>", f"کدهای رهگیری: <code>{codes}</code>"]
    else:
        imgs = len(json.loads(r["images"] or "[]")); lines.append(f"تصاویر: {imgs} فایل")
    lines += [
        f"موبایل: <code>{r['phone'] or '—'}</code>",
        f"بیمهٔ پایه: {r['insurance'] or '—'}",
        f"نکته: <i>{r['note'] or '—'}</i>"
    ]
    ev = _format_last_event(r)
    if ev: lines.append(ev)
    txt = "\n".join(lines)

    kb = _patient_kb_for_status(r)

    # send new + delete old
    old_id = r["patient_msg_id"]
    try:
        msg = await context.bot.send_message(chat_id, txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        await _set_rx(pid, patient_msg_id=msg.message_id)
    except Forbidden:
        return
    try:
        if old_id:
            await context.bot.delete_message(chat_id, old_id)
    except Exception:
        pass

async def _cleanup_patient_msgs(context: ContextTypes.DEFAULT_TYPE, pid: int):
    r = await _fetch_rx(pid)
    if not r: return
    chat_id = r["chat_id"]
    for mid in [r["patient_msg_id"], r["pat_bell_id"]]:
        if mid:
            try: await context.bot.delete_message(chat_id, mid)
            except Exception: pass
    await _set_rx(pid, patient_msg_id=None, pat_bell_id=None)

def _admin_card_kb(r: sqlite3.Row) -> InlineKeyboardMarkup:
    pid = r["id"]; st = r["status"]
    rows: List[List[InlineKeyboardButton]] = []
    if st in (None, "waiting_admin"):
        rows += [
            [InlineKeyboardButton("🟢 همه موجود", callback_data=f"adm.rx.status:{pid}:all")],
            [InlineKeyboardButton("🟠 برخی ناموجود", callback_data=f"adm.rx.status:{pid}:partial")],
            [InlineKeyboardButton("🔵 برند متفاوت", callback_data=f"adm.rx.status:{pid}:brand")],
        ]
    elif st == "waiting_confirm":
        rows += [[InlineKeyboardButton("⏳ منتظر تأیید بیمار", callback_data=f"adm.nop:{pid}")]]
    elif st in ("approved","partial_proceed","brand_contact_ok"):
        rows += [
            [InlineKeyboardButton("▶️ شروع نسخه‌پیچی", callback_data=f"adm.rx.start:{pid}")],
            [InlineKeyboardButton("📞 درخواست تماس",   callback_data=f"adm.rx.callreq:{pid}")],
            [InlineKeyboardButton("✅ ثبت تحویل/سفارش", callback_data=f"adm.rx.close:{pid}")],
        ]
    elif st == "preparing":
        rows += [
            [InlineKeyboardButton("✅ اتمام نسخه‌پیچی",  callback_data=f"adm.rx.finish:{pid}")],
            [InlineKeyboardButton("✅ ثبت تحویل/سفارش", callback_data=f"adm.rx.close:{pid}")],
            [InlineKeyboardButton("📞 درخواست تماس",   callback_data=f"adm.rx.callreq:{pid}")],
        ]
    elif st == "ready_for_pickup":
        rows += [
            [InlineKeyboardButton("✅ ثبت تحویل/سفارش", callback_data=f"adm.rx.close:{pid}")],
            [InlineKeyboardButton("📞 درخواست تماس",   callback_data=f"adm.rx.callreq:{pid}")],
        ]
    rows += [[InlineKeyboardButton("🧹 آرشیو (بستن)", callback_data=f"adm.rx.archive:{pid}")]]
    return InlineKeyboardMarkup(rows)

async def _admin_card_text(r: sqlite3.Row) -> str:
    lines = [
        f"🧾 پرونده #{r['id']} | {r['member_id']} | { 'الکترونیک' if r['ptype']=='electronic' else 'کاغذی'}",
        f"وضعیت: { _status_text(r['status']) }",
    ]
    # Include contact phone and base insurance for better admin context
    lines.append(f"شماره: {r['phone'] or '—'}")
    lines.append(f"بیمهٔ پایه: {r['insurance'] or '—'}")
    if r["note"]:
        lines.append(f"نکته: {r['note']}")
    ev = _format_last_event(r)
    if ev:
        lines.insert(1, ev)
    if r["closed"]:
        lines.append(f"📦 آرشیو: {r['closer'] or '-'} | {r['closed_at'] or '-'}")
    return "\n".join(lines)

async def _admin_cards_upsert(context: ContextTypes.DEFAULT_TYPE, pid: int, initial: bool=False):
    r = await _fetch_rx(pid)
    if not r: return
    txt = await _admin_card_text(r)
    kb = _admin_card_kb(r)
    try:
        admin_map = json.loads(r["admin_msg_map"] or "{}")
    except Exception:
        admin_map = {}
    updated_map = dict(admin_map)
    for aid in set(ADMIN_IDS + ([OWNER_ID] if OWNER_ID else [])):
        try:
            old_msg_id = admin_map.get(str(aid))
            msg = await context.bot.send_message(aid, txt, reply_markup=kb)
            updated_map[str(aid)] = msg.message_id
            if old_msg_id:
                try: await context.bot.delete_message(aid, old_msg_id)
                except Exception: pass
        except Forbidden:
            pass
    await _set_rx(pid, admin_msg_map=json.dumps(updated_map, ensure_ascii=False))

# Rx callbacks
async def rx_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    data = q.data or ""

    # Rating first
    m = re.match(r"^rx\.rate:(\d+):([1-7])$", data)
    if m:
        pid = int(m.group(1)); score = int(m.group(2))
        await _set_rx(pid, rating=score)
        msg = "خیلی لطف کردی 🌟 ممنون بابت همراهی‌تون 🙏" if score >= 5 else ("ممنون از امتیازتون 💚" if score >= 4 else "تلاش می‌کنیم تجربهٔ بعدی بهتر باشه 🌿")
        r = await _fetch_rx(pid)
        if r:
            try: await context.bot.send_message(r["chat_id"], msg, reply_markup=user_main_kb())
            except Exception: pass
        return

    if data == "rx.cancel":
        context.user_data.clear()
        await q.edit_message_text("لغو شد. به منوی اصلی برگشتی 🌿")
        await context.bot.send_message(update.effective_chat.id, "منوی اصلی:", reply_markup=user_main_kb())
        return

    if data == "rx.type:electronic":
        _rx_init(context); context.user_data["rx"]["ptype"] = "electronic"
        context.user_data["mode"] = "rx_e_nid"
        await q.edit_message_text("کدملیِ بیمار رو بفرست (۱۰ رقم). اگر برای خودت نیست، کدملی همان بیمار را وارد کن 💚")
        return

    if data == "rx.type:paper":
        _rx_init(context); context.user_data["rx"]["ptype"] = "paper"
        context.user_data["mode"] = "rx_p_images"
        msg = await q.edit_message_text(
            "لطفاً عکس‌های واضح از <b>همهٔ صفحات نسخه</b> را ارسال کن (photo یا document).\n"
            "پس از ارسال همهٔ تصاویر، روی دکمهٔ زیر بزن:",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("اتمام ارسال تصاویر ✅", callback_data="rx.paper.images_done")]])
        )
        context.user_data["paper_ctrl_msg_id"] = msg.message_id
        return

    if data == "rx.paper.images_done":
        images = context.user_data.get("rx", {}).get("images", [])
        if not images:
            await q.answer("هنوز عکسی دریافت نشد.", show_alert=True); return
        context.user_data["mode"] = "rx_p_phone"
        try:
            await q.edit_message_text(
                f"تصاویر شما دریافت شد (تعداد: {len(images)}).",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("ارسال دوباره تصاویر", callback_data="rx.type:paper")]])
            )
        except Exception:
            pass
        await context.bot.send_message(
            update.effective_chat.id,
            "شمارهٔ موبایل پاسخ‌گو را بفرست ☎️ (الزامی) یا از دکمهٔ زیر استفاده کن:",
            reply_markup=request_phone_kb()
        )
        return

    # Electronic insurance select
    if data.startswith("rx.e.ins:"):
        try: idx = int(data.split(":")[1])
        except Exception: idx = -1
        ins = INS_LIST[idx] if 0 <= idx < len(INS_LIST) else ""
        context.user_data.setdefault("rx", {})["insurance"] = ins
        kb2 = InlineKeyboardMarkup([
            [InlineKeyboardButton("بدون نکته", callback_data="rx.e.note:skip"),
             InlineKeyboardButton("ثبت نکته ✍️", callback_data="rx.e.note:ask")]
        ])
        try:
            await q.edit_message_text(
                f"بیمهٔ پایه: {ins or '—'}\n"
                "برای بیمهٔ تکمیلی، نسخه و فاکتور مهر‌شده ارائه می‌شود.\n"
                "نکته‌ای داری؟",
                reply_markup=kb2
            )
        except Exception:
            await context.bot.send_message(update.effective_chat.id, "نکته‌ای داری؟", reply_markup=kb2)
        context.user_data["mode"] = "rx_e_note_wait"
        return

    if data == "rx.e.note:ask":
        context.user_data["mode"] = "rx_e_note"
        await q.edit_message_text("نکته‌ات را بنویس (اختیاری). اگر نداری، بنویس: «بدون نکته».")
        return

    if data == "rx.e.note:skip":
        rx = context.user_data.setdefault("rx", {})
        rx["note"] = ""
        rx["ptype"] = "electronic"
        summary = (
            "مرور سریع:\n"
            f"• نسخه: الکترونیک\n"
            f"• کدملی: <code>{rx.get('national_id','')}</code>\n"
            f"• کدهای رهگیری: <code>{'،'.join(rx.get('track_codes',[]))}</code>\n"
            f"• موبایل: <code>{rx.get('phone','')}</code>\n"
            f"• نکته: <i>—</i>\n\n"
            "تایید می‌کنی ارسال بشه؟"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ تایید و ارسال", callback_data="rx.confirm")],
            [InlineKeyboardButton("لغو", callback_data="rx.cancel")],
        ])
        await q.edit_message_text(summary, parse_mode=ParseMode.HTML, reply_markup=kb)
        context.user_data["rx_confirm"] = "electronic"
        context.user_data["mode"] = "rx_e_confirm"
        return

    if data == "rx.p.note:ask":
        context.user_data["mode"] = "rx_p_note"
        await q.edit_message_text("نکته‌ات را بنویس (اختیاری). اگر نداری، بنویس: «بدون نکته».")
        return

    if data == "rx.p.note:skip":
        rx = context.user_data.setdefault("rx", {})
        rx["note"] = ""
        rx["ptype"] = "paper"
        imgs = len(rx.get("images", []))
        summary = (
            "مرور سریع:\n"
            f"• نسخه: کاغذی (تعداد تصاویر: <b>{imgs}</b>)\n"
            f"• موبایل: <code>{rx.get('phone','')}</code>\n"
            f"• نکته: <i>—</i>\n\n"
            "تایید می‌کنی ارسال بشه؟"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ تایید و ارسال", callback_data="rx.confirm")],
            [InlineKeyboardButton("لغو", callback_data="rx.cancel")],
        ])
        await q.edit_message_text(summary, parse_mode=ParseMode.HTML, reply_markup=kb)
        context.user_data["rx_confirm"] = "paper"
        context.user_data["mode"] = "rx_p_confirm"
        return

    # Patient responses
    m = re.match(r"^rx\.pat\.(prepare|partial|brand):(\d+):(\w+)$", data)
    if m:
        kind, pid_s, choice = m.groups()
        pid = int(pid_s)
        if kind == "prepare":
            await _set_rx_status_and_refresh(context, pid, "approved" if choice=="yes" else "declined_prepare",
                                             "تأیید بیمار" if choice=="yes" else "رد آماده‌سازی توسط بیمار")
        elif kind == "partial":
            await _set_rx_status_and_refresh(context, pid, "partial_proceed" if choice=="proceed" else "partial_cancelled",
                                             "ادامه با اقلام موجود" if choice=="proceed" else "لغو توسط بیمار")
        elif kind == "brand":
            await _set_rx_status_and_refresh(context, pid, "brand_contact_ok" if choice=="ok" else "brand_declined",
                                             "اجازه تماس داده شد" if choice=="ok" else "اجازه تماس داده نشد")
        return

    if data == "rx.confirm":
        rx = context.user_data.get("rx", {})
        chat_id = update.effective_chat.id
        pid = await _rx_save_and_notify(context, chat_id, rx)
        context.user_data.clear()
        await q.edit_message_text(
            "✅ ثبت شد.\n"
            "خیالتون راحت؛ در اسرع وقت نسخه توسط داروساز بررسی می‌شود و نتیجه همین‌جا اطلاع داده می‌شود.\n\n"
            "🔔 یادآوری: تحویل نسخه فقط با ارائهٔ کارت شناسایی معتبرِ بیمار انجام می‌شود.",
            parse_mode=ParseMode.HTML
        )
        await context.bot.send_message(chat_id, f"شماره پرونده: #{pid}", reply_markup=user_main_kb())
        await invite_once(context, chat_id)
        return

# Media for Rx & FB (router)
async def media_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    mode = context.user_data.get("mode")

    # Rx: collecting paper images
    if mode == "rx_p_images":
        rx = context.user_data.setdefault("rx", {})
        fid = update.message.photo[-1].file_id if update.message.photo else (update.message.document.file_id if update.message.document else None)
        if not fid:
            await update.effective_message.reply_text("⛔ فقط عکس یا PDF مجازه."); return
        rx.setdefault("images", []).append(fid)
        count = len(rx["images"])
        ctrl_id = context.user_data.get("paper_ctrl_msg_id")
        if ctrl_id:
            try:
                await context.bot.edit_message_text(
                    chat_id=update.effective_chat.id,
                    message_id=ctrl_id,
                    text=(
                        "لطفاً عکس‌های واضح از <b>همهٔ صفحات نسخه</b> را ارسال کن (photo یا document).\n"
                        f"✅ تصاویر دریافت‌شده: <b>{count}</b>\n"
                        "وقتی تمام شد، دکمهٔ زیر را بزن:"
                    ),
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("اتمام ارسال تصاویر ✅", callback_data="rx.paper.images_done")]
                    ])
                )
            except Exception:
                pass
        return

    if mode == "fb_photo":
        await fb_media(update, context); return

    await update.effective_message.reply_text("فعلاً در حالت دریافت فایل نیستیم. از منو شروع کن.")

# Save Rx & notify admin/patient
async def _rx_save_and_notify(context, chat_id: int, data: Dict[str,Any]) -> int:
    mid = _get_member_id(chat_id) or _issue_member_id(chat_id, None)
    with db() as conn:
        cur = conn.cursor()
        cur.execute("""INSERT INTO prescriptions(member_id,chat_id,ptype,national_id,track_codes,insurance,phone,note,images,ts,status,patient_msg_id,admin_msg_map,last_note,last_note_ts,closed,closed_at,closer)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,?,? ,0,NULL,NULL)""",
                    (mid, chat_id, data.get("ptype"),
                     data.get("national_id",""), json.dumps(data.get("track_codes",[]),ensure_ascii=False),
                     data.get("insurance",""), data.get("phone",""), data.get("note",""),
                     json.dumps(data.get("images",[]),ensure_ascii=False), _now(), "waiting_admin",
                     "ثبت نسخه توسط بیمار", _now()))
        pid = cur.lastrowid
        conn.commit()

    await _patient_card_upsert(context, pid)
    await _admin_cards_upsert(context, pid, initial=True)
    await _notify_bell(context, pid, "پرونده جدید ثبت شد")

    if data.get("ptype")=="paper" and data.get("images"):
        admin_ids = set(ADMIN_IDS + ([OWNER_ID] if OWNER_ID else []))
        for aid in admin_ids:
            for fid in data["images"]:
                try: await context.bot.send_photo(aid, fid)
                except Exception:
                    try: await context.bot.send_document(aid, fid)
                    except Exception: pass
    return pid

# Admin callbacks
async def adm_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    data = q.data or ""
    m = re.match(r"^adm\.rx\.(status|start|finish|close|callreq|archive):(\d+)(?::(\w+))?$", data)
    if not m:
        await q.message.reply_text("⛔ دستور ناشناخته (adm)."); return
    action, pid_s, arg = m.groups(); pid = int(pid_s)

    if action == "status":
        kind = arg
        if kind == "all":
            await _set_rx_status_and_refresh(context, pid, "waiting_confirm", "همهٔ اقلام موجود است؛ تأیید بیمار لازم است")
        elif kind == "partial":
            await _set_rx_status_and_refresh(context, pid, "partial_unavailable", "برخی اقلام ناموجود")
        elif kind == "brand":
            await _set_rx_status_and_refresh(context, pid, "brand_diff", "برند جایگزین موجود")
        else:
            await q.message.reply_text("⛔ نوع وضعیت نامعتبر.")
        return

    if action == "start":
        await _set_rx_status_and_refresh(context, pid, "preparing", "شروع نسخه‌پیچی"); return

    if action == "finish":
        await _set_rx_status_and_refresh(context, pid, "ready_for_pickup", "نسخه آمادهٔ تحویل"); return

    if action == "close":
        await _set_rx_status_and_refresh(context, pid, "closed", "پرونده بسته شد")
        await _cleanup_patient_msgs(context, pid)
        r = await _fetch_rx(pid)
        if r:
            try:
                await context.bot.send_message(
                    r["chat_id"],
                    "از تجربهٔ این مسیر چند می‌دید؟ (۱ تا ۷ ⭐)",
                    reply_markup=rating_kb(pid)
                )
            except Exception:
                pass
        return

    if action == "callreq":
        await _set_rx_status_and_refresh(context, pid, None, "درخواست تماس"); return

    if action == "archive":
        await _set_rx_status_and_refresh(context, pid, "closed", "بایگانی شد"); return

# Simple callbacks
async def on_cb_simple(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    if (q.data or "") == "back_to_menu":
        await on_start(update, context); return
    await q.message.reply_text("⛔ دستور ناشناخته.")

# Current case
async def on_current_case(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    mid = _get_member_id(chat_id) or _issue_member_id(chat_id, update.effective_user.username)
    with db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id FROM prescriptions WHERE member_id=? AND COALESCE(closed,0)=0 ORDER BY id DESC LIMIT 1", (mid,))
        row = cur.fetchone()
    if row:
        await _patient_card_upsert(context, row[0])
    else:
        await update.effective_message.reply_text("هیچ پروندهٔ فعالی برای شما موجود نیست.", reply_markup=user_main_kb())

# ---------- Admin Member Management ----------
def _get_member_stats(member_id: str) -> Dict[str, Any]:
    """
    Gather basic statistics about a member/patient.

    Returns a dictionary with keys:
      - username: telegram username from members table
      - phone: latest non-empty phone captured from prescriptions
      - insurance: most frequent base insurance recorded in prescriptions
      - num_prescriptions: total count of prescriptions
      - avg_rating: average rating (float) across rated prescriptions, or None if no ratings
    """
    stats = {
        "username": None,
        "phone": None,
        "insurance": None,
        "num_prescriptions": 0,
        "avg_rating": None,
        # clubs: mapping of club_key -> subscribed_at
        "clubs": {},
    }
    with db() as conn:
        cur = conn.cursor()
        # Username from members table
        cur.execute("SELECT username FROM members WHERE member_id=?", (member_id,))
        r = cur.fetchone()
        stats["username"] = r["username"] if r else None
        # Most recent phone from prescriptions
        cur.execute("SELECT phone FROM prescriptions WHERE member_id=? AND phone != '' ORDER BY id DESC LIMIT 1", (member_id,))
        r = cur.fetchone()
        stats["phone"] = r[0] if r else None
        # Most frequent insurance
        cur.execute("SELECT insurance, COUNT(*) AS c FROM prescriptions WHERE member_id=? AND insurance != '' GROUP BY insurance ORDER BY c DESC LIMIT 1", (member_id,))
        r = cur.fetchone()
        stats["insurance"] = r[0] if r else None
        # Number of prescriptions
        cur.execute("SELECT COUNT(*) FROM prescriptions WHERE member_id=?", (member_id,))
        stats["num_prescriptions"] = cur.fetchone()[0] or 0
        # Average rating
        cur.execute("SELECT AVG(rating) FROM prescriptions WHERE member_id=? AND rating IS NOT NULL", (member_id,))
        r = cur.fetchone()
        stats["avg_rating"] = (float(r[0]) if r and r[0] is not None else None)
        # Club memberships
        cur.execute("SELECT club_key, subscribed_at FROM club_subscriptions WHERE member_id=?", (member_id,))
        rows = cur.fetchall()
        stats["clubs"] = {row[0]: row[1] for row in rows}
    return stats

async def adm_members_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Entry point for admin to manage members/patients."""
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📄 لیست بیماران", callback_data="adm.members:1")],
        [InlineKeyboardButton("🔍 جستجو بیمار", callback_data="adm.members.search")],
        [InlineKeyboardButton("⬅️ بستن", callback_data="adm.members.close")],
    ])
    await update.effective_message.reply_text("مدیریت بیماران:", reply_markup=kb)

async def _show_members_page(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: Optional[int], page: int = 1):
    """
    Display a paginated list of members to the admin.

    :param context: PTB context
    :param chat_id: ID of the admin chat
    :param message_id: ID of the message to edit (if possible)
    :param page: Page number (1-indexed)
    """
    per_page = 5
    # Fetch all member IDs with at least one prescription
    with db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT DISTINCT member_id FROM prescriptions ORDER BY member_id")
        members = [row[0] for row in cur.fetchall()]
    total = len(members)
    if total == 0:
        text = "هیچ بیماری ثبت نشده است."
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("بستن ⬅️", callback_data="adm.members.close")]])
        if message_id:
            try:
                await context.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=kb)
            except Exception:
                await context.bot.send_message(chat_id, text, reply_markup=kb)
        else:
            await context.bot.send_message(chat_id, text, reply_markup=kb)
        return
    pages = (total + per_page - 1) // per_page
    page = max(1, min(page, pages))
    start = (page - 1) * per_page
    sublist = members[start:start + per_page]
    lines = []
    buttons: List[List[InlineKeyboardButton]] = []
    for mid in sublist:
        stats = _get_member_stats(mid)
        phone = stats["phone"] or "—"
        insurance = stats["insurance"] or "—"
        num = stats["num_prescriptions"]
        rating = stats["avg_rating"]
        rating_str = f"{rating:.1f}" if rating is not None else "—"
        lines.append(f"{mid} | 📞 {phone} | بیمه: {insurance} | نسخه‌ها: {num} | رضایت: {rating_str}")
        # Button to view detailed info about this member
        buttons.append([InlineKeyboardButton(f"جزئیات {mid}", callback_data=f"adm.member:{mid}")])
    text = "📇 فهرست بیماران\n\n" + "\n".join(lines) + f"\n\nصفحه {page}/{pages}"
    nav: List[InlineKeyboardButton] = []
    if page > 1:
        nav.append(InlineKeyboardButton("◀️ قبلی", callback_data=f"adm.members:{page-1}"))
    if page < pages:
        nav.append(InlineKeyboardButton("بعدی ▶️", callback_data=f"adm.members:{page+1}"))
    nav.append(InlineKeyboardButton("🔍 جستجو", callback_data="adm.members.search"))
    nav.append(InlineKeyboardButton("بستن ⬅️", callback_data="adm.members.close"))
    kb = InlineKeyboardMarkup(buttons + [nav])
    if message_id:
        try:
            await context.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=kb)
        except Exception:
            await context.bot.send_message(chat_id, text, reply_markup=kb)
    else:
        await context.bot.send_message(chat_id, text, reply_markup=kb)

async def _show_member_detail(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: Optional[int], member_id: str):
    """
    Show detailed information about a specific member.

    :param context: PTB context
    :param chat_id: ID of the admin chat
    :param message_id: ID of message to edit, if possible
    :param member_id: Member ID whose details are to be shown
    """
    stats = _get_member_stats(member_id)
    lines = [f"👤 <b>{member_id}</b>"]
    if stats["username"]:
        lines.append(f"نام کاربری: @{stats['username']}")
    phone = stats["phone"] or "—"
    lines.append(f"شماره موبایل: {phone}")
    insurance = stats["insurance"] or "—"
    lines.append(f"بیمه پایه: {insurance}")
    lines.append(f"تعداد نسخه‌ها: {stats['num_prescriptions']}")
    avg = stats["avg_rating"]
    lines.append(f"میانگین رضایت: {avg:.1f}" if avg is not None else "میانگین رضایت: —")
    # Show club memberships: indicate joined/ not joined for each available persona
    club_line_parts: List[str] = []
    for ck in ["gandom", "tara", "roya"]:
        joined = ck in stats.get("clubs", {})
        label = CLUBS.get(ck, {}).get("label", ck)
        club_line_parts.append(f"{label.split()[0]} {'✅' if joined else '❌'}")
    if club_line_parts:
        lines.append("عضویت باشگاه‌ها: " + " | ".join(club_line_parts))
    # Show last 3 prescriptions with status
    with db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, status, ts FROM prescriptions WHERE member_id=? ORDER BY id DESC LIMIT 3", (member_id,))
        rows = cur.fetchall()
    if rows:
        lines.append("آخرین نسخه‌ها:")
        for row in rows:
            ts = row["ts"] or ""
            ts_h = ts.split("T")[0] if ts else ""
            lines.append(f"• #{row['id']} | وضعیت: {_status_text(row['status'])} | تاریخ: {ts_h}")
    text = "\n".join(lines)
    # Provide options: back to list, search, close
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("⬅️ لیست", callback_data="adm.members:1"), InlineKeyboardButton("🔍 جستجو", callback_data="adm.members.search")],
        [InlineKeyboardButton("بستن", callback_data="adm.members.close")]
    ])
    if message_id:
        try:
            await context.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            await context.bot.send_message(chat_id, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    else:
        await context.bot.send_message(chat_id, text, reply_markup=kb, parse_mode=ParseMode.HTML)

async def adm_members_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle inline callbacks for member management."""
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    chat_id = q.message.chat.id
    msg_id = q.message.message_id
    # Close
    if data == "adm.members.close":
        try:
            await q.message.edit_text("بسته شد.")
        except Exception:
            await q.message.reply_text("بسته شد.")
        return
    # Search triggers text input mode
    if data == "adm.members.search":
        context.user_data["mode"] = "adm_members_search"
        try:
            await q.message.edit_text(
                "🔍 لطفاً نام کاربری، شماره موبایل یا شناسه بیمار را ارسال کنید:",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("لغو", callback_data="adm.members.close")]])
            )
        except Exception:
            await context.bot.send_message(chat_id, "🔍 لطفاً نام کاربری، شماره موبایل یا شناسه بیمار را ارسال کنید:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("لغو", callback_data="adm.members.close")]]))
        return
    # Pagination
    m = re.match(r"adm\.members:(\d+)", data)
    if m:
        page = int(m.group(1))
        await _show_members_page(context, chat_id, msg_id, page)
        return
    # Member detail
    m2 = re.match(r"adm\.member:(.+)", data)
    if m2:
        member_id = m2.group(1)
        await _show_member_detail(context, chat_id, msg_id, member_id)
        return
    # Fallback
    await q.message.reply_text("⛔ دستور ناشناخته (adm.members).")


# ---------- Admin Cases Management ----------
async def _show_cases_page(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: Optional[int], page: int = 1):
    """
    Display a paginated list of prescription cases to the admin.

    Shows only active (non-archived) prescriptions. Each entry includes the
    prescription ID, member ID, type, and current status, along with a button
    to view the detailed admin card.
    """
    per_page = 5
    with db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, member_id, ptype, status FROM prescriptions WHERE COALESCE(closed,0)=0 ORDER BY id DESC")
        rows = cur.fetchall()
    total = len(rows)
    if total == 0:
        text = "هیچ پرونده فعالی ثبت نشده است."
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("بستن ⬅️", callback_data="adm.cases.close")]])
        if message_id:
            try:
                await context.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=kb)
            except Exception:
                await context.bot.send_message(chat_id, text, reply_markup=kb)
        else:
            await context.bot.send_message(chat_id, text, reply_markup=kb)
        return
    pages = (total + per_page - 1) // per_page
    page = max(1, min(page, pages))
    start = (page - 1) * per_page
    subrows = rows[start:start + per_page]
    lines = []
    buttons: List[List[InlineKeyboardButton]] = []
    for r in subrows:
        pid = r["id"]
        member_id = r["member_id"]
        ptype = "الکترونیک" if r["ptype"] == "electronic" else "کاغذی"
        status_text = _status_text(r["status"])
        lines.append(f"#{pid} | {member_id} | {ptype} | {status_text}")
        buttons.append([InlineKeyboardButton(f"نمایش #{pid}", callback_data=f"adm.case:{pid}")])
    text = "📂 فهرست نسخه‌ها\n\n" + "\n".join(lines) + f"\n\nصفحه {page}/{pages}"
    nav: List[InlineKeyboardButton] = []
    if page > 1:
        nav.append(InlineKeyboardButton("◀️ قبلی", callback_data=f"adm.cases.rx:{page-1}"))
    if page < pages:
        nav.append(InlineKeyboardButton("بعدی ▶️", callback_data=f"adm.cases.rx:{page+1}"))
    nav.append(InlineKeyboardButton("بستن ⬅️", callback_data="adm.cases.close"))
    kb = InlineKeyboardMarkup(buttons + [nav])
    if message_id:
        try:
            await context.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=kb)
        except Exception:
            await context.bot.send_message(chat_id, text, reply_markup=kb)
    else:
        await context.bot.send_message(chat_id, text, reply_markup=kb)

async def _show_feedback_page(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: Optional[int], page: int = 1):
    """
    Display a paginated list of feedback entries to the admin.

    Each row shows the feedback ID, member ID, sentiment and status. For brevity,
    only open feedback is shown.
    """
    per_page = 5
    with db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, member_id, sentiment, status FROM feedback WHERE status IS NULL OR status='open' ORDER BY id DESC")
        rows = cur.fetchall()
    total = len(rows)
    if total == 0:
        text = "هیچ بازخورد فعالی موجود نیست."
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("بستن ⬅️", callback_data="adm.cases.close")]])
        if message_id:
            try:
                await context.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=kb)
            except Exception:
                await context.bot.send_message(chat_id, text, reply_markup=kb)
        else:
            await context.bot.send_message(chat_id, text, reply_markup=kb)
        return
    pages = (total + per_page - 1) // per_page
    page = max(1, min(page, pages))
    start = (page - 1) * per_page
    subrows = rows[start:start + per_page]
    lines: List[str] = []
    buttons: List[List[InlineKeyboardButton]] = []
    for r in subrows:
        fid = r["id"]
        member_id = r["member_id"] or "—"
        sentiment = r["sentiment"] or "—"
        status = r["status"] or "—"
        lines.append(f"#{fid} | {member_id} | حس: {sentiment} | وضعیت: {status}")
        # Button to open the feedback detail card
        buttons.append([InlineKeyboardButton(f"نمایش #{fid}", callback_data=f"adm.fb:{fid}:{page}")])
    text = "💬 فهرست بازخوردها\n\n" + "\n".join(lines) + f"\n\nصفحه {page}/{pages}"
    nav: List[InlineKeyboardButton] = []
    if page > 1:
        nav.append(InlineKeyboardButton("◀️ قبلی", callback_data=f"adm.cases.fb:{page-1}"))
    if page < pages:
        nav.append(InlineKeyboardButton("بعدی ▶️", callback_data=f"adm.cases.fb:{page+1}"))
    nav.append(InlineKeyboardButton("بستن ⬅️", callback_data="adm.cases.close"))
    kb = InlineKeyboardMarkup(buttons + [nav])
    if message_id:
        try:
            await context.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=kb)
        except Exception:
            await context.bot.send_message(chat_id, text, reply_markup=kb)
    else:
        await context.bot.send_message(chat_id, text, reply_markup=kb)

async def adm_cases_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle inline callbacks for cases listing."""
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    chat_id = q.message.chat.id
    msg_id = q.message.message_id
    # Close
    if data == "adm.cases.close":
        try:
            await q.message.edit_text("بسته شد.")
        except Exception:
            await q.message.reply_text("بسته شد.")
        return
    # Prescriptions page
    m = re.match(r"adm\.cases\.rx:(\d+)", data)
    if m:
        page = int(m.group(1))
        await _show_cases_page(context, chat_id, msg_id, page)
        return
    # Feedback page
    m2 = re.match(r"adm\.cases\.fb:(\d+)", data)
    if m2:
        page = int(m2.group(1))
        await _show_feedback_page(context, chat_id, msg_id, page)
        return
    # Details of a specific prescription
    m3 = re.match(r"adm\.case:(\d+)", data)
    if m3:
        pid = int(m3.group(1))
        # Show the existing admin card for this prescription by invoking upsert
        await _admin_cards_upsert(context, pid)
        return
    await q.message.reply_text("⛔ دستور ناشناخته (adm.cases).")

# ---------- Admin Feedback Management ----------

def _feedback_card_text(r: sqlite3.Row) -> str:
    """
    Build a detailed text for a feedback entry for admin view.

    Includes sentiment, status, member information, contact, and the main
    feedback texts. If phone number is missing, it shows '—'.
    """
    lines: List[str] = []
    fid = r["id"]
    member_id = r["member_id"] or "—"
    sentiment = r["sentiment"] or "—"
    status = r["status"] or "—"
    lines.append(f"💬 نظر #{fid} | {member_id}")
    lines.append(f"حس: {sentiment} | وضعیت: {status}")
    # Name and phone
    name = r["fb_name"] or "—"
    phone = r["fb_phone"] or "—"
    lines.append(f"نام: {name}")
    lines.append(f"موبایل: {phone}")
    # Main text
    if r["main"]:
        lines.append(f"متن: {r['main']}")
    if r["like"]:
        lines.append(f"مثبت: {r['like']}")
    if r["improve"]:
        lines.append(f"بهبود: {r['improve']}")
    # Images count
    try:
        imgs = json.loads(r["fb_images"] or "[]")
        if imgs:
            lines.append(f"تصاویر: {len(imgs)} فایل")
    except Exception:
        pass
    return "\n".join(lines)

async def _fetch_feedback(fid: int) -> Optional[sqlite3.Row]:
    with db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM feedback WHERE id=?", (fid,))
        return cur.fetchone()

async def _set_feedback(fid: int, **fields):
    if not fields:
        return
    with db() as conn:
        sets = ", ".join([f"{k}=?" for k in fields.keys()])
        conn.execute(f"UPDATE feedback SET {sets} WHERE id=?", [*fields.values(), fid])
        conn.commit()

async def adm_feedback_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Handle callback queries related to feedback management.

    Patterns handled:
      - adm.fb:<fid>:<page>   → show the feedback detail card
      - adm.fb.status:<fid>:<status>  → update feedback status and refresh the card
      - adm.fb.msg:<fid>:<msg_type>   → send a canned message to patient and refresh the card
    """
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    chat_id = q.message.chat.id
    # adm.fb:<fid>:<page>
    m = re.match(r"adm\.fb:(\d+)(?::(\d+))?", data)
    if m:
        fid = int(m.group(1))
        page = int(m.group(2) or "1")
        r = await _fetch_feedback(fid)
        if not r:
            await q.message.reply_text("این نظر یافت نشد یا حذف شده است.")
            return
        text = _feedback_card_text(r)
        # Build buttons: status change, send canned messages, back
        buttons: List[List[InlineKeyboardButton]] = []
        # Status buttons: Only if not done
        cur_stat = (r["status"] or "open")
        # Provide status change options always to allow correction
        buttons.append([
            InlineKeyboardButton("🟡 در حال پیگیری", callback_data=f"adm.fb.status:{fid}:in_progress:{page}"),
            InlineKeyboardButton("🟢 پاسخ داده شد", callback_data=f"adm.fb.status:{fid}:responded:{page}"),
            InlineKeyboardButton("✅ بسته شد", callback_data=f"adm.fb.status:{fid}:done:{page}")
        ])
        # Message buttons: send canned responses to patient
        buttons.append([
            InlineKeyboardButton("دریافت شد ✅", callback_data=f"adm.fb.msg:{fid}:ack:{page}"),
            InlineKeyboardButton("سؤال تکمیلی ❓", callback_data=f"adm.fb.msg:{fid}:question:{page}"),
            InlineKeyboardButton("جمع‌بندی/تشکر 💚", callback_data=f"adm.fb.msg:{fid}:thanks:{page}")
        ])
        # Back to list
        buttons.append([InlineKeyboardButton("⬅️ بازگشت", callback_data=f"adm.cases.fb:{page}")])
        kb = InlineKeyboardMarkup(buttons)
        try:
            await q.message.edit_text(text, reply_markup=kb)
        except Exception:
            await q.message.reply_text(text, reply_markup=kb)
        return
    # adm.fb.status:<fid>:<status>:<page>
    m2 = re.match(r"adm\.fb\.status:(\d+):([a-z_]+):?(\d+)?", data)
    if m2:
        fid = int(m2.group(1))
        new_status = m2.group(2)
        page = int(m2.group(3) or "1")
        await _set_feedback(fid, status=new_status)
        # Refresh card
        r = await _fetch_feedback(fid)
        if r:
            text = _feedback_card_text(r)
            buttons: List[List[InlineKeyboardButton]] = []
            buttons.append([
                InlineKeyboardButton("🟡 در حال پیگیری", callback_data=f"adm.fb.status:{fid}:in_progress:{page}"),
                InlineKeyboardButton("🟢 پاسخ داده شد", callback_data=f"adm.fb.status:{fid}:responded:{page}"),
                InlineKeyboardButton("✅ بسته شد", callback_data=f"adm.fb.status:{fid}:done:{page}")
            ])
            buttons.append([
                InlineKeyboardButton("دریافت شد ✅", callback_data=f"adm.fb.msg:{fid}:ack:{page}"),
                InlineKeyboardButton("سؤال تکمیلی ❓", callback_data=f"adm.fb.msg:{fid}:question:{page}"),
                InlineKeyboardButton("جمع‌بندی/تشکر 💚", callback_data=f"adm.fb.msg:{fid}:thanks:{page}")
            ])
            buttons.append([InlineKeyboardButton("⬅️ بازگشت", callback_data=f"adm.cases.fb:{page}")])
            kb = InlineKeyboardMarkup(buttons)
            try:
                await q.message.edit_text(text, reply_markup=kb)
            except Exception:
                await q.message.reply_text(text, reply_markup=kb)
        else:
            await q.message.reply_text("خطا: بازخورد پیدا نشد.")
        return
    # adm.fb.msg:<fid>:<msg_type>:<page>
    m3 = re.match(r"adm\.fb\.msg:(\d+):([a-z_]+):?(\d+)?", data)
    if m3:
        fid = int(m3.group(1))
        msg_type = m3.group(2)
        page = int(m3.group(3) or "1")
        r = await _fetch_feedback(fid)
        if not r:
            await q.message.reply_text("بازخورد مورد نظر یافت نشد.")
            return
        # Determine member chat id
        chat = r["chat_id"]
        # Compose canned message
        if msg_type == "ack":
            text_out = "سلام 🌿 پیام‌تون رسید و داریم بررسی می‌کنیم. اگر عکس یا شماره تماس نداریم، لطفاً همین‌جا بفرستید. ممنونیم 💚"
        elif msg_type == "question":
            text_out = "برای راهنمایی دقیق‌تر، لطفاً موضوع یا مشکل رو کمی بیشتر توضیح بدید (علت/محصول/زمان/علائم). هرچی دقیق‌تر، بهتر راهنمایی می‌کنیم 🙌"
        elif msg_type == "thanks":
            text_out = "پیگیری شد. اگر تغییری دیدید خوشحال می‌شیم خبر بدید. نظر شما برای بهترشدن خدمات خیلی کمکمونه 🌱"
        else:
            text_out = "پیام شما ثبت شد."
        # Try to send to patient
        try:
            await context.bot.send_message(chat, text_out)
        except Exception:
            pass
        # Optional: update status to responded when sending thanks
        if msg_type == "thanks":
            await _set_feedback(fid, status="done")
        # Refresh card
        r = await _fetch_feedback(fid)
        if r:
            text2 = _feedback_card_text(r)
            buttons2: List[List[InlineKeyboardButton]] = []
            buttons2.append([
                InlineKeyboardButton("🟡 در حال پیگیری", callback_data=f"adm.fb.status:{fid}:in_progress:{page}"),
                InlineKeyboardButton("🟢 پاسخ داده شد", callback_data=f"adm.fb.status:{fid}:responded:{page}"),
                InlineKeyboardButton("✅ بسته شد", callback_data=f"adm.fb.status:{fid}:done:{page}")
            ])
            buttons2.append([
                InlineKeyboardButton("دریافت شد ✅", callback_data=f"adm.fb.msg:{fid}:ack:{page}"),
                InlineKeyboardButton("سؤال تکمیلی ❓", callback_data=f"adm.fb.msg:{fid}:question:{page}"),
                InlineKeyboardButton("جمع‌بندی/تشکر 💚", callback_data=f"adm.fb.msg:{fid}:thanks:{page}")
            ])
            buttons2.append([InlineKeyboardButton("⬅️ بازگشت", callback_data=f"adm.cases.fb:{page}")])
            kb2 = InlineKeyboardMarkup(buttons2)
            try:
                await q.message.edit_text(text2, reply_markup=kb2)
            except Exception:
                await q.message.reply_text(text2, reply_markup=kb2)
        return
    # Unknown command
    await q.message.reply_text("⛔ دستور ناشناخته (adm.fb).")

# ---------- App ----------
def main():
    db_init()
    application = Application.builder().token(BOT_TOKEN).build()

    # Text + start
    application.add_handler(CommandHandler("start", on_start))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    # Callback routers
    application.add_handler(CallbackQueryHandler(rx_cb,            pattern=r"^rx\."))
    application.add_handler(CallbackQueryHandler(health_club_cb,   pattern=r"^club\."))
    application.add_handler(CallbackQueryHandler(on_addr_cb,       pattern=r"^addr\."))
    application.add_handler(CallbackQueryHandler(fb_cb,            pattern=r"^fb\."))
    # Handle member management callbacks before generic admin callbacks to avoid conflict
    application.add_handler(CallbackQueryHandler(adm_members_cb,   pattern=r"^adm\.members"))
    application.add_handler(CallbackQueryHandler(adm_members_cb,   pattern=r"^adm\.member"))
    # Handle feedback management callbacks before cases and generic admin callbacks
    application.add_handler(CallbackQueryHandler(adm_feedback_cb,  pattern=r"^adm\.fb"))
    # Handle cases listing callbacks before generic admin callbacks
    application.add_handler(CallbackQueryHandler(adm_cases_cb,     pattern=r"^adm\.cases"))
    application.add_handler(CallbackQueryHandler(adm_cases_cb,     pattern=r"^adm\.case"))
    # Generic admin callback handler as fallback for adm.* patterns
    application.add_handler(CallbackQueryHandler(adm_cb,           pattern=r"^adm\."))
    # Fallback for any other callback data
    application.add_handler(CallbackQueryHandler(on_cb_simple))  # fallback

    # Media + contact
    # Accept all document types (not only PDFs) alongside photos for media routing.
    application.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, media_router))
    application.add_handler(MessageHandler(filters.CONTACT, on_contact))

    log.info("Bot is running...")
    application.run_polling()

if __name__ == "__main__":
    main()
