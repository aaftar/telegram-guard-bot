# Telegram Guard Bot - PythonAnywhere (webhook) version
# Detects: link in a new member's bio, banned word in a message.
# Mutes the offender immediately, deletes banned-word messages,
# and sends the owner a report with buttons:
# ban 1 hour / 1 day / 1 week / permanent / ignore (unmute).

import json
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, request

# ====== EDIT THESE THREE LINES ======
BOT_TOKEN = os.environ.get("BOT_TOKEN") or os.environ.get("bot_token", "")
BANNED_WORDS = ["لبن"]
OWNER_ID = 894027185
# ====================================

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
LINK_RE = re.compile(
    r"(https?://|www\.|t\.me/|telegram\.me/|\b\w+\.(com|net|org|io|me|co|xyz|info|site|online)\b|@\w{4,})",
    re.IGNORECASE,
)
CAIRO = timezone(timedelta(hours=2))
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
START_TS = time.time()
SCHEDULED = []         # {time: "HH:MM", text, sent_date}
REMINDERS = []         # {at: timestamp, text}
TEMP_ADMINS = {}       # (chat_id, user_id) -> expiry timestamp
BLOCK_LANG = {}        # chat_id -> "english" or "arabic"
BOT_ON = [True]        # master switch, owner controls it
AUTO_EXTRA = [False]   # extra automatic protections: OFF unless owner enables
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
STATE_FILE = "/tmp/state.json"

def save_state():
    try:
        data = {
            "offenses": OFFENSES, "warns": WARNS, "notes": NOTES,
            "rules": RULES, "welcome": WELCOME,
            "blocked": {k: list(v) for k, v in BLOCKED.items()},
            "whitelist": list(WHITELIST), "words": BANNED_WORDS,
            "groups": GROUP_NAMES, "points": POINTS, "triggers": TRIGGERS, "goodbye": GOODBYE, "rep": REP, "alert_words": ALERT_WORDS, "scheduled": SCHEDULED, "block_lang": BLOCK_LANG,
        }
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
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
        if d.get("words"):
            BANNED_WORDS[:] = d["words"]
        GROUP_NAMES.update({int(k): v for k, v in d.get("groups", {}).items()})
        KNOWN_GROUPS.update(GROUP_NAMES.keys())
        POINTS.update({int(k): v for k, v in d.get("points", {}).items()})
        TRIGGERS.update(d.get("triggers", {}))
        GOODBYE.update({int(k): v for k, v in d.get("goodbye", {}).items()})
        REP.update({int(k): v for k, v in d.get("rep", {}).items()})
        ALERT_WORDS[:] = d.get("alert_words", [])
        SCHEDULED[:] = d.get("scheduled", [])
        BLOCK_LANG.update({int(k): v for k, v in d.get("block_lang", {}).items()})
    except Exception:
        pass

load_state()

app = Flask(__name__)


def tg(method, **params):
    try:
        return requests.post(f"{API}/{method}", json=params, timeout=10).json()
    except Exception:
        return {}


def is_admin(chat_id, user_id):
    r = tg("getChatMember", chat_id=chat_id, user_id=user_id)
    status = r.get("result", {}).get("status", "")
    return status in ("creator", "administrator")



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
    "جروباتي": "groups", "احصائيات": "stats", "بث": "broadcast",
    "بث_مثبت": "broadcastpin", "بث_صامت": "broadcastsilent",
    "قول": "say", "جدولة": "schedule", "فكرني": "remind",
    "كلمة_تنبيه": "alertword", "ضيف_كلمة": "addword",
    "شيل_كلمة": "delword", "الكلمات": "words", "المخالفين": "top",
    "ملخص": "digest", "حالة": "ping", "نسخة": "backup",
    "تصدير": "export", "قفل": "lock", "فتح": "unlock", "ايقاف": "off", "تشغيل": "on", "تفعيل_الحماية": "autoon", "تعطيل_الحماية": "autooff",
}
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
    # try two-word command first, then one word
    for n in (2, 1):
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

def ask_owner(chat_id, chat_title, user, reason, detail, mute=True, message_id=None):
    if not OWNER_ID or is_admin(chat_id, user["id"]):
        return
    if mute:
        tg("restrictChatMember", chat_id=chat_id, user_id=user["id"],
           permissions=MUTE_PERMS)

    OFFENSES[user["id"]] = OFFENSES.get(user["id"], 0) + 1
    DAILY["offenses"] += 1
    name = (user.get("first_name", "") + " " + user.get("last_name", "")).strip()
    username = "@" + user["username"] if user.get("username") else "مفيش يوزر"
    now = datetime.now(CAIRO).strftime("%Y-%m-%d %H:%M")
    text = (
        "⚠️ مخالفة جديدة" + (" (اتكتم لحد ما تقرر)" if mute else " (ما اتعملش أي حاجة، مستني قرارك)") + "\n"
        f"الجروب: {chat_title}\n"
        f"الاسم: {name}\n"
        f"اليوزر: {username}\n"
        f"الآيدي: {user['id']}\n"
        f"الوقت: {now} (القاهرة)\n"
        f"السبب: {reason}\n"
        f"دي المخالفة رقم: {OFFENSES[user['id']]}\n"
        f"التفاصيل: {detail}\n\n"
        "أحظره قد إيه؟"
    )
    base = f"{chat_id}:{user['id']}"
    keyboard = {
        "inline_keyboard": [
            [
                {"text": "حظر ساعة", "callback_data": f"ban1h:{base}"},
                {"text": "حظر يوم", "callback_data": f"ban1d:{base}"},
                {"text": "حظر أسبوع", "callback_data": f"ban7d:{base}"},
            ],
            [
                {"text": "حظر دائم", "callback_data": f"banperm:{base}"},
                {"text": "حظر من كل الجروبات", "callback_data": f"banglobal:{base}"},
            ],
            [
                {"text": "تجاهل وفك الكتم", "callback_data": f"ignore:{base}"},
            ] + ([[{"text": "🗑 مسح الرسالة",
                    "callback_data": f"delmsg:{chat_id}:{message_id}"}]]
                 if message_id else []),
        ]
    }
    tg("sendMessage", chat_id=OWNER_ID, text=text, reply_markup=keyboard)


def handle_callback(cb):
    parts = cb.get("data", "").split(":")
    if len(parts) != 3:
        return
    action, chat_id, user_id = parts[0], int(parts[1]), int(parts[2])
    msg = cb.get("message") or {}

    if (cb.get("from") or {}).get("id") != OWNER_ID:
        return

    if action == "delmsg":
        tg("deleteMessage", chat_id=chat_id, message_id=user_id)
        tg("answerCallbackQuery", callback_query_id=cb["id"],
           text="✅ الرسالة اتمسحت")
        return
    if action in ("bcsend", "bccancel"):
        bc = PENDING_BC.pop(OWNER_ID, None)
        if action == "bccancel" or not bc:
            tg("answerCallbackQuery", callback_query_id=cb["id"],
               text="اتلغى")
            return
        ok, fail = [], []
        for gid in KNOWN_GROUPS:
            if bc["copy_id"]:
                r = tg("copyMessage", chat_id=gid, from_chat_id=OWNER_ID,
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
        tg("answerCallbackQuery", callback_query_id=cb["id"], text="✅ اتبعت")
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
        "banglobal": "✅ اتحظر من كل الجروبات",
        "ignore": "👌 تم التجاهل وفك الكتم",
    }
    durations = {"ban1h": 3600, "ban1d": 86400, "ban7d": 7 * 86400}
    if action in durations:
        tg("banChatMember", chat_id=chat_id, user_id=user_id,
           until_date=int(time.time()) + durations[action])
    elif action == "banperm":
        tg("banChatMember", chat_id=chat_id, user_id=user_id)
    elif action == "banglobal":
        for gid in KNOWN_GROUPS | {chat_id}:
            tg("banChatMember", chat_id=gid, user_id=user_id)
    elif action == "ignore":
        tg("restrictChatMember", chat_id=chat_id, user_id=user_id,
           permissions=FULL_PERMS)

    tg("answerCallbackQuery", callback_query_id=cb["id"],
       text=labels.get(action, "تم"))
    if msg.get("message_id"):
        tg("editMessageText", chat_id=OWNER_ID, message_id=msg["message_id"],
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
    # Visit this page once to connect Telegram to this app.
    url = request.host_url.rstrip("/") + "/webhook"
    r = tg("setWebhook", url=url,
           allowed_updates=["message", "edited_message", "callback_query", "my_chat_member", "chat_join_request"])
    return f"Webhook set to {url}: {r.get('description', r)}"


@app.route("/webhook", methods=["POST"])
def webhook():
    update = request.get_json(silent=True) or {}

    if "callback_query" in update:
        handle_callback(update["callback_query"])
        return "ok"

    # Bot added to a group / made admin: promote the owner there
    if "my_chat_member" in update:
        chat_id = (update["my_chat_member"].get("chat") or {}).get("id")
        if chat_id and OWNER_ID:
            promote_owner(chat_id)
        return "ok"

    # Join requests: screen bio before approving
    if "chat_join_request" in update:
        jr = update["chat_join_request"]
        jchat = jr.get("chat") or {}
        juser = jr.get("from") or {}
        info = tg("getChat", chat_id=juser["id"]).get("result", {})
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

    if "edited_message" in update and not AUTO_EXTRA[0]:
        return "ok"
    # Edited message: report before/after to the owner
    if "edited_message" in update and AUTO_EXTRA[0]:
        em = update["edited_message"]
        echat = em.get("chat") or {}
        esender = em.get("from") or {}
        old = MSG_CACHE.get((echat.get("id"), em.get("message_id")))
        new_text = em.get("text") or em.get("caption") or ""
        if old and OWNER_ID and esender.get("id") != OWNER_ID:
            tg("sendMessage", chat_id=OWNER_ID,
               text=f"✏️ رسالة اتعدلت في {echat.get('title', '')}\n"
                    f"من: {esender.get('first_name', '')} "
                    f"(@{esender.get('username', 'مفيش')})\n"
                    f"قبل: {old[1]}\nبعد: {new_text}")
        if new_text:
            MSG_CACHE[(echat.get("id"), em.get("message_id"))] = (
                esender.get("first_name", ""), new_text)
        return "ok"

    msg = update.get("message") or {}
    raw_text = (msg.get("text") or "").strip()
    is_command = raw_text.startswith("/") or \
        "_".join(raw_text.split()[:2]) in AR_COMMANDS or \
        (raw_text.split() and raw_text.split()[0] in AR_COMMANDS)
    sender_id = (msg.get("from") or {}).get("id")
    if (msg.get("chat") or {}).get("type") == "private" and raw_text in ("جروباتي", "/groups") and sender_id != OWNER_ID:
        tg("sendMessage", chat_id=(msg.get("chat") or {}).get("id"), text=f"ID بتاعك: {sender_id} | المالك المتسجل: {OWNER_ID}")
    # Nothing runs except by the owner's command
    if is_command and sender_id != OWNER_ID:
        return "ok"
    if not translate_command(msg):
        return "ok"
    # Master switch: when off, only owner's تشغيل works
    if not BOT_ON[0] and (msg.get("text") or "").strip() != "/on":
        return "ok"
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
    if chat.get("type") == "private" and sender.get("id") == OWNER_ID:
        if text.strip() == "/groups":
            lines = [f"• {GROUP_NAMES.get(g, g)}" for g in KNOWN_GROUPS]
            tg("sendMessage", chat_id=OWNER_ID,
               text="جروباتك:\n" + ("\n".join(lines) or "لسه مفيش"))
        elif text.strip() == "/stats":
            tg("sendMessage", chat_id=OWNER_ID,
               text=f"📊 الجروبات: {len(KNOWN_GROUPS)}\n"
                    f"المخالفين المسجلين: {len(OFFENSES)}\n"
                    f"إجمالي المخالفات: {sum(OFFENSES.values())}")
        elif text.startswith("/addword "):
            BANNED_WORDS.append(text[len("/addword "):].strip())
            tg("sendMessage", chat_id=OWNER_ID, text="✅ اتضافت")
        elif text.startswith("/delword "):
            w = text[len("/delword "):].strip()
            if w in BANNED_WORDS:
                BANNED_WORDS.remove(w)
            tg("sendMessage", chat_id=OWNER_ID, text="✅ اتشالت")
        elif text.strip() == "/words":
            tg("sendMessage", chat_id=OWNER_ID,
               text="الكلمات الممنوعة:\n" + "\n".join(BANNED_WORDS))
        elif text.strip() == "/top":
            top = sorted(OFFENSES.items(), key=lambda x: -x[1])[:10]
            tg("sendMessage", chat_id=OWNER_ID,
               text="أكتر مخالفين:\n" +
                    "\n".join(f"{uid}: {n}" for uid, n in top) or "مفيش")
        elif text.strip() == "/off":
            BOT_ON[0] = False
            tg("sendMessage", chat_id=OWNER_ID,
               text="⛔ البوت وقف كل حاجة، مش هيعمل أي حاجة غير بأمرك. اكتب تشغيل عشان يرجع")
        elif text.strip() == "/on":
            BOT_ON[0] = True
            tg("sendMessage", chat_id=OWNER_ID, text="✅ البوت اشتغل")
        elif text.strip() == "/autoon":
            AUTO_EXTRA[0] = True
            tg("sendMessage", chat_id=OWNER_ID,
               text="✅ الحمايات الإضافية اشتغلت (فلود، سبام، تنبيهات، كشف تعديل...)")
        elif text.strip() == "/autooff":
            AUTO_EXTRA[0] = False
            tg("sendMessage", chat_id=OWNER_ID,
               text="⛔ الحمايات الإضافية وقفت. الشغال دايمًا بس: لينك البايو، الكلمات الممنوعة، التحويلات، أرقام التليفون")
        elif text.strip() == "/digest":
            tg("sendMessage", chat_id=OWNER_ID,
               text=f"🗞 ملخص اليوم {DAILY['date']}\n"
                    f"أعضاء جدد: {DAILY['joins']}\n"
                    f"رسايل: {DAILY['messages']}\n"
                    f"مخالفات: {DAILY['offenses']}\n"
                    f"الجروبات: {len(KNOWN_GROUPS)}")
        elif text.strip() == "/ping":
            up = int(time.time() - START_TS)
            tg("sendMessage", chat_id=OWNER_ID,
               text=f"🏓 شغال من {up // 3600} ساعة و{(up % 3600) // 60} دقيقة\n"
                    f"الجروبات: {len(KNOWN_GROUPS)}")
        elif text.strip() == "/backup":
            save_state()
            try:
                with open(STATE_FILE, "rb") as f:
                    requests.post(f"{API}/sendDocument",
                                  data={"chat_id": OWNER_ID,
                                        "caption": "نسخة احتياطية من إعدادات البوت"},
                                  files={"document": f}, timeout=30)
            except Exception:
                tg("sendMessage", chat_id=OWNER_ID, text="مش قادر أبعت النسخة")
        elif text.startswith("/alertword "):
            ALERT_WORDS.append(text[len("/alertword "):].strip())
            save_state()
            tg("sendMessage", chat_id=OWNER_ID, text="✅ كلمة التنبيه اتضافت")
        elif text.startswith("/say ") and "|" in text:
            gname, body = [p.strip() for p in text[5:].split("|", 1)]
            sent = False
            for gid, title in GROUP_NAMES.items():
                if gname.lower() in title.lower():
                    tg("sendMessage", chat_id=gid, text=body)
                    sent = True
            tg("sendMessage", chat_id=OWNER_ID,
               text="✅ اتبعتت" if sent else "مش لاقي جروب بالاسم ده")
        elif text.startswith("/schedule ") and "|" in text:
            when, body = [p.strip() for p in text[10:].split("|", 1)]
            SCHEDULED.append({"time": when, "text": body, "sent_date": ""})
            save_state()
            tg("sendMessage", chat_id=OWNER_ID,
               text=f"🕐 هتتبعت كل يوم الساعة {when} بتوقيت القاهرة لكل الجروبات")
        elif text.startswith("/remind "):
            parts = text[8:].split(None, 1)
            if len(parts) == 2 and parts[0][:-1].isdigit():
                mins = int(parts[0][:-1]) * (60 if parts[0].endswith("h") else 1)
                REMINDERS.append({"at": time.time() + mins * 60,
                                  "text": parts[1]})
                tg("sendMessage", chat_id=OWNER_ID,
                   text=f"⏰ هفكرك بعد {mins} دقيقة")
        elif text.strip() == "/export":
            rows = ["user_id,points,rep,offenses,warns"]
            for uid in set(POINTS) | set(OFFENSES):
                rows.append(f"{uid},{POINTS.get(uid,0)},{REP.get(uid,0)},"
                            f"{OFFENSES.get(uid,0)},{WARNS.get(uid,0)}")
            try:
                requests.post(f"{API}/sendDocument",
                              data={"chat_id": OWNER_ID,
                                    "caption": "بيانات الأعضاء"},
                              files={"document": ("members.csv",
                                                  "\n".join(rows))},
                              timeout=30)
            except Exception:
                tg("sendMessage", chat_id=OWNER_ID, text="مش قادر أصدّر")
        elif text.startswith(("/broadcast", "/broadcastpin",
                              "/broadcastsilent")):
            pin = text.startswith("/broadcastpin")
            silent = text.startswith("/broadcastsilent")
            body = text.split(None, 1)[1] if " " in text else ""
            reply_dm = msg.get("reply_to_message") or {}
            if not body and not reply_dm:
                tg("sendMessage", chat_id=OWNER_ID,
                   text="اكتب /broadcast وبعدها الرسالة، أو رد بيها على "
                        "رسالة أو صورة أو فيديو عشان تتبعت زي ما هي.\n"
                        "/broadcastpin للتثبيت، /broadcastsilent من غير صوت")
            else:
                PENDING_BC[OWNER_ID] = {
                    "text": body, "pin": pin, "silent": silent,
                    "copy_id": reply_dm.get("message_id")}
                preview = body or "(الرسالة اللي رديت عليها)"
                tg("sendMessage", chat_id=OWNER_ID,
                   text=f"📢 معاينة البث لـ {len(KNOWN_GROUPS)} جروب"
                        f"{' + تثبيت' if pin else ''}"
                        f"{' + صامت' if silent else ''}:\n\n{preview}",
                   reply_markup={"inline_keyboard": [[
                       {"text": "✅ ابعت", "callback_data": "bcsend:0:0"},
                       {"text": "❌ إلغاء", "callback_data": "bccancel:0:0"}]]})
        return "ok"

    # Lazy sweeps: scheduled posts, reminders, temp admins
    cairo_now = time.gmtime(time.time() + 2 * 3600)
    hhmm = time.strftime("%H:%M", cairo_now)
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

    today = time.strftime("%Y-%m-%d")
    if DAILY["date"] != today:
        DAILY.update({"date": today, "joins": 0, "offenses": 0,
                      "messages": 0})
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
    text = msg.get("text") or msg.get("caption") or ""
    reply = msg.get("reply_to_message") or {}
    target = reply.get("from") or {}
    if sender.get("id") == OWNER_ID and text.strip() in ("/lock", "/unlock"):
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

    if sender.get("id") == OWNER_ID and reply.get("message_id") and text.strip() == "/pin":
        tg("pinChatMessage", chat_id=chat_id,
           message_id=reply["message_id"], disable_notification=True)
        return "ok"

    if sender.get("id") == OWNER_ID and target and text.strip() in ("/promote", "/demote"):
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
    if sender.get("id") == OWNER_ID and text.startswith("/"):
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
        if cmd == "/mute" and tid:
            hours = int(arg) if arg.isdigit() else 1
            tg("restrictChatMember", chat_id=chat_id, user_id=tid,
               permissions=MUTE_PERMS,
               until_date=int(time.time()) + hours * 3600)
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
                ask_owner(chat_id, chat_title, target, "3 تحذيرات", "")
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
            for mid in range(start, start - int(arg) - 1, -1):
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
            limit = int(arg) if arg.isdigit() else 1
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
            hours = int(arg) if arg.isdigit() else 2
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
            tg("unpinAllChatMessages", chat_id=chat_id)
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
                      "تصويت الأعضاء على كتمه", "5 أعضاء صوتوا")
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
            tg("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
            ask_owner(chat_id, chat_title, sender, f"وسائط ممنوعة: {media}", "")
            return "ok"
        if text and not is_admin(chat_id, sender["id"]):
            reason = None
            if len(text) > 1000:
                reason = "رسالة طويلة جدًا"
            elif text.count("@") >= 5:
                reason = "منشن سبام"
            elif text.count("#") >= 5:
                reason = "هاشتاج سبام"
            elif sum(1 for c in text if ord(c) > 0x1F300) >= 20:
                reason = "إيموجي سبام"
            key = (chat_id, sender["id"])
            LAST_MSGS[key] = (LAST_MSGS.get(key, []) + [text])[-3:]
            if len(LAST_MSGS[key]) == 3 and len(set(LAST_MSGS[key])) == 1:
                reason = "تكرار نفس الرسالة"
                LAST_MSGS[key] = []
            low = normalize(text)
            lang = BLOCK_LANG.get(chat_id)
            if lang == "english" and re.search(r"[a-zA-Z]{4,}", text) \
                    and not re.search(r"[\u0600-\u06FF]", text):
                reason = "لغة ممنوعة في الجروب"
            elif lang == "arabic" and re.search(r"[\u0600-\u06FF]{4,}", text):
                reason = "لغة ممنوعة في الجروب"
            if re.search(r"(\+?\d[\d\s\-]{8,}\d)", text):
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
            if FIRST_MSGS[fkey] <= 3 and "@" in text and not reason:
                reason = "منشن في أول رسايل العضو"
            if reason and not AUTO_EXTRA[0] \
                    and reason != "رقم تليفون في الرسالة" \
                    and reason != "لغة ممنوعة في الجروب":
                reason = None
            if reason:
                tg("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
                ask_owner(chat_id, chat_title, sender, reason, text[:200])
                return "ok"
        # Dangerous files
        doc = msg.get("document") or {}
        fname = (doc.get("file_name") or "").lower()
        if AUTO_EXTRA[0] and fname.endswith((".apk", ".exe", ".bat", ".scr")) \
                and not is_admin(chat_id, sender["id"]):
            tg("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
            ask_owner(chat_id, chat_title, sender, "ملف خطر", fname)
            return "ok"
        # Auto-reply triggers
        if text:
            for kw, reply_text in TRIGGERS.items():
                if kw in normalize(text):
                    tg("sendMessage", chat_id=chat_id, text=reply_text)
                    break

    # 1) New members: any link in the bio
    for member in msg.get("new_chat_members", []):
        if member.get("id") == OWNER_ID:
            promote_owner(chat_id)
            continue
        if member.get("is_bot"):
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
            links = re.findall(
                r"(?:https?://\S+|www\.\S+|t\.me/\S+|telegram\.me/\S+|"
                r"\b\w+\.(?:com|net|org|io|me|co|xyz|info|site|online)\b|@\w{4,})",
                bio, re.IGNORECASE)
            detail = f"البايو كامل: {bio}\nاللينكات: " + " ، ".join(links)
            for link in links:
                m = re.search(r"(?:t\.me|telegram\.me)/([A-Za-z0-9_]{4,})", link)
                if m:
                    src = tg("getChat", chat_id="@" + m.group(1)).get("result", {})
                    if src:
                        detail += (f"\nالمصدر المباشر: {src.get('title') or src.get('first_name','')} "
                                   f"(@{m.group(1)}) نوعه: {src.get('type','')}")
                    else:
                        detail += f"\nالمصدر المباشر: @{m.group(1)}"
                m2 = re.search(r"@([A-Za-z0-9_]{4,})", link)
                if m2 and not m:
                    detail += f"\nالمصدر المباشر: @{m2.group(1)}"
            ask_owner(chat_id, chat_title, member, "لينك في البايو", detail)
        elif WELCOME.get(chat_id):
            tg("sendMessage", chat_id=chat_id,
               text=WELCOME[chat_id].replace("{name}",
                                             member.get("first_name", "")))

    # 2) Banned word: delete the message, mute, ask the owner
    text = msg.get("text") or msg.get("caption") or ""
    sender = msg.get("from") or {}
    if sender and not sender.get("is_bot") and sender.get("id") != OWNER_ID:
        # Anti-flood: 6+ messages in 10 seconds
        key = (chat_id, sender["id"])
        now_ts = time.time()
        FLOOD[key] = [t for t in FLOOD.get(key, []) if now_ts - t < 10] + [now_ts]
        if AUTO_EXTRA[0] and len(FLOOD[key]) >= 6:
            FLOOD[key] = []
            ask_owner(chat_id, chat_title, sender, "إغراق رسايل (فلود)",
                      "بعت رسايل كتير في ثواني")
            return "ok"

        # Any forwarded message (channel, group, or private): delete + report
        fwd = msg.get("forward_origin") or {}
        if fwd and not is_admin(chat_id, sender["id"]):
            tg("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
            src = {"channel": "قناة", "chat": "جروب", "user": "خاص",
                   "hidden_user": "خاص"}.get(fwd.get("type"), "مصدر تاني")
            fchat = fwd.get("chat") or {}
            fuser = fwd.get("sender_user") or {}
            if fchat:
                detail = f"{fchat.get('title', '')} (آيدي: {fchat.get('id')})"
                if fchat.get("username"):
                    detail += f" @{fchat['username']} t.me/{fchat['username']}"
            elif fuser:
                detail = (f"{fuser.get('first_name', '')} "
                          f"(آيدي: {fuser.get('id')})")
                if fuser.get("username"):
                    detail += f" @{fuser['username']}"
            else:
                detail = fwd.get("sender_user_name") or "مصدر مخفي الاسم"
            ask_owner(chat_id, chat_title, sender, f"تحويل من {src}",
                      f"المصدر الأساسي: {detail}")
            return "ok"

        if text:
            hit = next((w for w in BANNED_WORDS if w and
                        (normalize(w) in normalize(text) or
                         squashed(w) in squashed(text))), None)
            if hit:
                ask_owner(chat_id, chat_title, sender, f"كلمة ممنوعة: {hit}",
                          text, mute=False, message_id=msg["message_id"])
                return "ok"
            # Link in a message: delete + report
            if AUTO_EXTRA[0] and MSG_LINK_RE.search(text) and not is_admin(chat_id, sender["id"]):
                tg("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
                ask_owner(chat_id, chat_title, sender, "لينك في رسالة", text)
                return "ok"

    return "ok"
