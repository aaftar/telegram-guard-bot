# Telegram Guard Bot - Vercel (webhook) version
# Always automatic: bio link (immediate ban), banned word (report first,
# no delete/mute), forwards (delete + 10m mute), phone numbers
# (delete + 15m mute), link written on a photo (OCR/QR, delete + report).
# Reports go privately to the owner + bot admins, with buttons.
# Muted members get an ephemeral (member-only) appeal notice.
# No captcha, never locks the group automatically. Arabic owner commands.

import html
import hmac
import json
import os
from collections import deque
import random
import re
import time
from datetime import datetime, timedelta, timezone
try:
    from zoneinfo import ZoneInfo
    CAIRO = ZoneInfo("Africa/Cairo")
except Exception:
    CAIRO = timezone(timedelta(hours=2))

import requests
from flask import Flask, request

# Token comes from the environment only (Vercel env var, never in code).
BOT_TOKEN = os.environ.get("BOT_TOKEN") or os.environ.get("bot_token", "")
BANNED_WORDS = []  # owner order 2026-12-26: all banned words removed
OWNER_ID = 894027185
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
CRON_SECRET = os.environ.get("CRON_SECRET", "")
# Free OCR.space key (25k/month) in OCR_API_KEY env; shared public demo
# key fallback is heavily rate-limited. Never put keys in code/chat.
OCR_API_KEY = os.environ.get("OCR_API_KEY", "") or "helloworld"
BOT_USERNAME = os.environ.get("BOT_USERNAME", "D3ara_bot")

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
LINK_RE = re.compile(
    r"(https?://|www\.|t\.me/|telegram\.me/|\b\w+\.(com|net|org|io|me|co|xyz|info|site|online)\b|@\w{4,})",
    re.IGNORECASE,
)
MUTE_PERMS = {
    "can_send_messages": False,
    "can_send_audios": False,
    "can_send_documents": False,
    "can_send_photos": False,
    "can_send_videos": False,
    "can_send_video_notes": False,
    "can_send_voice_notes": False,
    "can_send_polls": False,
    "can_send_other_messages": False,
    "can_add_web_page_previews": False,
}
FULL_PERMS = {k: True for k in MUTE_PERMS}
MSG_LINK_RE = re.compile(
    r"(https?://|www\.|t\.me/|telegram\.me/|\b\w+\.(com|net|org|io|me|co|xyz|info|site|online)\b)",
    re.IGNORECASE,
)
KNOWN_GROUPS = set()   # every group the bot has seen (for global ban)
FLOOD = {}             # (chat_id, user_id) -> [timestamps]
OFFENSES = {}          # user_id -> offense count
GROUP_NAMES = {}       # chat_id -> title
MSG_CACHE = {}         # (chat_id, message_id) -> (sender_name, text)
WHITELIST = set()      # user_ids exempt from filters
WARNS = {}             # user_id -> warn count
NOTES = {}             # name -> text
RULES = {}             # chat_id -> rules text
WELCOME = {}           # chat_id -> welcome text
BLOCKED = {}           # chat_id -> set of blocked media types
LAST_MSGS = {}         # (chat_id, user_id) -> [recent texts]
ACTIVE = {}            # chat_id -> {user_id: (name, msg_count)}
PENDING_BC = {}        # owner_id -> {text, pin, silent, copy_from, copy_id}
POINTS = {}            # user_id -> points
TRIGGERS = {}          # keyword -> auto reply
GOODBYE = {}           # chat_id -> goodbye text
VOTES = {}             # (chat_id, user_id) -> set of voter ids
JOINS = {}             # chat_id -> [join timestamps] (alert only, no lock)
FIRST_MSGS = {}        # (chat_id, user_id) -> count of first messages
WATCHED = set()        # user_ids silently forwarded to owner
REP = {}               # user_id -> reputation
ALERT_WORDS = []       # notify owner, do not delete
SLOW_USERS = {}        # user_id -> last message timestamp
SPAM_FP = {}           # text fingerprint -> {(chat_id, user_id)}
DAILY = {"date": "", "joins": 0, "offenses": 0, "messages": 0}
HISTORY = {}           # "YYYY-MM-DD" -> {joins, offenses, messages} per day
BOT_ADMINS = set()     # extra bot admins added by the owner (same powers)
START_TS = time.time()
SCHEDULED = []         # {time: "HH:MM", text, sent_date}
REMINDERS = []         # {at: timestamp, text}
TEMP_ADMINS = {}       # (chat_id, user_id) -> expiry timestamp
BLOCK_LANG = {}        # chat_id -> "english" or "arabic"
BOT_ON = [True]        # master switch, owner controls it
SEEN_UPDATES = deque(maxlen=1000)  # recent update_ids (retry dedup)
SEEN_SET = set()
AUTO_EXTRA = [False]   # extra automatic protections: OFF unless owner enables
ESCALATION = [False]
TASKER = [False]  # owner order 2026-12-29: شغل تاسكر / اقفل تاسكر   # punishment escalation: OFF unless owner commands تصعيد
BLOCKED_SOURCES = set()
PENDING_SOURCES = {}
SEEN_IDENTITY = {}
BIO_WATCH = {}
BIO_LINK_TRACK = {}  # 'chat:user' -> {msgs, mutes} bio-link members
BIO_CHECKED = {}  # user_id -> last bio check ts (message-time check)
USERNAME_IDS = {}  # username.lower() -> user_id (seen in groups)
PENDING_BOT_ADMINS = {"s_5_w"}  # owner order 2026-12-26: promote on first sight
MSG_COUNTS = {}  # "chat:user" -> messages in group
SAME_MSG = {}  # "chat:user:hash" -> times same text sent
PENDING_WORD = {}  # sender_id -> {"action": "add"/"del", "until": ts} (private)
HARVEST = {}
HARVEST_THRESHOLD = [6]
APPEALS = {}
APPEAL_SEQ = [0]
PRIVATE_STARTED = set()
LAST_DAILY_REPORT = [(datetime.now(CAIRO) - timedelta(days=1)).strftime("%Y-%m-%d")]
LAST_WEEKLY_BACKUP = [time.time()]
# Always automatic (owner's order): bio link, banned words, forwards, phone numbers

def normalize(text):
    # Catch lookalikes: diacritics, tatweel, leet, spaced letters
    t = text.lower()
    t = re.sub(r"[\u064b-\u0652\u0640]", "", t)
    for a, b in [("0", "o"), ("1", "i"), ("3", "e"), ("4", "a"),
                 ("5", "s"), ("7", "t"), ("@", "a"), ("$", "s")]:
        t = t.replace(a, b)
    return t

def squashed(text):
    return re.sub(r"[^\w\u0600-\u06FF]", "", normalize(text))

# ---- Persistence: survive restarts ----
STATE_FILE = ("/tmp/state.json" if os.environ.get("VERCEL")
              else os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "state.json"))

def build_state():
    return {
            "offenses": OFFENSES, "warns": WARNS, "notes": NOTES,
            "rules": RULES, "welcome": WELCOME,
            "blocked": {k: list(v) for k, v in BLOCKED.items()},
            "whitelist": list(WHITELIST), "words": BANNED_WORDS, "words_cleared": True,
            "groups": GROUP_NAMES, "points": POINTS, "triggers": TRIGGERS, "goodbye": GOODBYE, "rep": REP, "alert_words": ALERT_WORDS, "scheduled": SCHEDULED, "block_lang": BLOCK_LANG,
            "bot_on": BOT_ON[0], "auto_extra": AUTO_EXTRA[0],
            "watched": list(WATCHED), "slow_users": SLOW_USERS,
            "temp_admins": [[c, u, e] for (c, u), e in TEMP_ADMINS.items()],
            "reminders": REMINDERS, "daily": DAILY, "history": HISTORY,
            "bot_admins": list(BOT_ADMINS),
            "escalation": ESCALATION[0], "tasker": TASKER[0],
            "blocked_sources": list(BLOCKED_SOURCES),
            "pending_sources": PENDING_SOURCES,
            "seen_identity": SEEN_IDENTITY, "bio_watch": BIO_WATCH,
            "bio_link_track": BIO_LINK_TRACK, "bio_checked": BIO_CHECKED, "username_ids": USERNAME_IDS, "pending_bot_admins": list(PENDING_BOT_ADMINS),
            "pending_word": PENDING_WORD, "msg_counts": MSG_COUNTS, "same_msg": SAME_MSG,
            "harvest": HARVEST, "harvest_threshold": HARVEST_THRESHOLD[0],
            "appeals": APPEALS, "appeal_seq": APPEAL_SEQ[0],
            "private_started": list(PRIVATE_STARTED),
            "last_daily_report": LAST_DAILY_REPORT[0],
            "last_weekly_backup": LAST_WEEKLY_BACKUP[0],
        }

def save_state():
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(build_state(), f, ensure_ascii=False)
    except Exception:
        pass

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        OFFENSES.update({int(k): v for k, v in d.get("offenses", {}).items()})
        WARNS.update({int(k): v for k, v in d.get("warns", {}).items()})
        NOTES.update(d.get("notes", {}))
        RULES.update({int(k): v for k, v in d.get("rules", {}).items()})
        WELCOME.update({int(k): v for k, v in d.get("welcome", {}).items()})
        BLOCKED.update({int(k): set(v) for k, v in d.get("blocked", {}).items()})
        WHITELIST.update(d.get("whitelist", []))
        if d.get("words_cleared"):
            BANNED_WORDS[:] = d.get("words", [])
        GROUP_NAMES.update({int(k): v for k, v in d.get("groups", {}).items()})
        KNOWN_GROUPS.update(GROUP_NAMES.keys())
        POINTS.update({int(k): v for k, v in d.get("points", {}).items()})
        TRIGGERS.update(d.get("triggers", {}))
        GOODBYE.update({int(k): v for k, v in d.get("goodbye", {}).items()})
        REP.update({int(k): v for k, v in d.get("rep", {}).items()})
        ALERT_WORDS[:] = d.get("alert_words", [])
        SCHEDULED[:] = d.get("scheduled", [])
        BLOCK_LANG.update({int(k): v for k, v in d.get("block_lang", {}).items()})
        BOT_ON[0] = d.get("bot_on", True)
        AUTO_EXTRA[0] = d.get("auto_extra", False)
        WATCHED.update(d.get("watched", []))
        SLOW_USERS.update({int(k): v for k, v in d.get("slow_users", {}).items()})
        TEMP_ADMINS.update({(c, u): e for c, u, e in d.get("temp_admins", [])})
        REMINDERS[:] = d.get("reminders", [])
        if d.get("daily"):
            DAILY.update(d["daily"])
        HISTORY.update(d.get("history", {}))
        BOT_ADMINS.update(d.get("bot_admins", []))
        ESCALATION[0] = d.get("escalation", False)
        TASKER[0] = d.get("tasker", False)
        BLOCKED_SOURCES.update(d.get("blocked_sources", []))
        PENDING_SOURCES.update(d.get("pending_sources", {}))
        SEEN_IDENTITY.update({int(k): v for k, v in d.get("seen_identity", {}).items()})
        BIO_WATCH.update({int(k): v for k, v in d.get("bio_watch", {}).items()})
        BIO_LINK_TRACK.update(d.get("bio_link_track", {}))
        BIO_CHECKED.update({int(k): v for k, v in d.get("bio_checked", {}).items()})
        USERNAME_IDS.update(d.get("username_ids", {}))
        PENDING_BOT_ADMINS.update(d.get("pending_bot_admins", []))
        PENDING_WORD.update({int(k): v for k, v in d.get("pending_word", {}).items()})
        MSG_COUNTS.update(d.get("msg_counts", {}))
        SAME_MSG.update(d.get("same_msg", {}))
        HARVEST.update({int(k): v for k, v in d.get("harvest", {}).items()})
        HARVEST_THRESHOLD[0] = d.get("harvest_threshold", 6)
        APPEALS.update(d.get("appeals", {}))
        APPEAL_SEQ[0] = d.get("appeal_seq", 0)
        PRIVATE_STARTED.update(d.get("private_started", []))
        if d.get("last_daily_report"):
            LAST_DAILY_REPORT[0] = d["last_daily_report"]
        if d.get("last_weekly_backup"):
            LAST_WEEKLY_BACKUP[0] = d["last_weekly_backup"]
    except Exception:
        pass

load_state()

def is_bot_admin(uid):
    return uid == OWNER_ID or uid in BOT_ADMINS

def notify_admins(text, keyboard=None, parse_mode=None):
    for uid in {OWNER_ID} | BOT_ADMINS:
        if uid:
            kw = {"reply_markup": keyboard} if keyboard else {}
            if parse_mode:
                kw["parse_mode"] = parse_mode
                kw["disable_web_page_preview"] = True
            tg("sendMessage", chat_id=uid, text=text, **kw)

app = Flask(__name__)


def tg(method, **params):
    # Retry connection resets/timeouts to api.telegram.org (seen in
    # Vercel logs 2026-12-29: getChatMember/getChat/getFile resets).
    last = None
    for attempt in range(3):
        try:
            r = requests.post(f"{API}/{method}", json=params, timeout=10).json()
            if not r.get("ok"):
                print(f"TG FAIL {method}: {r.get('description', r)}", flush=True)
            return r
        except Exception as e:
            last = e
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
    msg = str(last)
    if BOT_TOKEN:
        msg = msg.replace(BOT_TOKEN, "<token>")
    print(f"TG ERROR {method} after 3 tries: {msg}", flush=True)
    return {}


ADMIN_CACHE = {}  # (chat_id, user_id) -> (is_admin, timestamp)

def is_admin(chat_id, user_id):
    hit = ADMIN_CACHE.get((chat_id, user_id))
    if hit and time.time() - hit[1] < 60:
        return hit[0]
    r = tg("getChatMember", chat_id=chat_id, user_id=user_id)
    if not r.get("ok"):
        return bool(hit and hit[0])  # never cache a failed lookup
    status = (r.get("result") or {}).get("status", "")
    result = status in ("creator", "administrator")
    ADMIN_CACHE[(chat_id, user_id)] = (result, time.time())
    return result


def profile_link(user):
    """Direct clickable profile link (HTML) instead of a displayed ID."""
    if not user:
        return "مفيش"
    name = html.escape(((user.get("first_name") or "") + " " +
                        (user.get("last_name") or "")).strip()
                       or user.get("title", "") or "البروفايل")
    if user.get("username"):
        return f'<a href="https://t.me/{user["username"]}">{name}</a>'
    if user.get("id"):
        return f'<a href="tg://user?id={user["id"]}">{name}</a>'
    return name

def approx_account_age(user_id):
    """Telegram does not expose a creation date; estimate the year from
    the sequential user ID. Very rough, always labeled تقريبي."""
    try:
        uid = int(user_id)
    except Exception:
        return "مش معروف (تقريبي)"
    table = [(100_000_000, "2013-2014"), (300_000_000, "2015"),
             (500_000_000, "2016-2017"), (700_000_000, "2018"),
             (1_000_000_000, "2019"), (1_500_000_000, "2020"),
             (2_000_000_000, "2021"), (3_000_000_000, "2022"),
             (4_000_000_000, "2023"), (5_500_000_000, "2024"),
             (7_000_000_000, "2025")]
    for limit, label in table:
        if uid < limit:
            return f"اتعمل تقريبًا سنة {label}"
    return "اتعمل تقريبًا سنة 2026 (حساب جديد)"

def escalated_seconds(base_seconds, user_id):
    """Escalation ONLY when the owner commanded تصعيد: timed mutes
    double per repeat offense (x1, x2, x4, x8), capped at 7 days."""
    if not base_seconds:
        return None
    if not ESCALATION[0]:
        return base_seconds
    prior = OFFENSES.get(user_id, 0)
    return min(base_seconds * (2 ** min(prior, 3)), 7 * 86400)

def duration_text(seconds):
    if not seconds:
        return "من غير مدة محددة (لحد قرار الإدارة)"
    if seconds < 3600:
        return f"{seconds // 60} دقيقة"
    if seconds < 86400:
        return f"{seconds // 3600} ساعة"
    return f"{seconds // 86400} يوم"

def send_mute_notice(chat_id, chat_title, user, reason, seconds,
                     message_id, appeal_id):
    """Ephemeral message visible ONLY to the muted member, replying to
    the offending message when it still exists, mentioning him by
    username or ID, with an «إلغاء الكتم» button to the bot's private
    chat. Fallback: private message if he started the bot before.
    Never a public group notice."""
    uid = user["id"]
    mention = ("@" + user["username"]) if user.get("username") else \
        (user.get("first_name") or "يا عضو")
    text = (f"🔇 {mention}، اتكتمت في {chat_title}\n"
            f"السبب: {reason}\n"
            f"المدة: {duration_text(seconds)}\n"
            f"دوس «إلغاء الكتم» لو عايز تطلب فك الكتم.")
    keyboard = {"inline_keyboard": [[{
        "text": "إلغاء الكتم",
        "url": f"https://t.me/{BOT_USERNAME}?start=unmute_{appeal_id}"}]]}
    params = {"chat_id": chat_id, "text": text, "reply_markup": keyboard,
              "ephemeral_message_parameters": {"receiver_user_id": uid}}
    if not user.get("username"):
        params["entities"] = [{"type": "text_mention", "offset": 3,
                               "length": len(mention),
                               "user": {"id": uid,
                                        "first_name": user.get("first_name", ""),
                                        "is_bot": False}}]
    if message_id:
        params["reply_parameters"] = {"message_id": message_id}
    r = tg("sendMessage", **params)
    if r.get("ok"):
        return True
    if uid in PRIVATE_STARTED:
        r = tg("sendMessage", chat_id=uid, text=text, reply_markup=keyboard)
        return bool(r.get("ok"))
    return False

def apply_mute(chat_id, chat_title, user, seconds, reason, message_id=None):
    """Restrict + record a pending appeal + member-only notice."""
    uid = user["id"]
    kw = {"chat_id": chat_id, "user_id": uid, "permissions": MUTE_PERMS}
    until = None
    if seconds:
        until = int(time.time()) + int(seconds)
        kw["until_date"] = until
    tg("restrictChatMember", **kw)
    APPEAL_SEQ[0] += 1
    appeal_id = str(APPEAL_SEQ[0])
    APPEALS[appeal_id] = {
        "chat_id": chat_id, "chat_title": chat_title, "user_id": uid,
        "user": {k: user.get(k) for k in
                 ("id", "first_name", "last_name", "username")},
        "reason": reason, "seconds": seconds, "until": until,
        "status": "pending", "created": time.time()}
    send_mute_notice(chat_id, chat_title, user, reason, seconds,
                     message_id, appeal_id)
    save_state()
    return appeal_id

def send_backup(uid):
    save_state()
    try:
        requests.post(f"{API}/sendDocument",
                      data={"chat_id": uid,
                            "caption": "🗄 نسخة احتياطية من إعدادات البوت"},
                      files={"document": ("state.json",
                                          json.dumps(build_state(),
                                                     ensure_ascii=False))},
                      timeout=30)
        return True
    except Exception:
        return False

def send_daily_report(for_date):
    d = HISTORY.get(for_date) or (DAILY if DAILY["date"] == for_date else {})
    top = sorted(OFFENSES.items(), key=lambda x: -x[1])[:5]
    top_lines = "\n".join(
        f"• {profile_link({'id': uid})}: {n} مخالفة" for uid, n in top)
    notify_admins(
        f"🗞 التقرير اليومي {for_date}\n"
        f"👥 أعضاء جدد: {d.get('joins', 0)}\n"
        f"💬 رسايل: {d.get('messages', 0)}\n"
        f"⚠️ مخالفات: {d.get('offenses', 0)}\n"
        f"🏠 الجروبات: {len(KNOWN_GROUPS)}\n"
        + (f"🏆 أكتر مخالفين:\n{top_lines}" if top_lines else ""),
        parse_mode="HTML")
    LAST_DAILY_REPORT[0] = for_date
    save_state()

def maybe_daily_weekly():
    """Lazy fallback (also driven by Vercel Cron at midnight Cairo):
    send yesterday's report once, and a weekly settings backup."""
    now = datetime.now(CAIRO)
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    if LAST_DAILY_REPORT[0] < yesterday and yesterday in HISTORY:
        send_daily_report(yesterday)
    if time.time() - LAST_WEEKLY_BACKUP[0] >= 7 * 86400:
        if send_backup(OWNER_ID):
            LAST_WEEKLY_BACKUP[0] = time.time()
            save_state()

def ocr_image_text(image_bytes):
    """OCR via OCR.space (free key in OCR_API_KEY env; shared demo key
    fallback) + QR decoding via api.qrserver.com (free, no key).
    Accuracy depends on image clarity."""
    texts = []
    try:
        r = requests.post(
            "https://api.ocr.space/parse/image",
            data={"apikey": OCR_API_KEY, "OCREngine": 2, "scale": "true",
                  "detectOrientation": "true"},
            files={"file": ("photo.jpg", image_bytes)},
            timeout=25).json()
        for res in r.get("ParsedResults") or []:
            if res.get("ParsedText"):
                texts.append(res["ParsedText"])
    except Exception as e:
        print(f"OCR ERROR: {e}", flush=True)
    try:
        r = requests.post(
            "https://api.qrserver.com/v1/read-qr-code/",
            files={"file": ("photo.jpg", image_bytes)}, timeout=15).json()
        for item in r or []:
            for sym in item.get("symbol") or []:
                if sym.get("data"):
                    texts.append(sym["data"])
    except Exception as e:
        print(f"QR ERROR: {e}", flush=True)
    return "\n".join(texts)

def check_photo_link(msg, chat_id, chat_title, sender):
    """Photo with a link/username/QR written on it: delete + report,
    no auto-mute (owner decides from the buttons)."""
    photos = msg.get("photo") or []
    if not photos:
        return False
    photo = max((p for p in photos if (p.get("file_size") or 0) <= 1_000_000),
                key=lambda p: p.get("file_size") or 0, default=photos[0])
    info = tg("getFile", file_id=photo["file_id"]).get("result") or {}
    if not info.get("file_path"):
        return False
    try:
        image = requests.get(
            f"https://api.telegram.org/file/bot{BOT_TOKEN}/{info['file_path']}",
            timeout=20).content
    except Exception:
        return False
    extracted = ocr_image_text(image)
    if not extracted or not LINK_RE.search(extracted):
        return False
    ask_owner(chat_id, chat_title, sender, "لينك مكتوب على صورة",
              f"النص اللي اتقرأ من الصورة:\n{extracted[:1000]}",
              mute=False, message_id=msg["message_id"])
    return True

HARVEST_PHRASES = [
    "كلمني خاص", "كلموني خاص", "تعالى خاص", "تعال خاص", "ابعت خاص",
    "ابعتلي خاص", "راسلني خاص", "خاص لو سمحت", "dm me", "message me",
    "send me a dm", "inbox me", "كلمني على الخاص", "على الخاص",
]
HARVEST_ASK = ["ابعت رقمك", "رقمك ايه", "رقم تليفونك", "اليوزر بتاعك",
               "ابعت اليوزر", "حسابك ايه", "واتسابك", "رقم الواتس"]

def check_harvesting(msg, chat_id, chat_title, sender, text):
    """Group-visible signs of harvesting members to DM them. The bot
    cannot see private DMs; scores visible signals over time, alerts
    privately. Owner صح/غلط feedback adjusts sensitivity."""
    # Owner order 2026-12-26: member-harvesting alert cancelled.
    return
    uid = sender["id"]
    low = normalize(text or "")
    score = 0
    evidence = []
    if any(p in low for p in HARVEST_PHRASES):
        score += 3
        evidence.append("بيطلب الكلام على الخاص")
    if any(p in low for p in HARVEST_ASK):
        score += 2
        evidence.append("بيطلب رقم/يوزر من الأعضاء")
    mentions = set(re.findall(r"@\w{4,}", text or ""))
    if len(mentions) >= 4:
        score += 3
        evidence.append(f"منشن {len(mentions)} أعضاء في رسالة واحدة")
    if not score and not mentions:
        return
    h = HARVEST.setdefault(uid, {"score": 0, "evidence": [],
                                 "mentions": [], "last_alert": 0})
    known = set(h.get("mentions", []))
    new_mentions = mentions - known
    if len(known) + len(new_mentions) >= 8 and new_mentions:
        score += 2
        evidence.append("بيجمع منشن أعضاء كتير مع الوقت")
    h["mentions"] = list(known | mentions)[-50:]
    if score:
        h["score"] = h.get("score", 0) + score
        h["evidence"] = (h.get("evidence", []) + evidence)[-5:]
    if h["score"] >= HARVEST_THRESHOLD[0] and \
            time.time() - h.get("last_alert", 0) > 6 * 3600:
        h["last_alert"] = time.time()
        h["score"] = 0
        keyboard = {"inline_keyboard": [[
            {"text": "✅ صح، ده بيجمع أعضاء",
             "callback_data": f"harvestok:{uid}:0"},
            {"text": "❌ غلط، ده عادي",
             "callback_data": f"harvestno:{uid}:0"}]]}
        notify_admins(
            f"🕸 تنبيه تجميع أعضاء في {html.escape(chat_title)}\n"
            f"👤 العضو: {profile_link(sender)}\n"
            f"🔎 العلامات: {'، '.join(h['evidence'])}\n"
            f"📝 آخر رسالة: {html.escape((text or '')[:300])}\n"
            f"(البوت ما بيشوفش الخاص بين الأعضاء، ده من علامات الجروب بس)",
            keyboard, parse_mode="HTML")
    save_state()

def check_identity_change(chat_id, sender):
    """Tease a member who changed name or photo (mention in group)."""
    uid = sender["id"]
    name = (sender.get("first_name", "") + " " +
            sender.get("last_name", "")).strip()
    seen = SEEN_IDENTITY.get(uid)
    changed = False
    if seen is None:
        SEEN_IDENTITY[uid] = {"name": name, "photo": None, "photo_checked": 0}
        seen = SEEN_IDENTITY[uid]
    elif name and seen.get("name") and name != seen["name"]:
        changed = True
        seen["name"] = name
    if time.time() - seen.get("photo_checked", 0) > 6 * 3600:
        seen["photo_checked"] = time.time()
        photos = (tg("getUserProfilePhotos", user_id=uid, limit=1)
                  .get("result") or {}).get("photos") or []
        file_id = photos[0][-1].get("file_id") if photos and photos[0] else None
        if seen.get("photo") and file_id and file_id != seen["photo"]:
            changed = True
        if file_id:
            seen["photo"] = file_id
    if changed:
        mention = ("@" + sender["username"]) if sender.get("username") else name
        params = {"chat_id": chat_id,
                  "text": f"😏 {mention} غيرت الصورة أو الاسم ليه يا حلو"}
        if not sender.get("username"):
            params["entities"] = [{"type": "text_mention", "offset": 3,
                                   "length": len(mention),
                                   "user": {"id": uid,
                                            "first_name": sender.get("first_name", ""),
                                            "is_bot": False}}]
        tg("sendMessage", **params)
    save_state()

def bio_link_detail(bio):
    links = re.findall(
        r"(?:https?://\S+|www\.\S+|t\.me/\S+|telegram\.me/\S+|"
        r"\b\w+\.(?:com|net|org|io|me|co|xyz|info|site|online)\b|@\w{4,})",
        bio, re.IGNORECASE)
    detail = f"البايو كامل: {bio}\nاللينكات: " + " ، ".join(links)
    source = None
    for link in links:
        m = re.search(r"(?:t\.me|telegram\.me)/([A-Za-z0-9_]{4,})", link)
        uname = m.group(1) if m else None
        if not uname:
            m2 = re.search(r"@([A-Za-z0-9_]{4,})", link)
            uname = m2.group(1) if m2 else None
        if uname:
            src = tg("getChat", chat_id="@" + uname).get("result", {})
            if src:
                detail += (f"\nالمصدر المباشر: {src.get('title') or src.get('first_name','')} "
                           f"(@{uname}) نوعه: {src.get('type','')}")
                source = {"type": src.get("type", "user"), "id": src.get("id"),
                          "username": uname,
                          "title": src.get("title") or src.get("first_name", "")}
            else:
                detail += f"\nالمصدر المباشر: @{uname}"
                source = {"type": "user", "id": None, "username": uname,
                          "title": uname}
    return detail, source

def bio_radar_text(chat_id, chat_title, user, message_id=None, link=""):
    """Owner's exact bio-radar format (2026-12-26): called رادار البايو,
    never تحذير. Normal violations keep the warning report."""
    name = ((user.get("first_name") or "") + " " +
            (user.get("last_name") or "")).strip()
    username = "@" + user["username"] if user.get("username") else "-"
    sep = "." * 32
    lines = [
        "🚨 [رادار البايو — 💬 رسالة ]",
        sep.strip(),
        f"👤 الاسم: {html.escape(name)}",
        f"🆔 الأيدي: {user.get('id')}",
        f"🔖 اليوزرنيم: {html.escape(username)}",
        f"💬 الجروب: {html.escape(str(chat_title))}",
    ]
    if message_id and str(chat_id).startswith("-100"):
        lines.append(
            f'📩 الرسالة: <a href="https://t.me/c/{str(chat_id)[4:]}/'
            f'{message_id}">افتح الرسالة</a>')
    lines.append(sep.strip())
    if link:
        lines.append(f"🔗 {html.escape(str(link))}")
    return "\n".join(lines)


def mention_bio_link(chat_id, user, message_id=None):
    """Owner order 2026-12-26: mention the bio-link member in the group."""
    name = ((user.get("first_name") or "") + " " +
            (user.get("last_name") or "")).strip() or "يا نجم"
    mention = "@" + user["username"] if user.get("username") else name
    text = (f"{mention} لو عايز تنشر هنا لازم تنشر بإذن من الملك نفسه، "
            f"ولو نشرت بدون إذن هتاخد حظر عام.")
    params = {"chat_id": chat_id, "text": text}
    if message_id:
        params["reply_parameters"] = {"message_id": message_id}
    if not user.get("username"):
        params["entities"] = [{"type": "text_mention", "offset": 0,
                               "length": len(mention),
                               "user": {"id": user["id"],
                                        "first_name": user.get("first_name", ""),
                                        "is_bot": False}}]
    tg("sendMessage", **params)

def track_bio_link(chat_id, user):
    BIO_LINK_TRACK.setdefault(f"{chat_id}:{user['id']}", {"msgs": 0, "mutes": 0})
    save_state()

def check_bio_link_message(chat_id, chat_title, sender, message_id):
    """Bio-link member: 1st message allowed, 2nd = 1h writing mute,
    each next message doubles the mute (2h, 4h, ...)."""
    key = f"{chat_id}:{sender['id']}"
    tr = BIO_LINK_TRACK.get(key)
    if not tr:
        return False
    tr["msgs"] = tr.get("msgs", 0) + 1
    if tr["msgs"] < 2:
        save_state()
        return False
    # Owner order 2026-12-29: no automatic mute; report and wait.
    if tr["msgs"] == 2 or tr["msgs"] % 5 == 0:
        ask_owner(chat_id, chat_title, sender,
                  "لينك في البايو وبعت رسايل", "",
                  mute=False, message_id=message_id)
    save_state()
    return True

def check_bio_on_message(chat_id, chat_title, sender, message_id=None):
    """Members who joined before the bot / were missed at join: check
    the bio when they speak (throttled to once per 6h per member).
    Link found = bio-radar report + tracking; this message counts as
    the allowed first message."""
    uid = sender["id"]
    if f"{chat_id}:{uid}" in BIO_LINK_TRACK:
        return False
    if time.time() - BIO_CHECKED.get(uid, 0) < 6 * 3600:
        return False
    BIO_CHECKED[uid] = time.time()
    info = tg("getChat", chat_id=uid).get("result", {}) or {}
    bio = info.get("bio", "") or ""
    if LINK_RE.search(bio):
        detail, source = bio_link_detail(bio)
        track_bio_link(chat_id, sender)
        BIO_LINK_TRACK[f"{chat_id}:{uid}"]["msgs"] = 1
        ask_owner(chat_id, chat_title, sender,
                  "لينك في البايو", detail, mute=False, ban=False,
                  message_id=message_id, source=source)
        mention_bio_link(chat_id, sender, message_id)
        save_state()
        return True
    save_state()
    return False

def check_bio_watch(chat_id, chat_title, sender, message_id=None):
    """Close monitoring of hidden/empty-bio members: re-check the bio
    on their messages (throttled to once a minute per member), plus
    personal channel and name links. Bio link appearing later =
    immediate ban + report."""
    uid = sender["id"]
    watch = BIO_WATCH.get(uid)
    if not watch:
        return False
    if time.time() - watch.get("last_check", 0) < 60:
        return False
    watch["last_check"] = time.time()
    info = tg("getChat", chat_id=uid).get("result", {}) or {}
    bio = info.get("bio", "") or ""
    if LINK_RE.search(bio):
        detail, source = bio_link_detail(bio)
        track_bio_link(chat_id, sender)
        ask_owner(chat_id, chat_title, sender,
                  "لينك ظهر في البايو بعد الدخول", detail,
                  mute=False, ban=False, source=source, message_id=message_id)
        mention_bio_link(chat_id, sender, message_id)
        BIO_WATCH.pop(uid, None)
        save_state()
        return True
    personal = info.get("personal_chat") or {}
    if personal.get("username") and not watch.get("alerted_personal"):
        watch["alerted_personal"] = True
        notify_admins(bio_radar_text(chat_id, chat_title, sender, message_id=message_id, link="https://t.me/" + personal["username"]), parse_mode="HTML")
    name = (sender.get("first_name", "") + " " +
            sender.get("last_name", "")).strip()
    if LINK_RE.search(name) and not watch.get("alerted_name"):
        watch["alerted_name"] = True
        notify_admins(bio_radar_text(chat_id, chat_title, sender, message_id=message_id, link=name), parse_mode="HTML")
    save_state()
    return False

@app.after_request
def _persist(response):
    if request.path == "/webhook" and request.method == "POST":
        save_state()
    return response



# ===== Arabic commands only (no English) =====
AR_COMMANDS = {
    "حظر": "ban", "فك_حظر": "unban", "طرد": "kick", "كتم": "mute",
    "فك_كتم": "unmute", "تحذير": "warn", "شيل_تحذير": "unwarn",
    "حظر_صامت": "sban", "حظر_ومسح": "dban", "معلومات": "info",
    "مسح": "del", "تثبيت": "pin", "شيل_تثبيت": "unpin",
    "مشرف": "promote", "شيل_مشرف": "demote", "مشرف_مؤقت": "tempadmin",
    "لقب": "title", "قائمة_بيضاء": "whitelist", "شيل_بيضاء": "unwhitelist",
    "مراقبة": "watch", "وقف_مراقبة": "unwatch", "تبطيء": "slowuser",
    "شيل_تبطيء": "unslowuser", "وضع_بطيء": "slowmode", "تنظيف": "clean",
    "منع": "block", "سماح": "unblock", "قفل_لغة": "blocklang",
    "اسم": "setname", "وصف": "setdesc", "رابط": "link", "دعوة": "invitelink",
    "المشرفين": "admins", "الأعضاء": "members", "وضع_القوانين": "setrules",
    "القوانين": "rules", "ترحيب": "setwelcome", "وداع": "setgoodbye",
    "حفظ": "save", "رد_تلقائي": "trigger", "شيل_رد": "deltrigger",
    "تصويت": "poll", "النشطين": "active", "سحب": "raffle",
    "تصويت_كتم": "voteban", "نقاطي": "points", "سمعتي": "rep",
    "بلاغ": "report", "ايدي": "id", "نرد": "dice",
    "جروباتي": "groups", "احصائيات": "stats",
    "هات_القديم_كله": "allstats", "هات_شغل_امبارح": "yesterday",
    "ضيف_أدمن": "addbotadmin", "شيل_أدمن": "delbotadmin", "الأدمنز": "botadmins",
    "بث": "broadcast",
    "بث_مثبت": "broadcastpin", "بث_صامت": "broadcastsilent",
    "قول": "say", "جدولة": "schedule", "فكرني": "remind",
    "كلمة_تنبيه": "alertword", "ضيف_كلمة": "addword",
    "شيل_كلمة": "delword", "الكلمات": "words", "المخالفين": "top",
    "ملخص": "digest", "حالة": "ping", "نسخة": "backup",
    "تصدير": "export", "اوامر": "help", "الأوامر": "help", "قفل": "lock", "فتح": "unlock", "ايقاف": "off", "تشغيل": "on", "تفعيل_الحماية": "autoon", "تعطيل_الحماية": "autooff",
    "تصعيد": "escalate", "وقف_تصعيد": "escalateoff", "شغل_تاسكر": "taskeron", "اقفل_تاسكر": "taskeroff",
}

# Short/easy aliases: same command, simpler word. Old words keep working.
AR_COMMANDS.update({
    "احظر": "ban", "اكتم": "mute", "اطرد": "kick", "حذر": "warn",
    "امسح": "del", "ثبت": "pin", "شيل_التثبيت": "unpin",
    "معلوماته": "info", "مين_ده": "info", "راقب": "watch", "وقف_المراقبة": "unwatch",
    "ابيض": "whitelist", "شيل_ابيض": "unwhitelist", "بطئه": "slowuser",
    "شيل_البطء": "unslowuser", "نضف": "clean", "امنع": "block", "اسمح": "unblock",
    "غير_الاسم": "setname", "غير_الوصف": "setdesc", "هات_الرابط": "link",
    "هات_دعوة": "invitelink", "مين_المشرفين": "admins", "عدد_الأعضاء": "members",
    "حط_القوانين": "setrules", "حط_ترحيب": "setwelcome", "حط_وداع": "setgoodbye",
    "احفظ": "save", "شيل_الرد": "deltrigger",
    "اعمل_تصويت": "poll", "مين_النشطين": "active", "اعمل_سحب": "raffle",
    "جروبات": "groups", "احصا": "stats", "القديم": "allstats", "امبارح": "yesterday",
    "ابعت_للكل": "broadcast", "نبهني": "remind", "فكرني_ب": "remind",
    "زود_كلمة": "addword", "امسح_كلمة": "delword", "هات_الكلمات": "words",
    "ضيف_كلمه": "addword", "شيل_كلمه": "delword", "زود_كلمه": "addword",
    "مين_المخالفين": "top", "هات_الملخص": "digest", "انت_شغال": "ping",
    "هات_نسخة": "backup", "اقفل": "lock", "افتح": "unlock",
    "وقف_البوت": "off", "شغل_البوت": "on", "شغل_الحماية": "autoon",
    "وقف_الحماية": "autooff", "شيل_ادمن": "delbotadmin", "ضيف_ادمن": "addbotadmin", "الادمنز": "botadmins",
    "مين_الأدمنز": "botadmins",
})
AR_MEDIA = {"ملصقات": "sticker", "صور": "photo", "فيديو": "video",
            "صوت": "voice", "متحرك": "animation", "ملفات": "document",
            "جهات": "contact", "موقع": "location", "استطلاع": "poll",
            "نرد": "dice"}
AR_LANG = {"انجليزي": "english", "عربي": "arabic", "ايقاف": "off"}

def translate_command(msg):
    """Arabic commands only, with or without slash. English ignored.
    Two-word commands work too: فك حظر = فك_حظر."""
    text = (msg.get("text") or "").strip()
    if text.startswith("/"):
        text = text[1:]
    words = text.split()
    if not words:
        return True
    # try three-word command first, then two, then one word
    for n in (3, 2, 1):
        if len(words) >= n:
            key = "_".join(words[:n]).split("@")[0]
            if key in AR_COMMANDS:
                cmd = AR_COMMANDS[key]
                rest = " ".join(words[n:]).strip()
                if cmd in ("block", "unblock") and rest in AR_MEDIA:
                    rest = AR_MEDIA[rest]
                if cmd == "blocklang" and rest in AR_LANG:
                    rest = AR_LANG[rest]
                msg["text"] = "/" + cmd + ((" " + rest) if rest else "")
                return True
    # English slash-command: ignore completely
    if (msg.get("text") or "").startswith("/"):
        return False
    return True

TASKER_STRONG = ("يفوخ", "ارضعه", "ارضعك", "منو يجي", "مين يجي",
                 "نسولف", "ندردش", "ضايجه", "ضايقة", "عاوزه جروب",
                 "عايزه جروب", "عاوزة جروب", "شات كام", "بلحمام",
                 "هلو حياتي", "تعال خاص", "تعالي خاص", "كلمني خاص",
                 "كلميني خاص", "ابعت خاص", "ابعتي خاص", "خاص يا")
TASKER_WEAK = ("حياتي", "ضايج", "ملل", "زهقان", "وحيد", "وحدة",
               "دردشة", "سولف", "تعارف", "خاص")
def tasker_hit(text):
    t = normalize(text or "")
    t = re.sub(r"\s+", " ", t)
    if any(p in t for p in TASKER_STRONG):
        return True
    return sum(1 for p in TASKER_WEAK if p in t) >= 2

def banned_hit(text):
    # Whole-word matching only: «لبن» must not fire inside «البنات».
    # Still catches Arabic prefixes (اللبن / واللبن) and spaced letters (ل ب ن).
    tokens = re.findall(r"[\w\u0600-\u06FF]+", normalize(text or ""))
    prefixes = ("وال", "بال", "كال", "فال", "لل", "ال", "و", "ب", "ل", "ف", "ك")
    def variants(tok):
        yield tok
        for p in prefixes:
            if tok.startswith(p) and len(tok) > len(p):
                yield tok[len(p):]
    for w in BANNED_WORDS:
        if not w:
            continue
        wtoks = re.findall(r"[\w\u0600-\u06FF]+", normalize(w))
        if not wtoks:
            continue
        n = len(wtoks)
        for i in range(len(tokens) - n + 1):
            if all(wtoks[j] in variants(tokens[i + j]) for j in range(n)):
                return w
        # Spaced-out letters: ل ب ن / ل.ب.ن
        target = "".join(wtoks)
        if len(target) > 1:
            run = ""
            for tok in tokens:
                if len(tok) == 1:
                    run += tok
                    if run.endswith(target):
                        return w
                else:
                    run = ""
    return None

def ask_owner(chat_id, chat_title, user, reason, detail, mute=True,
              message_id=None, mute_seconds=None, ban=False, source=None,
              notice_message_id="same"):
    if not OWNER_ID or not user.get("id") or is_admin(chat_id, user["id"]):
        return
    detail = str(detail)[:3000]
    # Owner order 2026-12-29: NEVER act automatically. Report only,
    # privately, and wait for his decision from the buttons.
    status = "ما اتعملش أي حاجة، مستني قرارك"
    OFFENSES[user["id"]] = OFFENSES.get(user["id"], 0) + 1
    DAILY["offenses"] += 1
    username = "@" + user["username"] if user.get("username") else "مفيش يوزر"
    total_msgs = MSG_COUNTS.get(f"{chat_id}:{user['id']}", 0)
    _cached = MSG_CACHE.get((chat_id, message_id)) if message_id else None
    _mtxt = (_cached[1] if _cached else detail or "").strip()
    same_msgs = 1
    if _mtxt:
        import hashlib as _hl2
        _h2 = _hl2.md5(normalize(_mtxt).encode()).hexdigest()[:12]
        same_msgs = SAME_MSG.get(f"{chat_id}:{user['id']}:{_h2}", 1)
    save_state()
    now = datetime.now(CAIRO).strftime("%Y-%m-%d %H:%M")
    if "بايو" in str(reason):
        links = re.findall(r"(?:https?://\S+|t\.me/\S+|telegram\.me/\S+|@\w{4,})", detail)
        text = bio_radar_text(chat_id, chat_title, user,
                              message_id=message_id,
                              link=links[0] if links else "")
    else:
        text = (
        f"⚠️ مخالفة جديدة ({status})\n"
        f"🏠 الجروب: {html.escape(str(chat_title))}\n"
        f"👤 الاسم: {html.escape(((user.get('first_name') or '') + ' ' + (user.get('last_name') or '')).strip())}\n"
        f"🆔 الأيدي: {user['id']}\n"
        f"🔗 البروفايل: {profile_link(user)}\n"
        f"🆔 اليوزر: {html.escape(username)}\n"
        f"🕐 الوقت: {now} (القاهرة)\n"
        f"📌 السبب: {html.escape(str(reason))}\n"
        f"🔢 دي المخالفة رقم: {OFFENSES[user['id']]}\n"
        f"📨 رسايله في الجروب لحد دلوقتي: {total_msgs}\n"
        f"🔁 نفس الرسالة دي بعتها: {same_msgs} مرة\n"
        f"📝 التفاصيل: {html.escape(detail)}\n"
        f"🎂 الحساب: {approx_account_age(user['id'])} (تقريبي)\n\n"
        "تختار إيه؟"
        )
    if not detail and message_id:
        cached = MSG_CACHE.get((chat_id, message_id))
        if cached:
            detail = cached[1]
            text = text.replace("📝 التفاصيل: \n", f"📝 التفاصيل: {html.escape(detail[:1000])}\n")
    base = f"{chat_id}:{user['id']}"
    # Owner's order 2026-12-26: report buttons are ONLY these three.
    # waitlist = exempt forever, bot acts as if it does not see him.
    keyboard = {
        "inline_keyboard": [
            [
                {"text": "حظر عام", "callback_data": f"banglobal:{base}:{message_id or 0}"},
                {"text": "كتم عام", "callback_data": f"muteglobal:{base}"},
            ],
            [
                {"text": "تجاهل", "callback_data": f"ignore:{base}"},
            ],
            [
                {"text": "white list", "callback_data": f"waitlist:{base}"},
            ],
        ]
    }
    # Owner order 2026-12-29: jump-to-message button on every report.
    # The report text already carries the full message, so even if the
    # message is deleted later (Bot API cannot read Recent Actions),
    # the owner still sees exactly what was said.
    if message_id:
        # Send the owner an exact copy first, so he can see it even
        # after deletion. Fails silently if already deleted; the
        # report text still carries the full message.
        tg("copyMessage", chat_id=OWNER_ID, from_chat_id=chat_id,
           message_id=message_id)
        row = []
        if str(chat_id).startswith("-100"):
            row.append({"text": "روح للرسالة",
                        "url": f"https://t.me/c/{str(chat_id)[4:]}/{message_id}"})
        row.append({"text": "مسح الرسالة",
                    "callback_data": f"delmsg:{chat_id}:{message_id}"})
        keyboard["inline_keyboard"].append(row)
    notify_admins(text, keyboard, parse_mode="HTML")


def handle_callback(cb):
    if not is_bot_admin((cb.get("from") or {}).get("id")):
        return
    parts = (cb.get("data") or "").split(":")
    if len(parts) not in (3, 4):
        return
    try:
        action, chat_id, user_id = parts[0], int(parts[1]), int(parts[2])
        group_msg_id = int(parts[3]) if len(parts) == 4 else 0
    except ValueError:
        return
    msg = cb.get("message") or {}

    if action == "showmsg":
        cached = MSG_CACHE.get((chat_id, user_id))
        body = cached[1] if cached else "نص الرسالة موجود في التقرير اللي فوق"
        tg("sendMessage", chat_id=(cb.get("from") or {}).get("id"),
           text=f"📝 نص الرسالة المحذوفة:\n{body[:3000]}")
        tg("answerCallbackQuery", callback_query_id=cb.get("id"), text="✅")
        return
    if action == "delmsg":
        tg("deleteMessage", chat_id=chat_id, message_id=user_id)
        tg("answerCallbackQuery", callback_query_id=cb.get("id"),
           text="✅ الرسالة اتمسحت")
        return
    if action in ("appealok", "appealno"):
        appeal = APPEALS.get(str(chat_id))
        if not appeal or appeal.get("status") != "appealed":
            tg("answerCallbackQuery", callback_query_id=cb.get("id"),
               text="الطلب ده اتقفل خلاص")
            return
        if action == "appealok":
            appeal["status"] = "accepted"
            tg("restrictChatMember", chat_id=appeal["chat_id"],
               user_id=appeal["user_id"], permissions=FULL_PERMS)
            tg("sendMessage", chat_id=appeal["user_id"],
               text="✅ طلب إلغاء الكتم اتقبل، اتفك الكتم عنك في الجروب")
            label = "✅ اتقبل واتفك الكتم"
        else:
            appeal["status"] = "rejected"
            tg("sendMessage", chat_id=appeal["user_id"],
               text="❌ طلب إلغاء الكتم اترفض، الكتم مكمل لحد ما يخلص")
            label = "❌ اترفض والكتم مكمل"
        save_state()
        tg("answerCallbackQuery", callback_query_id=cb.get("id"), text=label)
        if msg.get("message_id"):
            tg("editMessageText", chat_id=(cb.get("from") or {}).get("id"),
               message_id=msg["message_id"],
               text=(msg.get("text", "") + "\n\n" + label))
        return
    if action in ("harvestok", "harvestno"):
        if action == "harvestok":
            HARVEST_THRESHOLD[0] = max(3, HARVEST_THRESHOLD[0] - 1)
            label = "✅ اتسجلت صح، الحساسية زادت"
        else:
            HARVEST_THRESHOLD[0] = min(15, HARVEST_THRESHOLD[0] + 2)
            label = "👌 اتسجلت غلط، الحساسية قلت"
        HARVEST.pop(chat_id, None)
        save_state()
        tg("answerCallbackQuery", callback_query_id=cb.get("id"), text=label)
        if msg.get("message_id"):
            tg("editMessageText", chat_id=(cb.get("from") or {}).get("id"),
               message_id=msg["message_id"],
               text=(msg.get("text", "") + "\n\n" + label))
        return
    if action == "bansrc":
        source = PENDING_SOURCES.get(f"{chat_id}:{user_id}") or {}
        BLOCKED_SOURCES.add(user_id)
        if source.get("type") in ("private", "user") or user_id > 0:
            for gid in KNOWN_GROUPS | {chat_id}:
                tg("banChatMember", chat_id=gid, user_id=user_id)
            label = "🚫 المصدر اتحظر من الجروب وكل الجروبات المعروفة، وأي تحويل منه هيتمسح"
        else:
            label = ("🚫 المصدر اتحط في المحظورين: أي تحويل منه بعد كده "
                     "هيتمسح ويتبلغ عنه (تيليجرام ما يسمحش بحظر قناة/جروب نفسه)")
        save_state()
        tg("answerCallbackQuery", callback_query_id=cb.get("id"), text="✅")
        if msg.get("message_id"):
            tg("editMessageText", chat_id=(cb.get("from") or {}).get("id"),
               message_id=msg["message_id"],
               text=(msg.get("text", "") + "\n\n" + label))
        return
    if action in ("bcsend", "bccancel"):
        bc = PENDING_BC.pop((cb.get("from") or {}).get("id"), None)
        if action == "bccancel" or not bc:
            tg("answerCallbackQuery", callback_query_id=cb.get("id"),
               text="اتلغى")
            return
        ok, fail = [], []
        for gid in KNOWN_GROUPS:
            if bc["copy_id"]:
                r = tg("copyMessage", chat_id=gid, from_chat_id=(cb.get("from") or {}).get("id"),
                       message_id=bc["copy_id"],
                       disable_notification=bc["silent"])
            else:
                r = tg("sendMessage", chat_id=gid, text=bc["text"],
                       disable_notification=bc["silent"])
            mid = (r.get("result") or {}).get("message_id")
            if r.get("ok") and mid:
                ok.append(GROUP_NAMES.get(gid, str(gid)))
                if bc["pin"]:
                    tg("pinChatMessage", chat_id=gid, message_id=mid,
                       disable_notification=True)
            else:
                fail.append(GROUP_NAMES.get(gid, str(gid)))
        tg("answerCallbackQuery", callback_query_id=cb.get("id"), text="✅ اتبعت")
        tg("sendMessage", chat_id=OWNER_ID,
           text=f"📢 البث خلص\n✅ وصل: {len(ok)}"
                + ("\n" + "\n".join("• " + g for g in ok) if ok else "")
                + (f"\n❌ فشل: {len(fail)}\n"
                   + "\n".join("• " + g for g in fail) if fail else ""))
        return

    labels = {
        "ban1h": "✅ اتحظر ساعة",
        "ban1d": "✅ اتحظر يوم",
        "ban7d": "✅ اتحظر أسبوع",
        "banperm": "✅ اتحظر حظر دائم",
        "banglobal": "✅ اتحظر من كل الجروبات ورسالته اتمسحت",
        "mute1h": "🔇 اتكتم ساعة",
        "mute1d": "🔇 اتكتم يوم",
        "muteglobal": "🔇 اتكتم كتم عام في كل الجروبات",
        "ignore": "👌 تم التجاهل، ما اتعملش حاجة",
        "waitlist": "✅ اتحط في white list، البوت مش هيشوفه بعد كده",
    }
    durations = {"ban1h": 3600, "ban1d": 86400, "ban7d": 7 * 86400}
    mute_durations = {"mute1h": 3600, "mute1d": 86400}
    if action in durations:
        tg("banChatMember", chat_id=chat_id, user_id=user_id,
           until_date=int(time.time()) + durations[action])
    elif action == "banperm":
        tg("banChatMember", chat_id=chat_id, user_id=user_id)
    elif action == "banglobal":
        for gid in KNOWN_GROUPS | {chat_id}:
            tg("banChatMember", chat_id=gid, user_id=user_id)
        if group_msg_id:
            tg("deleteMessage", chat_id=chat_id, message_id=group_msg_id)
    elif action in mute_durations:
        apply_mute(chat_id, GROUP_NAMES.get(chat_id, "الجروب"),
                   {"id": user_id}, mute_durations[action],
                   "قرار الإدارة من تقرير المخالفة")
    elif action == "muteglobal":
        for gid in KNOWN_GROUPS | {chat_id}:
            tg("restrictChatMember", chat_id=gid, user_id=user_id,
               permissions=MUTE_PERMS)
        apply_mute(chat_id, GROUP_NAMES.get(chat_id, "الجروب"),
                   {"id": user_id}, None, "كتم عام بقرار الإدارة")
    elif action == "waitlist":
        # Exempt forever from every protection/alert, in all groups.
        WHITELIST.add(user_id)
        BIO_WATCH.pop(user_id, None)
        BIO_LINK_TRACK.pop(f"{chat_id}:{user_id}", None)
        tg("restrictChatMember", chat_id=chat_id, user_id=user_id,
           permissions=FULL_PERMS)
        for appeal in APPEALS.values():
            if appeal.get("chat_id") == chat_id and \
                    appeal.get("user_id") == user_id and \
                    appeal.get("status") in ("pending", "appealed"):
                appeal["status"] = "closed"
        save_state()
    elif action == "ignore":
        tg("restrictChatMember", chat_id=chat_id, user_id=user_id,
           permissions=FULL_PERMS)
        for appeal in APPEALS.values():
            if appeal.get("chat_id") == chat_id and \
                    appeal.get("user_id") == user_id and \
                    appeal.get("status") in ("pending", "appealed"):
                appeal["status"] = "closed"

    tg("answerCallbackQuery", callback_query_id=cb.get("id"),
       text=labels.get(action, "تم"))
    if msg.get("message_id"):
        tg("editMessageText", chat_id=(cb.get("from") or {}).get("id"), message_id=msg["message_id"],
           text=(msg.get("text", "") + "\n\n" + labels.get(action, "")))


def promote_owner(chat_id):
    # Make the bot's owner an admin in this group.
    tg("promoteChatMember", chat_id=chat_id, user_id=OWNER_ID,
       can_change_info=True, can_delete_messages=True,
       can_invite_users=True, can_restrict_members=True,
       can_pin_messages=True, can_promote_members=True,
       can_manage_chat=True, can_manage_video_chats=True)


@app.route("/", methods=["GET"])
def home():
    return "Bot is running."


@app.route("/setup", methods=["GET"])
def setup():
    # When a secret is configured, /setup must not be publicly usable:
    # require it via ?secret=... or the X-Setup-Secret header.
    if WEBHOOK_SECRET:
        given = (request.args.get("secret")
                 or request.headers.get("X-Setup-Secret") or "")
        if not hmac.compare_digest(given, WEBHOOK_SECRET):
            return "forbidden", 403
    # Visit this page once to connect Telegram to this app.
    url = request.host_url.rstrip("/") + "/webhook"
    params = {"url": url,
              "allowed_updates": ["message", "edited_message", "callback_query", "my_chat_member", "chat_join_request"]}
    if WEBHOOK_SECRET:
        params["secret_token"] = WEBHOOK_SECRET
    r = tg("setWebhook", **params)
    return f"Webhook set to {url}: {r.get('description', r)}"


@app.route("/cron/daily", methods=["GET"])
def cron_daily():
    # Vercel Cron (Hobby: once a day, within the scheduled hour, UTC).
    # 0 22 * * * UTC = midnight Cairo in winter (UTC+2); summer 01:00.
    if not CRON_SECRET or request.headers.get(
            "Authorization") != f"Bearer {CRON_SECRET}":
        return "forbidden", 403
    today = datetime.now(CAIRO).strftime("%Y-%m-%d")
    if DAILY["date"] and DAILY["date"] < today:
        HISTORY[DAILY["date"]] = {
            "joins": DAILY["joins"], "offenses": DAILY["offenses"],
            "messages": DAILY["messages"]}
        DAILY.update({"date": today, "joins": 0, "offenses": 0,
                      "messages": 0})
    maybe_daily_weekly()
    save_state()
    return "ok"

@app.route("/webhook", methods=["POST"])
def webhook():
    if WEBHOOK_SECRET and request.headers.get(
            "X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        return "forbidden", 403
    update = request.get_json(silent=True) or {}

    # Dedup: Telegram retries must not duplicate reports/actions.
    uid = update.get("update_id")
    if isinstance(uid, int):
        if uid in SEEN_SET:
            return "ok"
        if len(SEEN_UPDATES) == SEEN_UPDATES.maxlen:
            SEEN_SET.discard(SEEN_UPDATES[0])
        SEEN_UPDATES.append(uid)
        SEEN_SET.add(uid)

    _m = update.get("message") or {}
    _chat = _m.get("chat") or {}
    _from = _m.get("from") or {}
    if _chat.get("type") in ("group", "supergroup") and _from.get("id") \
            and not _from.get("is_bot"):
        _k = f"{_chat['id']}:{_from['id']}"
        MSG_COUNTS[_k] = MSG_COUNTS.get(_k, 0) + 1
        _txt = (_m.get("text") or _m.get("caption") or "").strip()
        if _txt:
            import hashlib as _hl
            _h = _hl.md5(normalize(_txt).encode()).hexdigest()[:12]
            _sk = f"{_k}:{_h}"
            SAME_MSG[_sk] = SAME_MSG.get(_sk, 0) + 1
            if len(SAME_MSG) > 5000:
                SAME_MSG.pop(next(iter(SAME_MSG)))
    _m = update.get("message") or update.get("edited_message") or {}
    for _u in [_m.get("from") or {}] + list(_m.get("new_chat_members") or []):
        if _u.get("username") and _u.get("id"):
            USERNAME_IDS[_u["username"].lower()] = _u["id"]
            if _u["username"].lower() in PENDING_BOT_ADMINS:
                PENDING_BOT_ADMINS.discard(_u["username"].lower())
                BOT_ADMINS.add(_u["id"])
                tg("sendMessage", chat_id=OWNER_ID,
                   text=f"✅ @{_u['username']} بقى أدمن في البوت")
                tg("sendMessage", chat_id=_u["id"],
                   text="✅ بقيت أدمن في البوت، التقارير هتوصلك هنا والأوامر شغالة معاك")
                save_state()

    # Master switch: when off, NOTHING runs (callbacks, promotion,
    # join requests, protections) except the owner's تشغيل.
    if not BOT_ON[0]:
        m = update.get("message") or {}
        words = (m.get("text") or "").strip().lstrip("/").split()
        is_on = bool(words) and AR_COMMANDS.get(
            "_".join(words[:2])) == "on" or (
            bool(words) and AR_COMMANDS.get(words[0]) == "on")
        if is_on and (m.get("from") or {}).get("id") == OWNER_ID:
            BOT_ON[0] = True
            tg("sendMessage", chat_id=OWNER_ID, text="✅ البوت اشتغل")
        return "ok"

    if "callback_query" in update:
        handle_callback(update["callback_query"])
        return "ok"

    # Bot added to a group / made admin: promote the owner there
    if "my_chat_member" in update:
        mcm = update["my_chat_member"]
        mchat = mcm.get("chat") or {}
        old = mcm.get("old_chat_member") or {}
        new = mcm.get("new_chat_member") or {}
        status = new.get("status")
        if mchat.get("id") and mchat.get("type") in ("group", "supergroup"):
            title = mchat.get("title") or "جروب بدون اسم"
            if status in ("left", "kicked"):
                notify_admins(
                    f"🚨 البوت اتشال من جروب «{title}» "
                    f"(الحالة الجديدة: {status})")
                KNOWN_GROUPS.discard(mchat["id"])
                return "ok"
            KNOWN_GROUPS.add(mchat["id"])
            GROUP_NAMES[mchat["id"]] = title
            if old.get("status") == "administrator" and \
                    status != "administrator":
                notify_admins(
                    f"🚨 صلاحيات البوت اتسحبت في جروب «{title}» "
                    f"(بقى: {status})")
            elif status == "administrator":
                lost = [k for k in ("can_delete_messages",
                                    "can_restrict_members",
                                    "can_pin_messages",
                                    "can_promote_members")
                        if old.get(k) and not new.get(k)]
                if lost:
                    notify_admins(
                        f"🚨 صلاحيات البوت قلت في جروب «{title}»: "
                        + "، ".join(lost))
            if OWNER_ID and status in ("member", "administrator"):
                promote_owner(mchat["id"])
        return "ok"

    # Join requests: screen bio before approving
    if "chat_join_request" in update:
        jr = update["chat_join_request"]
        jchat = jr.get("chat") or {}
        juser = jr.get("from") or {}
        if not jchat.get("id") or not juser.get("id"):
            return "ok"
        # Owner / whitelist are exempt from screening.
        if juser["id"] == OWNER_ID or juser["id"] in WHITELIST:
            tg("approveChatJoinRequest", chat_id=jchat["id"],
               user_id=juser["id"])
            return "ok"
        r = tg("getChat", chat_id=juser["id"])
        info = r.get("result") if isinstance(r, dict) else None
        if not r.get("ok") or not isinstance(info, dict):
            # Could not check the bio: never auto-approve blind.
            # Leave the request pending and tell the owner.
            if OWNER_ID:
                tg("sendMessage", chat_id=OWNER_ID,
                   text=f"🚪 طلب دخول {juser.get('first_name','')} "
                        f"لـ {jchat.get('title','')} ما قدرتش أفحص البايو، "
                        f"سبته معلّق لحد ما تقرر بنفسك.")
            return "ok"
        bio = info.get("bio", "") or ""
        if LINK_RE.search(bio):
            tg("declineChatJoinRequest", chat_id=jchat["id"],
               user_id=juser["id"])
            if OWNER_ID:
                tg("sendMessage", chat_id=OWNER_ID,
                   text=f"🚪 رفضت طلب دخول {juser.get('first_name','')} "
                        f"لـ {jchat.get('title','')} عشان لينك في البايو: {bio}")
        else:
            tg("approveChatJoinRequest", chat_id=jchat["id"],
               user_id=juser["id"])
        return "ok"

    if "edited_message" in update:
        em = update["edited_message"] or {}
        echat = em.get("chat") or {}
        esender = em.get("from") or {}
        old = MSG_CACHE.get((echat.get("id"), em.get("message_id")))
        new_text = em.get("text") or em.get("caption") or ""
        if new_text:
            MSG_CACHE[(echat.get("id"), em.get("message_id"))] = (
                esender.get("first_name", ""), new_text)
        # Always-on protections apply to edits too: a message edited
        # INTO a banned word/phone must not slip through. Banned word
        # stays report-first (no delete/mute) per the owner's rule.
        if (echat.get("type") in ("group", "supergroup") and esender.get("id")
                and not esender.get("is_bot")
                and esender.get("id") != OWNER_ID
                and esender.get("id") not in WHITELIST and new_text):
            etitle = echat.get("title") or "جروب بدون اسم"
            hit = banned_hit(new_text)
            if hit:
                ask_owner(echat["id"], etitle, esender,
                          f"كلمة ممنوعة بعد تعديل الرسالة: {hit}",
                          new_text, mute=False,
                          message_id=em.get("message_id"))
                return "ok"
            if re.search(r"(\+?\d[\d\s\-]{8,}\d)", new_text) \
                    and not is_admin(echat["id"], esender["id"]):
                ask_owner(echat["id"], etitle, esender,
                          "رقم تليفون بعد تعديل الرسالة", new_text[:200],
                          mute_seconds=900, message_id=em.get("message_id"), notice_message_id=None)
                return "ok"
            if AUTO_EXTRA[0] and MSG_LINK_RE.search(new_text) \
                    and not is_admin(echat["id"], esender["id"]):
                ask_owner(echat["id"], etitle, esender,
                          "لينك بعد تعديل الرسالة", new_text[:200], message_id=em.get("message_id"))
                return "ok"
        # Extra protection: report before/after to the owner
        if AUTO_EXTRA[0] and old and OWNER_ID \
                and esender.get("id") != OWNER_ID:
            tg("sendMessage", chat_id=OWNER_ID,
               text=f"✏️ رسالة اتعدلت في {echat.get('title', '')}\n"
                    f"من: {esender.get('first_name', '')} "
                    f"(@{esender.get('username', 'مفيش')})\n"
                    f"قبل: {old[1]}\nبعد: {new_text}")
        return "ok"

    msg = update.get("message") or {}
    raw_text = (msg.get("text") or "").strip()
    is_command = raw_text.startswith("/") or \
        "_".join(raw_text.split()[:2]) in AR_COMMANDS or \
        (raw_text.split() and raw_text.split()[0] in AR_COMMANDS)
    sender_id = (msg.get("from") or {}).get("id")
    if raw_text == "/start" and sender_id == OWNER_ID \
            and (msg.get("chat") or {}).get("type") == "private":
        tg("sendMessage", chat_id=OWNER_ID,
           text="أهلًا بيك 👋 البوت شغال. اكتب جروباتي أو احصائيات أو ملخص، "
                "وكل الأوامر بالعربي.")
        return "ok"
    # Muted-member appeal entry (private): /start unmute_<appeal_id>
    if (msg.get("chat") or {}).get("type") == "private" and sender_id:
        PRIVATE_STARTED.add(sender_id)
        if raw_text.startswith("/start unmute_"):
            appeal_id = raw_text[len("/start unmute_"):].strip()
            appeal = APPEALS.get(appeal_id)
            if appeal and appeal.get("user_id") == sender_id and \
                    appeal.get("status") == "pending":
                tg("sendMessage", chat_id=sender_id,
                   text=(f"🔇 أنت مكتوم في {appeal.get('chat_title','الجروب')}\n"
                         f"السبب: {appeal.get('reason','')}\n"
                         f"المدة: {duration_text(appeal.get('seconds'))}\n"
                         f"دوس الرسالة الجاهزة تحت عشان طلبك يوصل للإدارة."),
                   reply_markup={"keyboard": [[{
                       "text": "فك الكتم عني في الجروب"}]],
                       "resize_keyboard": True, "one_time_keyboard": True})
            else:
                tg("sendMessage", chat_id=sender_id,
                   text="مفيش طلب كتم مفتوح ليك دلوقتي.")
            save_state()
            return "ok"
        if raw_text == "فك الكتم عني في الجروب" and \
                not is_bot_admin(sender_id):
            pending = [(aid, a) for aid, a in APPEALS.items()
                       if a.get("user_id") == sender_id
                       and a.get("status") == "pending"]
            if not pending:
                tg("sendMessage", chat_id=sender_id,
                   text="مفيش طلب كتم مفتوح ليك دلوقتي.")
                return "ok"
            appeal_id, appeal = pending[-1]
            appeal["status"] = "appealed"
            keyboard = {"inline_keyboard": [[
                {"text": "قبول وفك الكتم",
                 "callback_data": f"appealok:{appeal_id}:0"},
                {"text": "رفض",
                 "callback_data": f"appealno:{appeal_id}:0"}]]}
            notify_admins(
                f"🙏 طلب إلغاء كتم\n"
                f"🏠 الجروب: {html.escape(str(appeal.get('chat_title','')) )}\n"
                f"👤 العضو: {profile_link(appeal.get('user') or {'id': sender_id})}\n"
                f"📌 سبب الكتم: {html.escape(str(appeal.get('reason','')) )}\n"
                f"⏳ المدة: {duration_text(appeal.get('seconds'))}\n"
                f"🎂 الحساب: {approx_account_age(sender_id)} (تقريبي)",
                keyboard, parse_mode="HTML")
            tg("sendMessage", chat_id=sender_id,
               text="✅ طلبك وصل للإدارة، استنى قرارهم.",
               reply_markup={"remove_keyboard": True})
            save_state()
            return "ok"
        if not is_bot_admin(sender_id):
            save_state()
            return "ok"
    # Nothing runs except by the owner's command
    if is_command and not is_bot_admin(sender_id):
        return "ok"
    if not translate_command(msg):
        return "ok"
    _m = update.get("message") or update.get("edited_message") or {}
    for _u in [_m.get("from") or {}] + list(_m.get("new_chat_members") or []):
        if _u.get("username") and _u.get("id"):
            USERNAME_IDS[_u["username"].lower()] = _u["id"]
            if _u["username"].lower() in PENDING_BOT_ADMINS:
                PENDING_BOT_ADMINS.discard(_u["username"].lower())
                BOT_ADMINS.add(_u["id"])
                tg("sendMessage", chat_id=OWNER_ID,
                   text=f"✅ @{_u['username']} بقى أدمن في البوت")
                tg("sendMessage", chat_id=_u["id"],
                   text="✅ بقيت أدمن في البوت، التقارير هتوصلك هنا والأوامر شغالة معاك")
                save_state()

    # Master switch: when off, only owner's تشغيل works
    if not BOT_ON[0] and (msg.get("text") or "").strip() != "/on":
        return "ok"
    today = datetime.now(CAIRO).strftime("%Y-%m-%d")
    if DAILY["date"] != today:
        if DAILY["date"]:
            # Archive the finished day before starting a new one
            HISTORY[DAILY["date"]] = {
                "joins": DAILY["joins"], "offenses": DAILY["offenses"],
                "messages": DAILY["messages"]}
        DAILY.update({"date": today, "joins": 0, "offenses": 0,
                      "messages": 0})
    maybe_daily_weekly()
    # Lazy sweeps: scheduled posts, reminders, temp admins
    hhmm = datetime.now(CAIRO).strftime("%H:%M")
    for job in SCHEDULED:
        if job["time"] == hhmm and job.get("sent_date") != DAILY["date"]:
            job["sent_date"] = DAILY["date"]
            for gid in KNOWN_GROUPS:
                tg("sendMessage", chat_id=gid, text=job["text"])
            save_state()
    for rem in list(REMINDERS):
        if time.time() >= rem["at"]:
            tg("sendMessage", chat_id=OWNER_ID, text="⏰ " + rem["text"])
            REMINDERS.remove(rem)
    for (cid, uid), exp in list(TEMP_ADMINS.items()):
        if time.time() >= exp:
            tg("promoteChatMember", chat_id=cid, user_id=uid,
               can_manage_chat=False, can_delete_messages=False,
               can_restrict_members=False, can_promote_members=False,
               can_change_info=False, can_invite_users=False,
               can_pin_messages=False)
            del TEMP_ADMINS[(cid, uid)]
            tg("sendMessage", chat_id=OWNER_ID,
               text="⏳ صلاحيات مشرف مؤقت انتهت واتشالت")

    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    chat_title = chat.get("title") or "جروب بدون اسم"
    if not chat_id:
        return "ok"
    if chat.get("type") in ("group", "supergroup"):
        KNOWN_GROUPS.add(chat_id)
        GROUP_NAMES[chat_id] = chat_title

    # Owner control panel in private chat with the bot
    sender = msg.get("from") or {}
    text = msg.get("text") or ""
    if chat.get("type") == "private" and is_bot_admin(sender.get("id")):
        # «ضيف كلمة» alone: the bot asks, the next message is the word.
        _pw = PENDING_WORD.get(sender.get("id"))
        if _pw and time.time() <= _pw.get("until", 0) and \
                text.strip() and not text.strip().startswith("/"):
            PENDING_WORD.pop(sender["id"], None)
            w = text.strip()
            if w in ("إلغاء", "الغاء", "إلغي", "الغي"):
                tg("sendMessage", chat_id=sender["id"], text="تمام، اتلغت.")
            elif _pw.get("action") == "del":
                if w in BANNED_WORDS:
                    BANNED_WORDS.remove(w)
                    tg("sendMessage", chat_id=sender["id"],
                       text=f"✅ اتشالت: {w}")
                else:
                    tg("sendMessage", chat_id=sender["id"],
                       text="الكلمة دي مش في الممنوعات أصلًا")
            else:
                if w not in BANNED_WORDS:
                    BANNED_WORDS.append(w)
                tg("sendMessage", chat_id=sender["id"],
                   text=f"✅ اتضافت: {w}")
            save_state()
            return "ok"
        if _pw:
            PENDING_WORD.pop(sender.get("id"), None)
        if text.strip() == "/groups":
            lines = [f"• {GROUP_NAMES.get(g, g)}" for g in KNOWN_GROUPS]
            tg("sendMessage", chat_id=sender["id"],
               text="جروباتك:\n" + ("\n".join(lines) or "لسه مفيش"))
        elif text.strip() == "/stats":
            tg("sendMessage", chat_id=sender["id"],
               text=f"📊 الجروبات: {len(KNOWN_GROUPS)}\n"
                    f"المخالفين المسجلين: {len(OFFENSES)}\n"
                    f"إجمالي المخالفات: {sum(OFFENSES.values())}")
        elif text.strip() == "/allstats":
            days = dict(HISTORY)
            if DAILY["date"]:
                days[DAILY["date"]] = DAILY
            first = min(days) if days else "لسه مفيش"
            tg("sendMessage", chat_id=sender["id"],
               text=f"🗂 القديم كله من أول يوم اتسجل ({first})\n"
                    f"الجروبات: {len(KNOWN_GROUPS)}\n"
                    f"أيام متسجلة: {len(days)}\n"
                    f"أعضاء جدد: {sum(d.get('joins', 0) for d in days.values())}\n"
                    f"رسايل: {sum(d.get('messages', 0) for d in days.values())}\n"
                    f"مخالفات: {sum(d.get('offenses', 0) for d in days.values())}\n"
                    f"المخالفين المسجلين: {len(OFFENSES)}\n"
                    f"إجمالي المخالفات المسجلة: {sum(OFFENSES.values())}")
        elif text.strip() == "/yesterday":
            yday = (datetime.now(CAIRO) - timedelta(days=1)).strftime("%Y-%m-%d")
            d = HISTORY.get(yday)
            if d:
                tg("sendMessage", chat_id=sender["id"],
                   text=f"🗞 شغل امبارح {yday}\n"
                        f"أعضاء جدد: {d.get('joins', 0)}\n"
                        f"رسايل: {d.get('messages', 0)}\n"
                        f"مخالفات: {d.get('offenses', 0)}")
            else:
                tg("sendMessage", chat_id=sender["id"],
                   text=f"مفيش سجل لامبارح ({yday})، التسجيل اليومي بدأ من النهاردة وهيظهر من بكرة.")
        elif text.strip() == "/help":
            help_parts = [
                "📋 كل الأوامر (بالعربي، من غير سلاش عادي):\n\n"
                "👤 بالرد على رسالة الشخص في الجروب:\n"
                "حظر / احظر، فك حظر، طرد / اطرد، كتم [ساعات] / اكتم، فك كتم، "
                "تحذير / حذر، شيل تحذير، حظر صامت، حظر ومسح، معلومات / معلوماته / مين ده، "
                "مسح / امسح، تثبيت / ثبت، شيل تثبيت / شيل التثبيت، مشرف، شيل مشرف، "
                "مشرف مؤقت [ساعات]، لقب [اللقب]، قائمة بيضاء / ابيض، شيل بيضاء / شيل ابيض، "
                "مراقبة / راقب، وقف مراقبة / وقف المراقبة، تبطيء / بطئه، شيل تبطيء / شيل البطء، "
                "تصويت كتم، بلاغ، 000 (رد على رسالة الشخص، بيتمسح من الجروب ويوصلك آيديه في الخاص)\n\n"
                "🏠 في الجروب:\n"
                "قفل / اقفل، فتح / افتح، وضع بطيء [ثواني]، تنظيف [عدد] / نضف، "
                "منع [نوع] / امنع، سماح [نوع] / اسمح، قفل لغة انجليزي/عربي/ايقاف، "
                "اسم [الاسم] / غير الاسم، وصف [الوصف] / غير الوصف، رابط / هات الرابط، "
                "دعوة [عدد] / هات دعوة، المشرفين / مين المشرفين، الأعضاء / عدد الأعضاء، "
                "وضع القوانين [النص] / حط القوانين، القوانين، ترحيب [النص] / حط ترحيب، "
                "وداع [النص] / حط وداع، حفظ [الاسم] [النص] / احفظ، #الاسم لاسترجاع ملحوظة، "
                "رد تلقائي [كلمة]|[الرد]، شيل رد [كلمة] / شيل الرد، تصويت [سؤال]|[اختيار]|[اختيار] / اعمل تصويت، "
                "النشطين / مين النشطين، سحب / اعمل سحب، ايدي، نقاطي، سمعتي، نرد",
                "🔐 في الخاص مع البوت:\n"
                "اوامر، جروباتي / جروبات، احصائيات / احصا، هات القديم كله / القديم، "
                "هات شغل امبارح / امبارح، ضيف أدمن [آيدي]، شيل أدمن [آيدي] / شيل ادمن، "
                "الأدمنز / مين الأدمنز، بث [الرسالة] / ابعت للكل، بث مثبت، بث صامت، "
                "قول اسم الجروب|الرسالة، جدولة [HH:MM]|[الرسالة]، فكرني [دقايق] [النص] / نبهني، "
                "كلمة تنبيه [كلمة]، ضيف كلمة [كلمة] / زود كلمة، شيل كلمة [كلمة] / امسح كلمة، "
                "الكلمات / هات الكلمات، المخالفين / مين المخالفين، ملخص / هات الملخص، "
                "حالة / انت شغال، نسخة / هات نسخة، تصدير، ايقاف / وقف البوت، تشغيل / شغل البوت، "
                "تفعيل الحماية / شغل الحماية، تعطيل الحماية / وقف الحماية، "
                "تصعيد (تشغيل تصعيد العقوبة)، وقف تصعيد (إيقافه)، شغل تاسكر، اقفل تاسكر",
            ]
            for part in help_parts:
                tg("sendMessage", chat_id=sender["id"], text=part)
        elif text.strip() in ("/escalate", "/escalateoff"):
            ESCALATION[0] = text.strip() == "/escalate"
            save_state()
            tg("sendMessage", chat_id=sender["id"],
               text=("📈 تصعيد العقوبة اشتغل: الكتم المؤقت بيضاعف مع تكرار "
                     "المخالفة (x2 ثم x4 ثم x8، بحد أقصى أسبوع)"
                     if ESCALATION[0] else "📉 تصعيد العقوبة وقف"))
        elif text.strip() in ("/taskeron", "/taskeroff"):
            TASKER[0] = text.strip() == "/taskeron"
            save_state()
            tg("sendMessage", chat_id=sender["id"],
               text=("✅ تاسكر اشتغل: هبعتلك تحذير عن رسايل التعارف والسبام اللي زي اللي وريتهالي"
                     if TASKER[0] else "⛔ تاسكر اتقفل: مش هبعت تحذيرات عن الرسايل دي"))
        elif text.startswith("/addbotadmin") or text.startswith("/delbotadmin"):
            # Owner only, by Telegram ID: ضيف أدمن 123456
            if sender.get("id") != OWNER_ID:
                tg("sendMessage", chat_id=sender["id"],
                   text="الأمر ده للمالك بس")
            else:
                parts = text.split()
                uid = None
                if len(parts) == 2 and parts[1].isdigit():
                    uid = int(parts[1])
                elif len(parts) == 2 and parts[1].startswith("@"):
                    uid = USERNAME_IDS.get(parts[1][1:].lower())
                    if not uid:
                        info = tg("getChat", chat_id=parts[1]).get("result", {}) or {}
                        uid = info.get("id")
                if not uid and len(parts) == 2 and parts[1].startswith("@") and text.startswith("/addbotadmin"):
                    PENDING_BOT_ADMINS.add(parts[1][1:].lower())
                    save_state()
                    tg("sendMessage", chat_id=sender["id"],
                       text=f"✅ {parts[1]} هيبقى أدمن في البوت أول ما يبعت أي رسالة في الجروب")
                elif uid:
                    if text.startswith("/addbotadmin"):
                        BOT_ADMINS.add(uid)
                        tg("sendMessage", chat_id=sender["id"],
                           text=f"✅ {uid} بقى أدمن في البوت")
                        tg("sendMessage", chat_id=uid,
                           text="✅ بقيت أدمن في البوت، التقارير هتوصلك هنا والأوامر شغالة معاك")
                    else:
                        BOT_ADMINS.discard(uid)
                        tg("sendMessage", chat_id=sender["id"],
                           text=f"✅ {uid} اتشال من أدمنز البوت")
                    save_state()
                else:
                    tg("sendMessage", chat_id=sender["id"],
                       text="اكتب: ضيف أدمن وبعده آيدي الشخص أو @اليوزر بتاعه، أو اعمل رد على رسالته في الجروب واكتب ضيف أدمن")
        elif text.strip() == "/botadmins":
            tg("sendMessage", chat_id=sender["id"],
               text="أدمنز البوت:\n• المالك: " + str(OWNER_ID) +
                    "".join(f"\n• {uid}" for uid in sorted(BOT_ADMINS)))
        elif text.strip() == "/addword":
            PENDING_WORD[sender["id"]] = {"action": "add",
                                          "until": time.time() + 300}
            save_state()
            tg("sendMessage", chat_id=sender["id"],
               text="ايه الكلمة؟ ابعتها لوحدها في الرسالة الجاية، "
                    "أو اكتب إلغاء.")
        elif text.strip() == "/delword":
            PENDING_WORD[sender["id"]] = {"action": "del",
                                          "until": time.time() + 300}
            save_state()
            tg("sendMessage", chat_id=sender["id"],
               text="ايه الكلمة اللي أشيلها؟ ابعتها لوحدها في الرسالة "
                    "الجاية، أو اكتب إلغاء.")
        elif text.startswith("/addword "):
            w = text[len("/addword "):].strip()
            if w and w not in BANNED_WORDS:
                BANNED_WORDS.append(w)
            save_state()
            tg("sendMessage", chat_id=sender["id"],
               text=f"✅ اتضافت: {w} (الممنوعات دلوقتي {len(BANNED_WORDS)})")
        elif text.startswith("/delword "):
            w = text[len("/delword "):].strip()
            if w in BANNED_WORDS:
                BANNED_WORDS.remove(w)
                save_state()
                tg("sendMessage", chat_id=sender["id"], text="✅ اتشالت")
            else:
                tg("sendMessage", chat_id=sender["id"],
                   text="الكلمة دي مش في الممنوعات أصلًا")
        elif text.strip() == "/words":
            tg("sendMessage", chat_id=sender["id"],
               text="الكلمات الممنوعة:\n" + "\n".join(BANNED_WORDS))
        elif text.strip() == "/top":
            top = sorted(OFFENSES.items(), key=lambda x: -x[1])[:10]
            tg("sendMessage", chat_id=sender["id"],
               text="أكتر مخالفين:\n" +
                    ("\n".join(f"{uid}: {n}" for uid, n in top) or "مفيش"))
        elif text.strip() == "/off":
            BOT_ON[0] = False
            tg("sendMessage", chat_id=sender["id"],
               text="⛔ البوت وقف كل حاجة، مش هيعمل أي حاجة غير بأمرك. اكتب تشغيل عشان يرجع")
        elif text.strip() == "/on":
            BOT_ON[0] = True
            tg("sendMessage", chat_id=sender["id"], text="✅ البوت اشتغل")
        elif text.strip() == "/autoon":
            AUTO_EXTRA[0] = True
            tg("sendMessage", chat_id=sender["id"],
               text="✅ الحمايات الإضافية اشتغلت (فلود، سبام، تنبيهات، كشف تعديل...)")
        elif text.strip() == "/autooff":
            AUTO_EXTRA[0] = False
            tg("sendMessage", chat_id=sender["id"],
               text="⛔ الحمايات الإضافية وقفت. الشغال دايمًا بس: لينك البايو، الكلمات الممنوعة، التحويلات، أرقام التليفون")
        elif text.strip() == "/digest":
            tg("sendMessage", chat_id=sender["id"],
               text=f"🗞 ملخص اليوم {DAILY['date']}\n"
                    f"أعضاء جدد: {DAILY['joins']}\n"
                    f"رسايل: {DAILY['messages']}\n"
                    f"مخالفات: {DAILY['offenses']}\n"
                    f"الجروبات: {len(KNOWN_GROUPS)}")
        elif text.strip() == "/ping":
            up = int(time.time() - START_TS)
            tg("sendMessage", chat_id=sender["id"],
               text=f"🏓 شغال من {up // 3600} ساعة و{(up % 3600) // 60} دقيقة\n"
                    f"الجروبات: {len(KNOWN_GROUPS)}")
        elif text.strip() == "/backup":
            save_state()
            try:
                with open(STATE_FILE, "rb") as f:
                    requests.post(f"{API}/sendDocument",
                                  data={"chat_id": sender["id"],
                                        "caption": "نسخة احتياطية من إعدادات البوت"},
                                  files={"document": f}, timeout=30)
            except Exception:
                tg("sendMessage", chat_id=sender["id"], text="مش قادر أبعت النسخة")
        elif text.startswith("/alertword "):
            ALERT_WORDS.append(text[len("/alertword "):].strip())
            save_state()
            tg("sendMessage", chat_id=sender["id"], text="✅ كلمة التنبيه اتضافت")
        elif text.startswith("/say ") and "|" in text:
            gname, body = [p.strip() for p in text[5:].split("|", 1)]
            sent = False
            for gid, title in GROUP_NAMES.items():
                # Empty name must never match (it would hit every group)
                if gname and body and gname.lower() in title.lower():
                    tg("sendMessage", chat_id=gid, text=body)
                    sent = True
            tg("sendMessage", chat_id=sender["id"],
               text="✅ اتبعتت" if sent else "مش لاقي جروب بالاسم ده")
        elif text.startswith("/schedule ") and "|" in text:
            when, body = [p.strip() for p in text[10:].split("|", 1)]
            SCHEDULED.append({"time": when, "text": body, "sent_date": ""})
            save_state()
            tg("sendMessage", chat_id=sender["id"],
               text=f"🕐 هتتبعت كل يوم الساعة {when} بتوقيت القاهرة لكل الجروبات")
        elif text.startswith("/remind "):
            parts = text[8:].split(None, 1)
            m = re.fullmatch(r"(\d+)(h|m)?", parts[0]) if parts else None
            if len(parts) == 2 and m:
                # Bare number = minutes (فكرني 10 = 10 minutes, not 1)
                mins = int(m.group(1)) * (60 if m.group(2) == "h" else 1)
                REMINDERS.append({"at": time.time() + mins * 60,
                                  "text": parts[1]})
                tg("sendMessage", chat_id=sender["id"],
                   text=f"⏰ هفكرك بعد {mins} دقيقة")
            else:
                tg("sendMessage", chat_id=sender["id"],
                   text="اكتب فكرني وبعدها عدد الدقايق وبعدين النص، "
                        "مثال: فكرني 10 اتصل بفلان")
        elif text.strip() == "/export":
            rows = ["user_id,points,rep,offenses,warns"]
            for uid in set(POINTS) | set(OFFENSES) | set(REP) | set(WARNS):
                rows.append(f"{uid},{POINTS.get(uid,0)},{REP.get(uid,0)},"
                            f"{OFFENSES.get(uid,0)},{WARNS.get(uid,0)}")
            try:
                requests.post(f"{API}/sendDocument",
                              data={"chat_id": sender["id"],
                                    "caption": "بيانات الأعضاء"},
                              files={"document": ("members.csv",
                                                  "\n".join(rows))},
                              timeout=30)
            except Exception:
                tg("sendMessage", chat_id=sender["id"], text="مش قادر أصدّر")
        elif text.startswith(("/broadcast", "/broadcastpin",
                              "/broadcastsilent")):
            pin = text.startswith("/broadcastpin")
            silent = text.startswith("/broadcastsilent")
            body = text.split(None, 1)[1] if " " in text else ""
            reply_dm = msg.get("reply_to_message") or {}
            if not body and not reply_dm:
                tg("sendMessage", chat_id=sender["id"],
                   text="اكتب /broadcast وبعدها الرسالة، أو رد بيها على "
                        "رسالة أو صورة أو فيديو عشان تتبعت زي ما هي.\n"
                        "/broadcastpin للتثبيت، /broadcastsilent من غير صوت")
            else:
                PENDING_BC[sender["id"]] = {
                    "text": body, "pin": pin, "silent": silent,
                    "copy_id": reply_dm.get("message_id")}
                preview = body or "(الرسالة اللي رديت عليها)"
                tg("sendMessage", chat_id=sender["id"],
                   text=f"📢 معاينة البث لـ {len(KNOWN_GROUPS)} جروب"
                        f"{' + تثبيت' if pin else ''}"
                        f"{' + صامت' if silent else ''}:\n\n{preview}",
                   reply_markup={"inline_keyboard": [[
                       {"text": "✅ ابعت", "callback_data": "bcsend:0:0"},
                       {"text": "❌ إلغاء", "callback_data": "bccancel:0:0"}]]})
        elif text.strip().startswith("/"):
            tg("sendMessage", chat_id=sender["id"],
               text="الأمر ده مش من أوامر الخاص أو ناقصه حاجة. "
                    "أوامر الخاص: جروباتي، احصائيات، بث، ضيف كلمة، "
                    "شيل كلمة، الكلمات، المخالفين، ملخص، حالة، "
                    "تفعيل الحماية، تعطيل الحماية، ايقاف، تشغيل")
        return "ok"

    # Close monitoring hooks (group members only)
    if chat.get("type") in ("group", "supergroup") and sender.get("id") \
            and not sender.get("is_bot") and sender["id"] != OWNER_ID \
            and not msg.get("new_chat_members"):
        if sender["id"] not in WHITELIST:
            check_identity_change(chat_id, sender)
        if sender["id"] not in WHITELIST and \
                not is_admin(chat_id, sender["id"]):
            check_bio_on_message(chat_id, chat_title, sender,
                                 msg.get("message_id"))
            if check_bio_watch(chat_id, chat_title, sender, msg.get("message_id")):
                return "ok"
            if check_bio_link_message(chat_id, chat_title, sender,
                                      msg.get("message_id")):
                return "ok"
            check_harvesting(msg, chat_id, chat_title, sender,
                             msg.get("text") or msg.get("caption") or "")

    if msg.get("new_chat_members"):
        DAILY["joins"] += len(msg["new_chat_members"])
    if text and chat.get("type") in ("group", "supergroup"):
        DAILY["messages"] += 1
    if sender and sender.get("id") in WATCHED and OWNER_ID and text:
        tg("sendMessage", chat_id=OWNER_ID,
           text=f"👁 [{chat_title}] {sender.get('first_name','')}: {text[:500]}")
    if text and OWNER_ID and sender and sender.get("id") != OWNER_ID:
        for w in ALERT_WORDS:
            if normalize(w) in normalize(text):
                tg("sendMessage", chat_id=OWNER_ID,
                   text=f"🔔 كلمة تنبيه «{w}» في {chat_title}\n"
                        f"من {sender.get('first_name','')}: {text[:300]}")
                break
        fp = squashed(text)[:80] if AUTO_EXTRA[0] else ""
        if len(fp) > 20:
            seen = SPAM_FP.setdefault(fp, set())
            seen.add((chat_id, sender["id"]))
            users = {u for _, u in seen}
            if len(users) >= 3:
                tg("sendMessage", chat_id=OWNER_ID,
                   text=f"🧬 نفس الرسالة بتتكرر من {len(users)} حسابات "
                        f"مختلفة:\n{text[:300]}")
                SPAM_FP[fp] = set()
    if sender and sender.get("id") in SLOW_USERS:
        last = SLOW_USERS[sender["id"]]
        if time.time() - last < 60:
            tg("deleteMessage", chat_id=chat_id,
               message_id=msg["message_id"])
            return "ok"
        SLOW_USERS[sender["id"]] = time.time()

    # Track active members
    if sender and chat.get("type") in ("group", "supergroup"):
        act = ACTIVE.setdefault(chat_id, {})
        name, cnt = act.get(sender["id"], (sender.get("first_name", ""), 0))
        act[sender["id"]] = (name, cnt + 1)
        POINTS[sender["id"]] = POINTS.get(sender["id"], 0) + 1
    # Cache messages so edits can be reported with before/after
    if text and sender:
        MSG_CACHE[(chat_id, msg["message_id"])] = (
            sender.get("first_name", ""), text)
        if len(MSG_CACHE) > 2000:
            MSG_CACHE.pop(next(iter(MSG_CACHE)))

    # Join-flood alert to owner only (never locks the group)
    if msg.get("new_chat_members") and AUTO_EXTRA[0]:
        jt = [t for t in JOINS.get(chat_id, []) if time.time() - t < 60]
        jt += [time.time()] * len(msg["new_chat_members"])
        JOINS[chat_id] = jt
        if len(jt) >= 10 and OWNER_ID:
            tg("sendMessage", chat_id=OWNER_ID,
               text=f"🚨 دخول مكثف في {chat_title}: {len(jt)} عضو في دقيقة. "
                    f"لو عايز تقفل اكتب /lock في الجروب.")
            JOINS[chat_id] = []
    if msg.get("left_chat_member") and GOODBYE.get(chat_id):
        tg("sendMessage", chat_id=chat_id,
           text=GOODBYE[chat_id].replace(
               "{name}", msg["left_chat_member"].get("first_name", "")))

    # Delete join/leave service messages (only if extra protection on)
    if AUTO_EXTRA[0] and (msg.get("new_chat_members") or msg.get("left_chat_member")):
        tg("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])

    # Owner command: reply to a member's message with /promote to make
    # them an admin, or /demote to remove admin rights.
    sender = msg.get("from") or {}
    # Commands execute from TEXT only, never from a photo caption.
    # Protections below still scan the caption via scan_text.
    text = msg.get("text") or ""
    scan_text = text or msg.get("caption") or ""
    reply = msg.get("reply_to_message") or {}
    target = reply.get("from") or {}
    # Owner order 2026-12-29: reply to a member's message and write ID;
    # the command message is deleted from the group and the person's ID
    # is sent privately to the owner/bot admin who asked.
    if is_bot_admin(sender.get("id")) and chat.get("type") in ("group", "supergroup") and \
            text.strip() == "000":
        tg("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
        if target.get("id"):
            uname = ("@" + target["username"]) if target.get("username") else "-"
            tg("sendMessage", chat_id=sender["id"],
               text=f"🆔 {target.get('id')}\n"
                    f"👤 الاسم: {target.get('first_name','')}\n"
                    f"🔖 اليوزرنيم: {uname}\n"
                    f"💬 الجروب: {chat_title}")
        else:
            tg("sendMessage", chat_id=sender["id"],
               text="اعمل رد على رسالة الشخص واكتب 000")
        return "ok"
    # Owner only: reply to a member with ضيف أدمن / شيل أدمن to manage
    # who is an admin OF THE BOT itself (same powers as the owner).
    if sender.get("id") == OWNER_ID and target.get("id") and \
            text.strip() in ("/addbotadmin", "/delbotadmin"):
        if text.strip() == "/addbotadmin":
            BOT_ADMINS.add(target["id"])
            tg("sendMessage", chat_id=chat_id,
               text=f"✅ {target.get('first_name','')} بقى أدمن في البوت")
            tg("sendMessage", chat_id=target["id"],
               text="✅ بقيت أدمن في البوت، التقارير هتوصلك هنا والأوامر شغالة معاك")
        else:
            BOT_ADMINS.discard(target["id"])
            tg("sendMessage", chat_id=chat_id,
               text=f"✅ {target.get('first_name','')} اتشال من أدمنز البوت")
        save_state()
        return "ok"

    if is_bot_admin(sender.get("id")) and text.strip() in ("/lock", "/unlock"):
        locked = text.strip() == "/lock"
        tg("setChatPermissions", chat_id=chat_id,
           permissions={"can_send_messages": not locked,
                        "can_send_audios": not locked,
                        "can_send_documents": not locked,
                        "can_send_photos": not locked,
                        "can_send_videos": not locked,
                        "can_send_video_notes": not locked,
                        "can_send_voice_notes": not locked,
                        "can_send_polls": not locked,
                        "can_send_other_messages": not locked,
                        "can_add_web_page_previews": not locked})
        tg("sendMessage", chat_id=chat_id,
           text="🔒 الجروب اتقفل" if locked else "🔓 الجروب اتفتح")
        return "ok"

    if is_bot_admin(sender.get("id")) and reply.get("message_id") and text.strip() == "/pin":
        tg("pinChatMessage", chat_id=chat_id,
           message_id=reply["message_id"], disable_notification=True)
        return "ok"

    if is_bot_admin(sender.get("id")) and target and text.strip() in ("/promote", "/demote"):
        promote = text.strip() == "/promote"
        tg("promoteChatMember", chat_id=chat_id, user_id=target["id"],
           can_change_info=promote, can_delete_messages=promote,
           can_invite_users=promote, can_restrict_members=promote,
           can_pin_messages=promote, can_promote_members=promote,
           can_manage_chat=promote, can_manage_video_chats=promote)
        tg("sendMessage", chat_id=chat_id,
           text="✅ بقى مشرف" if promote else "✅ اتشالت منه الإشراف")
        return "ok"


    # ===== Owner commands (reply to a member's message) =====
    if is_bot_admin(sender.get("id")) and text.startswith("/"):
        cmd = text.split()[0].lower()
        arg = text[len(cmd):].strip()
        tid = target.get("id")
        if cmd == "/ban" and tid:
            tg("banChatMember", chat_id=chat_id, user_id=tid)
            tg("sendMessage", chat_id=chat_id, text="🚫 اتحظر")
            return "ok"
        if cmd == "/unban" and tid:
            tg("unbanChatMember", chat_id=chat_id, user_id=tid, only_if_banned=True)
            tg("sendMessage", chat_id=chat_id, text="✅ اتفك الحظر")
            return "ok"
        if cmd == "/kick" and tid:
            tg("banChatMember", chat_id=chat_id, user_id=tid)
            tg("unbanChatMember", chat_id=chat_id, user_id=tid, only_if_banned=True)
            tg("sendMessage", chat_id=chat_id, text="👢 اتطرد")
            return "ok"
        if cmd in ("/escalate", "/escalateoff"):
            ESCALATION[0] = cmd == "/escalate"
            save_state()
            tg("sendMessage", chat_id=OWNER_ID,
               text="📈 تصعيد العقوبة اشتغل" if ESCALATION[0]
                    else "📉 تصعيد العقوبة وقف")
            return "ok"
        if cmd == "/mute" and tid:
            hours = min(int(arg), 720) if arg.isdigit() else 1
            apply_mute(chat_id, chat_title, target, hours * 3600,
                       "قرار الإدارة", message_id=reply.get("message_id"))
            tg("sendMessage", chat_id=chat_id, text=f"🔇 اتكتم {hours} ساعة")
            return "ok"
        if cmd == "/unmute" and tid:
            tg("restrictChatMember", chat_id=chat_id, user_id=tid,
               permissions=FULL_PERMS)
            tg("sendMessage", chat_id=chat_id, text="🔊 اتفك الكتم")
            return "ok"
        if cmd == "/warn" and tid:
            WARNS[tid] = WARNS.get(tid, 0) + 1
            tg("sendMessage", chat_id=chat_id,
               text=f"⚠️ تحذير {WARNS[tid]}/3")
            if WARNS[tid] >= 3:
                ask_owner(chat_id, chat_title, target, "3 تحذيرات", "",
                          mute=False)
            return "ok"
        if cmd == "/unwarn" and tid:
            WARNS[tid] = 0
            tg("sendMessage", chat_id=chat_id, text="✅ التحذيرات اتصفرت")
            return "ok"
        if cmd == "/info" and tid:
            info = tg("getChat", chat_id=tid).get("result", {})
            tg("sendMessage", chat_id=OWNER_ID,
               text=f"👤 {target.get('first_name','')}\n"
                    f"اليوزر: @{target.get('username','مفيش')}\n"
                    f"الآيدي: {tid}\nالبايو: {info.get('bio','')}\n"
                    f"تحذيرات: {WARNS.get(tid,0)} | مخالفات: {OFFENSES.get(tid,0)}")
            return "ok"
        if cmd == "/del" and reply.get("message_id"):
            tg("deleteMessage", chat_id=chat_id, message_id=reply["message_id"])
            tg("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
            return "ok"
        if cmd == "/title" and tid and arg:
            tg("setChatAdministratorCustomTitle", chat_id=chat_id,
               user_id=tid, custom_title=arg[:16])
            return "ok"
        if cmd == "/whitelist" and tid:
            WHITELIST.add(tid)
            tg("sendMessage", chat_id=chat_id, text="✅ بقى في القايمة البيضا")
            return "ok"
        if cmd == "/unwhitelist" and tid:
            WHITELIST.discard(tid)
            return "ok"
        if cmd == "/slowmode" and arg.isdigit():
            tg("setChatSlowModeDelay", chat_id=chat_id, slow_mode_delay=int(arg))
            tg("sendMessage", chat_id=chat_id, text=f"🐢 الوضع البطيء {arg} ثانية")
            return "ok"
        if cmd == "/setname" and arg:
            tg("setChatTitle", chat_id=chat_id, title=arg)
            return "ok"
        if cmd == "/setdesc" and arg:
            tg("setChatDescription", chat_id=chat_id, description=arg)
            return "ok"
        if cmd == "/link":
            r = tg("exportChatInviteLink", chat_id=chat_id)
            tg("sendMessage", chat_id=OWNER_ID,
               text="🔗 " + str(r.get("result", "مش قادر")))
            return "ok"
        if cmd == "/admins":
            r = tg("getChatAdministrators", chat_id=chat_id).get("result", [])
            lines = [f"• {a['user'].get('first_name','')} "
                     f"(@{a['user'].get('username','مفيش')})" for a in r]
            tg("sendMessage", chat_id=OWNER_ID,
               text=f"مشرفين {chat_title}:\n" + "\n".join(lines))
            return "ok"
        if cmd == "/members":
            r = tg("getChatMemberCount", chat_id=chat_id)
            tg("sendMessage", chat_id=chat_id,
               text=f"👥 عدد الأعضاء: {r.get('result','؟')}")
            return "ok"
        if cmd == "/setrules" and arg:
            RULES[chat_id] = arg
            tg("sendMessage", chat_id=chat_id, text="✅ القوانين اتحفظت")
            return "ok"
        if cmd == "/setwelcome" and arg:
            WELCOME[chat_id] = arg
            tg("sendMessage", chat_id=chat_id, text="✅ رسالة الترحيب اتحفظت")
            return "ok"
        if cmd == "/save" and arg:
            parts = arg.split(None, 1)
            if len(parts) == 2:
                NOTES[parts[0].lower()] = parts[1]
                tg("sendMessage", chat_id=chat_id, text="✅ اتحفظت")
            return "ok"
        if cmd == "/block" and arg:
            BLOCKED.setdefault(chat_id, set()).add(arg.lower())
            tg("sendMessage", chat_id=chat_id, text=f"🚫 اتمنع: {arg}")
            return "ok"
        if cmd == "/unblock" and arg:
            BLOCKED.setdefault(chat_id, set()).discard(arg.lower())
            tg("sendMessage", chat_id=chat_id, text=f"✅ اتسمح: {arg}")
            return "ok"
        if cmd == "/clean" and arg.isdigit():
            start = msg["message_id"]
            for mid in range(start, start - min(int(arg), 100) - 1, -1):
                tg("deleteMessage", chat_id=chat_id, message_id=mid)
            return "ok"
        if cmd == "/poll" and "|" in arg:
            parts = [p.strip() for p in arg.split("|") if p.strip()]
            if len(parts) >= 3:
                tg("sendPoll", chat_id=chat_id, question=parts[0],
                   options=parts[1:11], is_anonymous=False)
            return "ok"
        if cmd == "/active":
            act = sorted(ACTIVE.get(chat_id, {}).values(),
                         key=lambda x: -x[1])[:10]
            tg("sendMessage", chat_id=chat_id,
               text="🏆 أنشط الأعضاء:\n" +
                    "\n".join(f"{n}: {c}" for n, c in act))
            return "ok"
        if cmd == "/raffle":
            act = list(ACTIVE.get(chat_id, {}).values())
            if act:
                winner = random.choice(act)[0]
                tg("sendMessage", chat_id=chat_id,
                   text=f"🎉 الفايز في السحب: {winner}")
            return "ok"
        if cmd in ("/sban", "/dban") and tid:
            tg("banChatMember", chat_id=chat_id, user_id=tid)
            tg("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
            if cmd == "/dban" and reply.get("message_id"):
                tg("deleteMessage", chat_id=chat_id,
                   message_id=reply["message_id"])
            return "ok"
        if cmd == "/trigger" and "|" in arg:
            kw, reply_text = [p.strip() for p in arg.split("|", 1)]
            TRIGGERS[normalize(kw)] = reply_text
            save_state()
            tg("sendMessage", chat_id=chat_id, text="✅ الرد التلقائي اتحفظ")
            return "ok"
        if cmd == "/deltrigger" and arg:
            TRIGGERS.pop(normalize(arg), None)
            save_state()
            return "ok"
        if cmd == "/setgoodbye" and arg:
            GOODBYE[chat_id] = arg
            save_state()
            tg("sendMessage", chat_id=chat_id, text="✅ رسالة الوداع اتحفظت")
            return "ok"
        if cmd == "/invitelink":
            limit = min(int(arg), 1000) if arg.isdigit() else 1
            r = tg("createChatInviteLink", chat_id=chat_id,
                   member_limit=limit,
                   expire_date=int(time.time()) + 86400)
            tg("sendMessage", chat_id=OWNER_ID,
               text="🔗 " + str((r.get("result") or {}).get(
                   "invite_link", "مش قادر")) +
                    f"\n(لـ {limit} عضو، صالح يوم)")
            return "ok"
        if cmd == "/watch" and tid:
            WATCHED.add(tid)
            tg("sendMessage", chat_id=OWNER_ID,
               text="👁 بقى تحت المراقبة، رسايله هتوصلك في الخاص")
            tg("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
            return "ok"
        if cmd == "/unwatch" and tid:
            WATCHED.discard(tid)
            tg("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
            return "ok"
        if cmd == "/slowuser" and tid:
            SLOW_USERS[tid] = 0
            tg("sendMessage", chat_id=chat_id,
               text="🐢 العضو ده بقى يقدر يبعت رسالة كل دقيقة بس")
            return "ok"
        if cmd == "/unslowuser" and tid:
            SLOW_USERS.pop(tid, None)
            return "ok"
        if cmd == "/tempadmin" and tid:
            hours = min(int(arg), 720) if arg.isdigit() else 2
            tg("promoteChatMember", chat_id=chat_id, user_id=tid,
               can_manage_chat=True, can_delete_messages=True,
               can_restrict_members=True, can_change_info=True,
               can_invite_users=True, can_pin_messages=True)
            TEMP_ADMINS[(chat_id, tid)] = time.time() + hours * 3600
            tg("sendMessage", chat_id=chat_id,
               text=f"⏳ بقى مشرف مؤقت لمدة {hours} ساعة")
            return "ok"
        if cmd == "/purge" and tid:
            n = 0
            for (cid, mid), (sname, stext) in list(MSG_CACHE.items()):
                pass
            tg("sendMessage", chat_id=OWNER_ID,
               text="🧹 المسح الجماعي لرسايل عضو بيحتاج تتبع أطول، "
                    "استخدم /clean لآخر رسايل")
            return "ok"
        if cmd == "/blocklang" and arg in ("english", "arabic", "off"):
            if arg == "off":
                BLOCK_LANG.pop(chat_id, None)
            else:
                BLOCK_LANG[chat_id] = arg
            save_state()
            tg("sendMessage", chat_id=chat_id, text=f"🌐 قفل اللغة: {arg}")
            return "ok"
        if cmd == "/unpin":
            # Unpin only the replied-to message, or the latest pin —
            # never all pins at once.
            if reply.get("message_id"):
                tg("unpinChatMessage", chat_id=chat_id,
                   message_id=reply["message_id"])
            else:
                tg("unpinChatMessage", chat_id=chat_id)
            return "ok"

    # ===== Member commands =====
    if text.strip() == "/rules" and RULES.get(chat_id):
        tg("sendMessage", chat_id=chat_id, text="📜 " + RULES[chat_id])
        return "ok"
    if text.strip() == "/id":
        tg("sendMessage", chat_id=chat_id,
           text=f"آيديك: {sender.get('id')}\nآيدي الجروب: {chat_id}")
        return "ok"
    if text.strip() == "/report" and target and OWNER_ID:
        tg("sendMessage", chat_id=OWNER_ID,
           text=f"🚨 بلاغ في {chat_title}\n"
                f"عن: {target.get('first_name','')} (@{target.get('username','مفيش')})\n"
                f"الرسالة: {reply.get('text','')}")
        tg("sendMessage", chat_id=chat_id, text="✅ البلاغ وصل للإدارة")
        return "ok"
    if text.strip() == "/voteban" and target and sender:
        key = (chat_id, target["id"])
        VOTES.setdefault(key, set()).add(sender["id"])
        n = len(VOTES[key])
        tg("sendMessage", chat_id=chat_id,
           text=f"🗳 أصوات كتم {target.get('first_name','')}: {n}/5")
        if n >= 5:
            VOTES.pop(key, None)
            ask_owner(chat_id, chat_title, target,
                      "تصويت الأعضاء على كتمه", "5 أعضاء صوتوا", mute=False)
        return "ok"
    if text.strip() == "/points" and sender:
        p = POINTS.get(sender["id"], 0)
        level = p // 100 + 1
        tg("sendMessage", chat_id=chat_id,
           text=f"⭐ نقاطك: {p} | مستواك: {level}")
        return "ok"
    if text.strip() in ("+rep", "+1") and target and sender \
            and target["id"] != sender["id"]:
        REP[target["id"]] = REP.get(target["id"], 0) + 1
        save_state()
        tg("sendMessage", chat_id=chat_id,
           text=f"⭐ سمعة {target.get('first_name','')}: {REP[target['id']]}")
        return "ok"
    if text.strip() == "/rep" and sender:
        tg("sendMessage", chat_id=chat_id,
           text=f"⭐ سمعتك: {REP.get(sender['id'], 0)}")
        return "ok"
    if text.strip() == "/dice":
        tg("sendDice", chat_id=chat_id)
        return "ok"
    if text.startswith("#") and text[1:].strip().lower() in NOTES:
        tg("sendMessage", chat_id=chat_id,
           text=NOTES[text[1:].strip().lower()])
        return "ok"

    # ===== Extra filters (non-admin, non-whitelist) =====
    if sender and not sender.get("is_bot") and sender.get("id") != OWNER_ID \
            and sender.get("id") not in WHITELIST:
        blocked = BLOCKED.get(chat_id, set())
        media = None
        for kind in ("sticker", "animation", "voice", "video", "photo",
                     "contact", "location", "poll", "dice", "document"):
            if msg.get(kind):
                media = kind
                break
        if media and media in blocked and not is_admin(chat_id, sender["id"]):
            ask_owner(chat_id, chat_title, sender, f"وسائط ممنوعة: {media}", "", message_id=msg["message_id"])
            return "ok"
        # Banned-word and forward rules run later and must win:
        # banned = report first (no delete/mute), forward = own report.
        if scan_text and not msg.get("forward_origin") and not banned_hit(scan_text) \
                and not is_admin(chat_id, sender["id"]):
            reason = None
            if len(scan_text) > 1000:
                reason = "رسالة طويلة جدًا"
            elif scan_text.count("@") >= 5:
                reason = "منشن سبام"
            elif scan_text.count("#") >= 5:
                reason = "هاشتاج سبام"
            elif sum(1 for c in scan_text if ord(c) > 0x1F300) >= 20:
                reason = "إيموجي سبام"
            key = (chat_id, sender["id"])
            LAST_MSGS[key] = (LAST_MSGS.get(key, []) + [scan_text])[-3:]
            if len(LAST_MSGS[key]) == 3 and len(set(LAST_MSGS[key])) == 1:
                reason = "تكرار نفس الرسالة"
                LAST_MSGS[key] = []
            low = normalize(scan_text)
            lang = BLOCK_LANG.get(chat_id)
            if lang == "english" and re.search(r"[a-zA-Z]{4,}", scan_text) \
                    and not re.search(r"[\u0600-\u06FF]", scan_text):
                reason = "لغة ممنوعة في الجروب"
            elif lang == "arabic" and re.search(r"[\u0600-\u06FF]{4,}", scan_text):
                reason = "لغة ممنوعة في الجروب"
            if re.search(r"(\+?\d[\d\s\-]{8,}\d)", scan_text):
                reason = "رقم تليفون في الرسالة"
            elif re.search(r"[\w.]+@[\w.]+\.[a-z]{2,}", low):
                reason = "إيميل في الرسالة"
            elif any(p in low for p in
                     ("seed phrase", "double your", "send btc", "send eth",
                      "chat has moved", "الجروب اتنقل", "ضاعف فلوسك",
                      "اربح بسرعة", "استثمار مضمون")):
                reason = "رسالة نصب محتملة"
            fkey = (chat_id, sender["id"])
            FIRST_MSGS[fkey] = FIRST_MSGS.get(fkey, 0) + 1
            if FIRST_MSGS[fkey] <= 3 and "@" in scan_text and not reason:
                reason = "منشن في أول رسايل العضو"
            if reason and not AUTO_EXTRA[0] \
                    and reason != "رقم تليفون في الرسالة" \
                    and reason != "لغة ممنوعة في الجروب":
                reason = None
            if reason:
                if reason == "رقم تليفون في الرسالة":
                    ask_owner(chat_id, chat_title, sender, reason,
                              scan_text[:200], mute_seconds=900,
                              message_id=msg["message_id"],
                              notice_message_id=None)
                else:
                    ask_owner(chat_id, chat_title, sender, reason,
                              scan_text[:200], message_id=msg["message_id"])
                return "ok"
        # Dangerous files
        doc = msg.get("document") or {}
        fname = (doc.get("file_name") or "").lower()
        if AUTO_EXTRA[0] and fname.endswith((".apk", ".exe", ".bat", ".scr")) \
                and not is_admin(chat_id, sender["id"]):
            ask_owner(chat_id, chat_title, sender, "ملف خطر", fname, message_id=msg["message_id"])
            return "ok"
        # Auto-reply triggers
        if scan_text:
            for kw, reply_text in TRIGGERS.items():
                if kw in normalize(scan_text):
                    tg("sendMessage", chat_id=chat_id, text=reply_text)
                    break

    # 1) New members: any link in the bio
    for member in msg.get("new_chat_members", []):
        if member.get("id") == OWNER_ID:
            promote_owner(chat_id)
            continue
        if member.get("is_bot") or member.get("id") in WHITELIST:
            continue
        info = tg("getChat", chat_id=member["id"]).get("result", {})
        bio = info.get("bio", "") or ""
        risk = []
        if not member.get("username"):
            risk.append("من غير يوزر")
        if not info.get("photo"):
            risk.append("من غير صورة")
        if member["id"] > 7000000000:
            risk.append("حساب جديد")
        mname = (member.get("first_name", "") + " " +
                 member.get("last_name", "")).lower()
        if AUTO_EXTRA[0] and any(w in mname for w in ("admin", "support", "official",
                                    "الادارة", "الإدارة", "الدعم")) and OWNER_ID:
            tg("sendMessage", chat_id=OWNER_ID,
               text=f"🎭 عضو جديد اسمه مشبوه في {chat_title}: "
                    f"{member.get('first_name','')} (@{member.get('username','مفيش')})")
        if AUTO_EXTRA[0] and len(risk) >= 2 and OWNER_ID:
            tg("sendMessage", chat_id=OWNER_ID,
               text=f"👀 عضو جديد مشبوه في {chat_title}: "
                    f"{member.get('first_name','')} ({', '.join(risk)})")
        if LINK_RE.search(bio):
            detail, source = bio_link_detail(bio)
            track_bio_link(chat_id, member)
            ask_owner(chat_id, chat_title, member, "لينك في البايو", detail,
                      mute=False, ban=False, source=source,
                      message_id=msg.get("message_id"))
            mention_bio_link(chat_id, member, msg.get("message_id"))
        elif not bio.strip():
            # Hidden or empty bio: cannot tell which. Watch closely.
            BIO_WATCH[member["id"]] = {"chat_id": chat_id, "last_check": 0}
            personal = info.get("personal_chat") or {}
            if personal.get("username"):
                notify_admins(bio_radar_text(chat_id, chat_title, member, message_id=msg.get("message_id"), link="https://t.me/" + personal["username"]), parse_mode="HTML")
            mname_full = (member.get("first_name", "") + " " +
                          member.get("last_name", "")).strip()
            if LINK_RE.search(mname_full):
                notify_admins(bio_radar_text(chat_id, chat_title, member, message_id=msg.get("message_id"), link=mname_full), parse_mode="HTML")
            save_state()
            if WELCOME.get(chat_id):
                tg("sendMessage", chat_id=chat_id,
                   text=WELCOME[chat_id].replace("{name}",
                                                 member.get("first_name", "")))
        elif WELCOME.get(chat_id):
            tg("sendMessage", chat_id=chat_id,
               text=WELCOME[chat_id].replace("{name}",
                                             member.get("first_name", "")))

    # 2) Banned word: delete the message, mute, ask the owner
    text = msg.get("text") or msg.get("caption") or ""
    sender = msg.get("from") or {}
    if sender and not sender.get("is_bot") and sender.get("id") != OWNER_ID \
            and sender.get("id") not in WHITELIST:
        # Anti-flood: 6+ messages in 10 seconds
        key = (chat_id, sender["id"])
        now_ts = time.time()
        FLOOD[key] = [t for t in FLOOD.get(key, []) if now_ts - t < 10] + [now_ts]
        if AUTO_EXTRA[0] and len(FLOOD[key]) >= 6:
            FLOOD[key] = []
            ask_owner(chat_id, chat_title, sender, "إغراق رسايل (فلود)",
                      "بعت رسايل كتير في ثواني", message_id=msg["message_id"])
            return "ok"

        # Any forwarded message (channel, group, or private):
        # delete + 10-minute mute + report source with profile link
        fwd = msg.get("forward_origin") or {}
        if fwd and not is_admin(chat_id, sender["id"]):
            src = {"channel": "قناة", "chat": "جروب", "user": "خاص",
                   "hidden_user": "خاص"}.get(fwd.get("type"), "مصدر تاني")
            fchat = fwd.get("chat") or {}
            fuser = fwd.get("sender_user") or {}
            source = None
            if fchat:
                detail = fchat.get("title", "")
                if fchat.get("username"):
                    detail += f" @{fchat['username']} t.me/{fchat['username']}"
                source = {"type": fchat.get("type", "channel"),
                          "id": fchat.get("id"),
                          "username": fchat.get("username"),
                          "title": fchat.get("title", "")}
            elif fuser:
                detail = (fuser.get("first_name", "") + " " +
                          fuser.get("last_name", "")).strip()
                if fuser.get("username"):
                    detail += f" @{fuser['username']}"
                source = {"type": "user", "id": fuser.get("id"),
                          "username": fuser.get("username"),
                          "title": detail}
            else:
                detail = fwd.get("sender_user_name") or "مصدر مخفي الاسم"
            blocked_note = ""
            if source and source.get("id") in BLOCKED_SOURCES:
                blocked_note = " (المصدر ده محظور من قبل)"
            ask_owner(chat_id, chat_title, sender,
                      f"تحويل من {src}{blocked_note}",
                      f"المصدر الأساسي: {detail}",
                      mute_seconds=600, source=source,
                      message_id=msg["message_id"],
                      notice_message_id=None)
            return "ok"

        # Photo with a link/username/QR written on it (OCR + QR decode).
        # Banned-word captions keep report-first priority.
        if msg.get("photo") and not banned_hit(text) and \
                not is_admin(chat_id, sender["id"]):
            if check_photo_link(msg, chat_id, chat_title, sender):
                return "ok"

        if scan_text:
            hit = banned_hit(scan_text)
            print(f"BANNED CHECK words={len(BANNED_WORDS)} hit={hit!r} "
                  f"from={sender.get('id')} chat={chat_id}", flush=True)
            if hit:
                ask_owner(chat_id, chat_title, sender, f"كلمة ممنوعة: {hit}",
                          scan_text, mute=False, message_id=msg["message_id"])
                return "ok"
            if TASKER[0] and tasker_hit(scan_text) and not is_admin(chat_id, sender["id"]):
                ask_owner(chat_id, chat_title, sender,
                          "تاسكر: رسالة تعارف/سبام", scan_text,
                          mute=False, message_id=msg["message_id"])
                return "ok"
            # Link in a message: report only
            if AUTO_EXTRA[0] and MSG_LINK_RE.search(text) and not is_admin(chat_id, sender["id"]):
                ask_owner(chat_id, chat_title, sender, "لينك في رسالة", text, message_id=msg["message_id"])
                return "ok"

    return "ok"
