"""
Telegram Group Guard Bot
- Bans anyone who joins with a link in their bio.
- Bans anyone who sends a message containing a banned word.
Admins and the group owner are never banned.

Setup: see README.md
"""

import os
import re
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import Update
from telegram.constants import ChatMemberStatus
from telegram.ext import (
    Application,
    ContextTypes,
    MessageHandler,
    ChatMemberHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("guard-bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]

# Comma-separated list, e.g. BANNED_WORDS="كلمة1,كلمة2,spam"
BANNED_WORDS = [
    w.strip().lower()
    for w in os.environ.get("BANNED_WORDS", "").split(",")
    if w.strip()
]

# Anything that looks like a link in a bio
LINK_PATTERN = re.compile(
    r"(https?://|www\.|t\.me/|telegram\.me/|\b[\w-]+\.(com|net|org|io|me|link|xyz|top|site)\b|@\w{4,})",
    re.IGNORECASE,
)


async def is_admin(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        return member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
    except Exception:
        return False


async def ban(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int, reason: str) -> None:
    try:
        await context.bot.ban_chat_member(chat_id, user_id)
        log.info("Banned user %s from chat %s (%s)", user_id, chat_id, reason)
    except Exception as e:
        log.warning("Could not ban user %s in chat %s: %s", user_id, chat_id, e)


async def check_new_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs when someone joins the group."""
    result = update.chat_member
    if not result:
        return
    new = result.new_chat_member
    if new.status not in (ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED):
        return
    user = new.user
    if user.is_bot:
        return
    chat_id = result.chat.id
    if await is_admin(context, chat_id, user.id):
        return
    # Check the bio for links
    try:
        profile = await context.bot.get_chat(user.id)
        bio = profile.bio or ""
    except Exception:
        bio = ""
    if bio and LINK_PATTERN.search(bio):
        await ban(context, chat_id, user.id, f"link in bio: {bio!r}")


async def check_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs on every group message."""
    msg = update.effective_message
    if not msg or not msg.from_user or msg.from_user.is_bot:
        return
    text = (msg.text or msg.caption or "").lower()
    if not text or not BANNED_WORDS:
        return
    if any(word in text for word in BANNED_WORDS):
        chat_id = update.effective_chat.id
        user_id = msg.from_user.id
        if await is_admin(context, chat_id, user_id):
            return
        try:
            await msg.delete()
        except Exception:
            pass
        await ban(context, chat_id, user_id, "banned word in message")


def keep_alive() -> None:
    """Tiny web server so Render's free tier sees a web service.
    Ping the service URL every few minutes (e.g. UptimeRobot) to stop it sleeping."""
    port = int(os.environ.get("PORT", "10000"))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"Guard bot is running.")

        def log_message(self, *args):
            pass

    HTTPServer(("0.0.0.0", port), Handler).serve_forever()


def main() -> None:
    threading.Thread(target=keep_alive, daemon=True).start()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(ChatMemberHandler(check_new_member, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & ~filters.COMMAND, check_message))
    log.info("Guard bot started. Banned words: %s", BANNED_WORDS)
    app.run_polling(allowed_updates=["message", "chat_member"])


if __name__ == "__main__":
    main()
