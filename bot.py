import asyncio
import logging
import os
import random
import re

import httpx
from telegram import Update
from telegram.ext import (Application, CommandHandler, ContextTypes,
                          MessageHandler, filters)
from telethon import TelegramClient, errors, utils
from telethon.sessions import StringSession
from telethon.tl.functions.channels import EditAdminRequest
from telethon.tl.functions.messages import (CheckChatInviteRequest,
                                            ImportChatInviteRequest,
                                            SendReactionRequest)
from telethon.tl.types import (ChatAdminRights, ChatInviteAlready,
                               ReactionCustomEmoji, ReactionEmoji)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("reactbot")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telethon").setLevel(logging.WARNING)


def env(name):
    v = os.environ.get(name, "").strip()
    if not v:
        raise SystemExit(f"Environment variable missing: {name}")
    return v


API_ID = int(env("API_ID"))
API_HASH = env("API_HASH")
STRING_SESSION = env("STRING_SESSION")
MAIN_BOT_TOKEN = env("MAIN_BOT_TOKEN")
OWNER_ID = int(env("OWNER_ID"))
REACTION_TOKENS = [t.strip() for t in env("BOT_TOKENS").split(",") if t.strip()]

DEFAULT_EMOJIS = ["🔥", "👍", "❤", "🎉", "🤩", "👏", "😍", "💯", "⚡", "🏆",
                  "🥰", "🤯", "😁", "🙏", "👌", "🕊", "🤝", "😎", "💘", "🫡"]
EMOJIS = [e.strip() for e in os.environ.get("REACTION_EMOJIS", "").split(",")
          if e.strip()] or DEFAULT_EMOJIS

# Premium custom emoji IDs (comma separated). Can also be set from the bot chat.
PREMIUM_IDS = [i.strip() for i in os.environ.get("PREMIUM_EMOJI_IDS", "").split(",")
               if i.strip().isdigit()]
USER_PREMIUM = False

ADD_GAP = float(os.environ.get("ADD_GAP_SECONDS", "4"))
TG_API = "https://api.telegram.org"

user = TelegramClient(StringSession(STRING_SESSION), API_ID, API_HASH)
REACTION_BOTS = []   # [(token, username)]
MAIN_USERNAME = None


# ---------- helpers ----------

async def load_reaction_bots():
    bots = []
    async with httpx.AsyncClient(timeout=15) as c:
        for i, tok in enumerate(REACTION_TOKENS, 1):
            try:
                data = (await c.get(f"{TG_API}/bot{tok}/getMe")).json()
                if data.get("ok"):
                    bots.append((tok, data["result"]["username"]))
                else:
                    log.warning("Token #%d invalid: %s", i, data.get("description"))
            except Exception as e:
                log.warning("Token #%d getMe failed: %s", i, e)
    return bots


async def resolve_channel(link):
    link = link.strip()
    m = re.search(r"(?:t\.me|telegram\.me)/(?:\+|joinchat/)([\w-]+)", link)
    if m:  # private invite link
        h = m.group(1)
        info = await user(CheckChatInviteRequest(h))
        if isinstance(info, ChatInviteAlready):
            return info.chat
        updates = await user(ImportChatInviteRequest(h))
        return updates.chats[0]
    m = re.search(r"(?:t\.me|telegram\.me)/([A-Za-z0-9_]+)", link)
    name = m.group(1) if m else link.lstrip("@")
    return await user.get_entity(name)


async def add_one_bot(channel, username):
    # Bots can only join a channel as admins.
    # Lowest-risk permission (invite_users) is given.
    rights = ChatAdminRights(invite_users=True)
    for attempt in range(2):
        try:
            bot = await user.get_input_entity("@" + username)
            await user(EditAdminRequest(channel, bot, rights, rank="reactor"))
            return True, ""
        except errors.FloodWaitError as e:
            log.warning("FloodWait %ss", e.seconds)
            await asyncio.sleep(e.seconds + 1)
        except Exception as e:
            return False, str(e)
    return False, "FloodWait"


async def setup_channel(link):
    channel = await resolve_channel(link)
    title = getattr(channel, "title", link)
    to_add = [u for _, u in REACTION_BOTS]
    if MAIN_USERNAME:
        to_add.insert(0, MAIN_USERNAME)
    ok, bad = [], []
    for uname in to_add:
        done, err = await add_one_bot(channel, uname)
        (ok if done else bad).append(f"@{uname}" + ("" if done else f" ({err[:60]})"))
        await asyncio.sleep(ADD_GAP)
    chat_id = utils.get_peer_id(channel)
    text = f"Channel: {title}\nID: {chat_id}\n\nBots added: {len(ok)}"
    if bad:
        text += "\n\nFailed:\n" + "\n".join(bad)
    return text


async def premium_react(msg):
    """Owner's premium account puts up to 3 big reactions.
    Returns the custom emoji IDs now on the post, so bots can copy them."""
    if not USER_PREMIUM:
        return []
    custom = random.sample(PREMIUM_IDS, min(3, len(PREMIUM_IDS)))
    options = []
    if custom:
        options.append([ReactionCustomEmoji(int(i)) for i in custom])
    # fallback if the channel does not allow custom emoji
    options.append([ReactionEmoji(e) for e in random.sample(EMOJIS, min(3, len(EMOJIS)))])
    try:
        peer = await user.get_input_entity(msg.chat.username or msg.chat_id)
    except Exception as e:
        log.warning("userbot cannot find channel: %s", e)
        return []
    for reaction in options:
        try:
            await user(SendReactionRequest(peer=peer, msg_id=msg.message_id,
                                           reaction=reaction, big=True))
            return custom if isinstance(reaction[0], ReactionCustomEmoji) else []
        except Exception as e:
            log.warning("premium reaction failed: %s", e)
    return []


async def react_one(client, token, idx, chat_id, msg_id, emoji):
    await asyncio.sleep(random.uniform(0.3, 3.0))
    url = f"{TG_API}/bot{token}/setMessageReaction"
    if emoji.isdigit():  # premium custom emoji already placed by the owner
        reaction = {"type": "custom_emoji", "custom_emoji_id": emoji}
    else:
        reaction = {"type": "emoji", "emoji": emoji}
    payload = {"chat_id": chat_id, "message_id": msg_id,
               "reaction": [reaction], "is_big": True}
    for _ in range(2):
        try:
            data = (await client.post(url, json=payload)).json()
            if data.get("ok"):
                return True
            if data.get("error_code") == 429:
                wait = data.get("parameters", {}).get("retry_after", 3)
                await asyncio.sleep(wait + 1)
                continue
            log.warning("bot #%d reaction failed: %s", idx, data.get("description"))
            return False
        except Exception as e:
            log.warning("bot #%d error: %s", idx, e)
            return False
    return False


# ---------- handlers ----------

def is_owner(update: Update):
    return update.effective_user is not None and update.effective_user.id == OWNER_ID


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    context.user_data["wait_link"] = True
    await update.message.reply_text(
        "Send the channel @username or link.\n"
        "(Your userbot account must already be an admin in that channel "
        "with the Add Admins permission.)")


async def cmd_bots(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    names = "\n".join(f"@{u}" for _, u in REACTION_BOTS) or "None"
    await update.message.reply_text(f"Reaction bots ({len(REACTION_BOTS)}):\n{names}")


async def got_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    ids = [e.custom_emoji_id for e in update.message.entities
           if e.type == "custom_emoji"]
    if ids:
        PREMIUM_IDS[:] = list(dict.fromkeys(ids))
        await update.message.reply_text(
            "Premium emoji saved. To keep them after a restart, set:\n"
            "PREMIUM_EMOJI_IDS=" + ",".join(PREMIUM_IDS))
        return
    if not context.user_data.get("wait_link"):
        return
    context.user_data["wait_link"] = False
    await update.message.reply_text("Adding bots, this may take a while...")
    try:
        text = await setup_channel(update.message.text)
        await update.message.reply_text(
            text + "\n\nNew posts in this channel will now get reactions.")
    except Exception as e:
        log.exception("setup failed")
        await update.message.reply_text(f"Error: {e}")


async def on_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.channel_post
    if not msg:
        return
    placed = await premium_react(msg)  # must run before the bots
    pool = EMOJIS[:]
    random.shuffle(pool)
    pool = placed + pool
    async with httpx.AsyncClient(timeout=15) as client:
        await asyncio.gather(*[
            react_one(client, tok, i + 1, msg.chat_id, msg.message_id,
                      pool[i % len(pool)])
            for i, (tok, _) in enumerate(REACTION_BOTS)
        ])


# ---------- main ----------

async def main():
    global REACTION_BOTS, MAIN_USERNAME

    await user.connect()
    if not await user.is_user_authorized():
        raise SystemExit("STRING_SESSION is invalid or has expired.")

    global USER_PREMIUM
    me = await user.get_me()
    USER_PREMIUM = bool(me.premium)
    if me.id != OWNER_ID:
        log.warning("STRING_SESSION account (%s) is not OWNER_ID", me.id)
    log.info("Userbot premium: %s", USER_PREMIUM)
    await user.get_dialogs()  # cache channels for the userbot

    REACTION_BOTS = await load_reaction_bots()
    log.info("Valid reaction bots: %d", len(REACTION_BOTS))

    app = Application.builder().token(MAIN_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start, filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("bots", cmd_bots, filters.ChatType.PRIVATE))
    app.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, got_link))
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, on_channel_post))

    async with app:
        MAIN_USERNAME = (await app.bot.get_me()).username
        await app.start()
        await app.updater.start_polling(
            allowed_updates=["message", "channel_post"],
            drop_pending_updates=True)
        log.info("Running as @%s", MAIN_USERNAME)
        try:
            await asyncio.Event().wait()
        finally:
            await app.updater.stop()
            await app.stop()
            await user.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
