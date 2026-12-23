import asyncio
from datetime import datetime, timedelta, timezone
import html
import io
import logging
import os
import random
import re
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import segno
from dotenv import load_dotenv
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telethon import TelegramClient, errors
from telethon.sessions import StringSession
from telethon.tl.functions.channels import GetForumTopicsRequest, GetFullChannelRequest, JoinChannelRequest
from telethon.tl.functions.messages import ExportChatInviteRequest, GetFullChatRequest, ImportChatInviteRequest

import db

load_dotenv()

BOT_TOKEN = os.environ["BOT_TOKEN"]
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
CONTROL_CHAT_ID = int(os.getenv("CONTROL_CHAT_ID", "-1004407796718"))
GAP_SECONDS = int(os.getenv("GAP_SECONDS", "60"))
DAILY_TZ_NAME = os.getenv("DAILY_TIMEZONE", "Asia/Kolkata")
try:
    DAILY_TZ = ZoneInfo(DAILY_TZ_NAME)
except ZoneInfoNotFoundError:
    DAILY_TZ = timezone(timedelta(hours=5, minutes=30))
ACCOUNT_SEND_GAP = 3
DAILY_LAST_DATE_KEY = "daily_last_date"
MAX_FLOOD_WAIT = 300
GENERAL_TOPIC_ID = 1

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("groupshelp")

clients: dict[int, TelegramClient] = {}
pending: dict[int, dict] = {}
topic_titles: dict[tuple[int, int], str] = {}
round_running = False

DEAD_SESSION_ERRORS = (
    errors.AuthKeyUnregisteredError,
    errors.SessionRevokedError,
    errors.SessionExpiredError,
    errors.UserDeactivatedError,
    errors.UserDeactivatedBanError,
)

HELP = (
    "<b>Commands</b>\n"
    "/addaccount – log in a userbot account by QR code\n"
    "/accounts – list accounts\n"
    "/delaccount &lt;id&gt; – log out and remove an account\n\n"
    "/addad – save the next text message as an ad\n"
    "/ads – list ads\n"
    "/delad &lt;id&gt; – delete an ad\n\n"
    "/addgroup &lt;chat id&gt; – add a group (bot must be admin there)\n"
    "/groups – list groups\n"
    "/delgroup &lt;id&gt; – remove a group\n\n"
    "/post – pick a group; every logged-in account sends one ad, {gap}s apart\n"
    "/daily – multitask all accounts across every group (once per day, resets 12 AM)\n"
    "/cancel – cancel the current step"
)


def is_admin(update: Update) -> bool:
    return bool(update.effective_user) and update.effective_user.id in ADMIN_IDS


def admin_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not is_admin(update):
            return
        return await func(update, context)

    return wrapper


def control_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.effective_chat or update.effective_chat.id != CONTROL_CHAT_ID:
            return
        return await func(update, context)

    return wrapper


def new_client(session: str = "") -> TelegramClient:
    return TelegramClient(StringSession(session), API_ID, API_HASH)


async def ask(update: Update, text: str):
    await update.effective_chat.send_message(
        text, parse_mode=ParseMode.HTML, reply_markup=ForceReply(selective=False)
    )


async def drop_pending(user_id: int):
    state = pending.pop(user_id, None)
    if not state:
        return
    task = state.get("task")
    if task and task is not asyncio.current_task():
        task.cancel()
    await delete_qr(state)
    if state.get("client"):
        try:
            await state["client"].disconnect()
        except Exception:
            pass


# ---------- start / help ----------

@admin_only
@control_only
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP.format(gap=GAP_SECONDS), parse_mode=ParseMode.HTML)


@admin_only
@control_only
async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    had = update.effective_user.id in pending
    await drop_pending(update.effective_user.id)
    await update.message.reply_text("Cancelled." if had else "Nothing to cancel.")


# ---------- accounts ----------

QR_TTL = 300


@admin_only
@control_only
async def cmd_addaccount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    await drop_pending(uid)
    client = new_client()
    await client.connect()
    try:
        qr = await client.qr_login()
    except Exception as e:
        await client.disconnect()
        await update.message.reply_text(f"Couldn't start QR login: {e}")
        return
    state = {"step": "qr", "client": client}
    pending[uid] = state
    state["photo"] = await update.effective_chat.send_photo(qr_png(qr.url), caption=QR_CAPTION)
    state["task"] = context.application.create_task(qr_wait(update, context, state, qr))


QR_CAPTION = (
    "Scan this QR code with the account you want to add:\n"
    "Telegram app → Settings → Devices → Link Desktop Device.\n"
    "The code refreshes by itself. /cancel to stop."
)


def qr_png(url: str) -> io.BytesIO:
    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind="png", scale=10, border=4)
    buf.seek(0)
    buf.name = "qr.png"
    return buf


async def delete_qr(state: dict):
    photo = state.pop("photo", None)
    if photo:
        try:
            await photo.delete()
        except Exception:
            pass


async def qr_wait(update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict, qr):
    uid = update.effective_user.id
    deadline = time.monotonic() + QR_TTL
    try:
        while True:
            try:
                await qr.wait()
                break
            except asyncio.TimeoutError:
                if time.monotonic() > deadline:
                    await delete_qr(state)
                    await drop_pending(uid)
                    await update.effective_chat.send_message("QR code expired. Run /addaccount again.")
                    return
                await qr.recreate()
                try:
                    await state["photo"].edit_media(InputMediaPhoto(qr_png(qr.url), caption=QR_CAPTION))
                except Exception:
                    log.exception("QR refresh failed")
    except errors.SessionPasswordNeededError:
        await delete_qr(state)
        state["step"] = "password"
        await ask(update, "This account has 2FA. Reply with its password (I'll delete your message).")
        return
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.exception("QR login failed")
        await delete_qr(state)
        await drop_pending(uid)
        await update.effective_chat.send_message(f"QR login failed: {e}\nRun /addaccount again.")
        return
    await delete_qr(state)
    await finish_login(update, context, state)


async def login_password(update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict, text: str):
    try:
        await update.message.delete()
    except Exception:
        pass
    client: TelegramClient = state["client"]
    try:
        await client.sign_in(password=text)
    except errors.PasswordHashInvalidError:
        await ask(update, "Wrong 2FA password. Reply with it again or /cancel.")
        return
    await finish_login(update, context, state)


async def join_all_groups_for_account(app: Application, chat_id: int, acc: dict, client: TelegramClient, groups: list[dict]):
    status = await app.bot.send_message(
        chat_id,
        f"Account #{acc['id']}: joining {len(groups)} saved group(s)…",
    )
    joined = 0
    failed_titles = []
    for idx, g in enumerate(groups):
        if acc["id"] not in clients or clients.get(acc["id"]) is not client:
            break
        try:
            await resolve_group(client, g, bot=app.bot)
            joined += 1
        except errors.FloodWaitError as e:
            if e.seconds <= MAX_FLOOD_WAIT:
                await asyncio.sleep(e.seconds + 1)
                try:
                    await resolve_group(client, g, bot=app.bot)
                    joined += 1
                except Exception as e2:
                    log.warning("account #%s couldn't join %s: %s", acc["id"], g["chat_id"], e2)
                    failed_titles.append(g["title"] or str(g["chat_id"]))
            else:
                log.warning("account #%s flood wait %ss joining %s", acc["id"], e.seconds, g["chat_id"])
                failed_titles.append(g["title"] or str(g["chat_id"]))
        except Exception as e:
            log.warning("account #%s couldn't join %s: %s", acc["id"], g["chat_id"], e)
            failed_titles.append(g["title"] or str(g["chat_id"]))
        if idx + 1 < len(groups):
            await asyncio.sleep(3)
    msg = f"Account #{acc['id']}: joined {joined}/{len(groups)} saved group(s)."
    if failed_titles:
        msg += "\nCouldn't join: " + ", ".join(failed_titles[:10])
    try:
        await status.edit_text(msg)
    except Exception:
        pass


async def finish_login(update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict):
    client: TelegramClient = state["client"]
    me = await client.get_me()
    name = " ".join(x for x in (me.first_name, me.last_name) if x) or str(me.id)
    phone = f"+{me.phone}" if me.phone else str(me.id)
    acc = db.save_account(phone, me.id, name, client.session.save())
    old = clients.pop(acc["id"], None)
    if old and old is not client:
        await old.disconnect()
    clients[acc["id"]] = client
    pending.pop(update.effective_user.id, None)
    await update.effective_chat.send_message(
        f"Logged in: <b>{html.escape(name)}</b> ({phone}) as account #{acc['id']}.",
        parse_mode=ParseMode.HTML,
    )
    groups = db.list_groups()
    if groups:
        context.application.create_task(
            join_all_groups_for_account(context.application, update.effective_chat.id, acc, client, groups)
        )


@admin_only
@control_only
async def cmd_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    accs = db.list_accounts()
    if not accs:
        await update.message.reply_text("No accounts. Use /addaccount.")
        return
    lines = []
    for a in accs:
        status = "online" if a["id"] in clients else ("offline" if a["active"] else "logged out")
        lines.append(f"#{a['id']} {html.escape(a['name'] or '')} – {a['phone']} – {status}")
    await update.message.reply_text("<b>Accounts</b>\n" + "\n".join(lines), parse_mode=ParseMode.HTML)


@admin_only
@control_only
async def cmd_delaccount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or not context.args[0].lstrip("#").isdigit():
        await update.message.reply_text("Usage: /delaccount <id> (see /accounts)")
        return
    acc_id = int(context.args[0].lstrip("#"))
    acc = db.get_account(acc_id)
    if not acc:
        await update.message.reply_text("No such account.")
        return
    client = clients.pop(acc_id, None)
    if client:
        try:
            await client.log_out()
        except Exception:
            await client.disconnect()
    db.delete_account(acc_id)
    await update.message.reply_text(f"Account #{acc_id} logged out and removed.")


# ---------- ads ----------

@admin_only
@control_only
async def cmd_addad(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await drop_pending(update.effective_user.id)
    pending[update.effective_user.id] = {"step": "ad"}
    await ask(update, "Reply with the ad text (formatting is kept). /cancel to stop.")


@admin_only
@control_only
async def cmd_ads(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ads = db.list_ads()
    if not ads:
        await update.message.reply_text("No ads. Use /addad.")
        return
    await update.message.reply_text(f"{len(ads)} ad(s):")
    for ad in ads:
        await update.effective_chat.send_message(
            f"<b>#{ad['id']}</b>\n{ad['text']}", parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )


@admin_only
@control_only
async def cmd_delad(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or not context.args[0].lstrip("#").isdigit():
        await update.message.reply_text("Usage: /delad <id> (see /ads)")
        return
    ok = db.delete_ad(int(context.args[0].lstrip("#")))
    await update.message.reply_text("Ad deleted." if ok else "No such ad.")


# ---------- groups ----------

def parse_group_ref(ref: str):
    ref = ref.strip()
    if re.fullmatch(r"-?\d+", ref):
        return int(ref)
    m = re.fullmatch(r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{4,})/?", ref)
    if m:
        return "@" + m.group(1)
    if re.fullmatch(r"@?[A-Za-z0-9_]{4,}", ref):
        return "@" + ref.lstrip("@")
    return None


@admin_only
@control_only
async def cmd_addgroup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot = context.bot
    chat_ref = parse_group_ref(context.args[0]) if context.args else None
    if chat_ref is None:
        await update.message.reply_text(
            "Usage: /addgroup <chat id>, e.g. /addgroup -1001234567890\n"
            "Add the bot to that group as admin first."
        )
        return
    if chat_ref == CONTROL_CHAT_ID:
        await update.message.reply_text("That's this control chat.")
        return
    try:
        chat = await bot.get_chat(chat_ref)
        admins = await bot.get_chat_administrators(chat.id)
    except Exception as e:
        await update.effective_message.reply_text(f"Can't read that group (is the bot admin in it?): {e}")
        return
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await update.effective_message.reply_text("That's not a group.")
        return
    me = next((a for a in admins if a.user.id == bot.id), None)
    if not me:
        await update.effective_message.reply_text("Make the bot an admin in that group first.")
        return
    owner = next((a.user for a in admins if a.status == ChatMemberStatus.OWNER), None)
    link = f"https://t.me/{chat.username}" if chat.username else chat.invite_link
    if not link:
        try:
            link = await bot.export_chat_invite_link(chat.id)
        except Exception:
            link = None
    owner_name = (owner.full_name + (f" (@{owner.username})" if owner.username else "")) if owner else None
    g = db.save_group(chat.id, chat.title, link, owner.id if owner else None, owner_name)
    owner_text = f"{owner_name} ({owner.id})" if owner else "not found"
    status = await update.effective_message.reply_text(f"Group #{g['id']} saved: {chat.title}\nOwner: {owner_text}")
    note = await leave_group(bot, g, bool(chat.username))
    await status.edit_text(status.text + note)


@admin_only
@control_only
async def cmd_groups(update: Update, context: ContextTypes.DEFAULT_TYPE):
    groups = db.list_groups()
    if not groups:
        await update.message.reply_text("No groups. Use /addgroup <chat id>.")
        return
    lines = [
        f"#{g['id']} {html.escape(g['title'] or '')} (<code>{g['chat_id']}</code>)\n"
        f"   owner: {html.escape(g['owner_name'] or '?')} (<code>{g['owner_id'] or '?'}</code>)"
        for g in groups
    ]
    await update.message.reply_text("<b>Groups</b>\n" + "\n".join(lines), parse_mode=ParseMode.HTML)


@admin_only
@control_only
async def cmd_delgroup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or not context.args[0].lstrip("#").isdigit():
        await update.message.reply_text("Usage: /delgroup <id> (see /groups)")
        return
    ok = db.delete_group(int(context.args[0].lstrip("#")))
    await update.message.reply_text("Group removed." if ok else "No such group.")


# ---------- posting ----------

async def join_by_link(client: TelegramClient, link: str):
    m = re.search(r"t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]+)", link)
    try:
        if m:
            await client(ImportChatInviteRequest(m.group(1)))
        else:
            await client(JoinChannelRequest(link.rstrip("/").rsplit("/", 1)[-1]))
    except errors.UserAlreadyParticipantError:
        pass


async def fetch_fresh_invite_link(group: dict, exclude_client: TelegramClient | None = None, bot=None) -> str | None:
    chat_id = group["chat_id"]
    if bot is not None:
        try:
            invite = await bot.create_chat_invite_link(chat_id)
            if getattr(invite, "invite_link", None):
                return invite.invite_link
        except Exception:
            pass
        try:
            chat = await bot.get_chat(chat_id)
            if getattr(chat, "username", None):
                return f"https://t.me/{chat.username}"
            if getattr(chat, "invite_link", None):
                return chat.invite_link
        except Exception:
            pass
        try:
            link = await bot.export_chat_invite_link(chat_id)
            if link:
                return link
        except Exception:
            pass

    for other_client in list(clients.values()):
        if other_client is exclude_client:
            continue
        try:
            peer = await other_client.get_input_entity(chat_id)
        except Exception:
            continue
        try:
            entity = await other_client.get_entity(peer)
            if getattr(entity, "username", None):
                return f"https://t.me/{entity.username}"
        except Exception:
            pass
        try:
            if hasattr(peer, "chat_id") and not hasattr(peer, "channel_id"):
                full = await other_client(GetFullChatRequest(peer.chat_id))
            else:
                full = await other_client(GetFullChannelRequest(peer))
            exp = getattr(getattr(full, "full_chat", None), "exported_invite", None)
            if getattr(exp, "link", None):
                return exp.link
        except Exception:
            pass
        try:
            exp = await other_client(ExportChatInviteRequest(peer))
            if getattr(exp, "link", None):
                return exp.link
        except Exception:
            pass
    return None


async def resolve_group(client: TelegramClient, group: dict, bot=None, force_join: bool = False):
    if not force_join:
        try:
            return await client.get_input_entity(group["chat_id"])
        except (ValueError, TypeError):
            pass
        await client.get_dialogs(limit=300)
        try:
            return await client.get_input_entity(group["chat_id"])
        except (ValueError, TypeError):
            pass

    saved_link = group.get("link")
    joined = False
    last_err = None
    if saved_link:
        try:
            await join_by_link(client, saved_link)
            joined = True
        except Exception as e:
            last_err = e

    if not joined:
        fresh_link = await fetch_fresh_invite_link(group, exclude_client=client, bot=bot)
        if fresh_link and fresh_link != saved_link:
            db.update_group_link(group["id"], fresh_link)
            group["link"] = fresh_link
            await join_by_link(client, fresh_link)
            joined = True
        elif fresh_link and not saved_link:
            db.update_group_link(group["id"], fresh_link)
            group["link"] = fresh_link
            await join_by_link(client, fresh_link)
            joined = True

    if not joined:
        if last_err:
            raise last_err
        raise RuntimeError("not a member of the group (no working invite link)")

    await client.get_dialogs(limit=50)
    return await client.get_input_entity(group["chat_id"])


NOT_JOINED_ERRORS = tuple(
    e
    for e in (
        errors.ChannelPrivateError,
        errors.ChatWriteForbiddenError,
        getattr(errors, "UserNotParticipantError", None),
    )
    if e is not None
)


async def send_ad(client: TelegramClient, peer, text: str, topic_id: int | None = None):
    reply_to = topic_id if topic_id and topic_id != GENERAL_TOPIC_ID else None
    try:
        await client.send_message(peer, text, parse_mode="html", reply_to=reply_to)
    except (errors.FloodWaitError, errors.SlowModeWaitError) as e:
        if e.seconds > MAX_FLOOD_WAIT:
            raise
        await asyncio.sleep(e.seconds + 1)
        await client.send_message(peer, text, parse_mode="html", reply_to=reply_to)


async def send_ad_with_autojoin(client: TelegramClient, group: dict, peer, text: str, topic_id: int | None = None, bot=None):
    try:
        await send_ad(client, peer, text, topic_id)
    except NOT_JOINED_ERRORS:
        peer = await resolve_group(client, group, bot=bot, force_join=True)
        await send_ad(client, peer, text, topic_id)


async def fetch_topics(group: dict, bot=None) -> list[tuple[int, str]] | None:
    """Topics of a forum group via the userbots; None if the group has no topics."""
    last_error = None
    for acc_id, client in list(clients.items()):
        try:
            peer = await resolve_group(client, group, bot=bot)
            entity = await client.get_entity(peer)
            if not getattr(entity, "forum", False):
                return None
            res = await client(GetForumTopicsRequest(peer, offset_date=None, offset_id=0, offset_topic=0, limit=100))
            return [
                (t.id, t.title)
                for t in res.topics
                if getattr(t, "title", None) and t.id != GENERAL_TOPIC_ID and not getattr(t, "closed", False)
            ]
        except DEAD_SESSION_ERRORS:
            continue
        except Exception as e:
            last_error = e
    raise RuntimeError(f"no account could read the topics ({last_error})")


async def run_round(app: Application, chat_id: int, group: dict, topic: tuple[int, str] | None = None):
    accounts = [a for a in db.list_accounts(active_only=True) if a["id"] in clients]
    ads = db.list_ads()
    if not accounts or not ads:
        await app.bot.send_message(chat_id, "No online accounts or no ads right now, nothing was posted.")
        return 0

    pool: list[dict] = []
    lines = [f"Posting to <b>{html.escape(group['title'] or str(group['chat_id']))}</b> – "
             f"{len(accounts)} account(s), {GAP_SECONDS}s gap"]
    if topic:
        lines[0] += f"\nTopic: <b>{html.escape(topic[1])}</b>"
    status = await app.bot.send_message(chat_id, "\n".join(lines), parse_mode=ParseMode.HTML)

    async def update_status():
        try:
            await status.edit_text("\n".join(lines), parse_mode=ParseMode.HTML)
        except Exception:
            pass

    sent = 0
    last_sent = 0.0
    for acc in accounts:
        client = clients.get(acc["id"])
        label = f"#{acc['id']} {html.escape(acc['name'] or acc['phone'])}"
        if not client:
            lines.append(f"{label}: skipped (offline)")
            continue
        if not pool:
            pool = random.sample(ads, len(ads))
        ad = pool.pop()
        try:
            peer = await resolve_group(client, group, bot=app.bot)
            wait = last_sent + GAP_SECONDS - time.monotonic()
            if last_sent and wait > 0:
                lines.append(f"{label}: waiting {int(wait)}s…")
                await update_status()
                await asyncio.sleep(wait)
                lines.pop()
            await send_ad_with_autojoin(client, group, peer, ad["text"], topic[0] if topic else None, bot=app.bot)
            last_sent = time.monotonic()
            sent += 1
            lines.append(f"{label}: sent ad #{ad['id']}")
        except DEAD_SESSION_ERRORS as e:
            db.set_account_active(acc["id"], False)
            clients.pop(acc["id"], None)
            lines.append(f"{label}: session dead ({type(e).__name__}), removed from rotation")
        except errors.FloodWaitError as e:
            lines.append(f"{label}: skipped, Telegram flood wait {e.seconds}s")
        except errors.PeerFloodError:
            lines.append(f"{label}: skipped, account is limited by Telegram (PeerFlood) – rest it")
        except (errors.ChatWriteForbiddenError, errors.UserBannedInChannelError, errors.ChannelPrivateError) as e:
            lines.append(f"{label}: can't write in group ({type(e).__name__})")
        except Exception as e:
            log.exception("send failed for account %s", acc["id"])
            lines.append(f"{label}: failed ({html.escape(str(e))[:120]})")
        await update_status()

    lines.append(f"\nDone: {sent}/{len(accounts)} sent.")
    await update_status()
    return sent


async def start_round(update: Update, context: ContextTypes.DEFAULT_TYPE, group: dict, topic=None):
    global round_running
    if round_running:
        await update.effective_chat.send_message("A round is already running. Wait for it to finish and try again.")
        return
    if topic:
        db.record_topic_usage(group["id"], topic[0], topic[1])
    round_running = True
    chat_id = update.effective_chat.id

    async def job():
        global round_running
        try:
            await run_round(context.application, chat_id, group, topic)
        except Exception:
            log.exception("round failed")
            await context.bot.send_message(chat_id, "Round crashed, check logs.")
        finally:
            round_running = False

    context.application.create_task(job())


def daily_now() -> datetime:
    return datetime.now(DAILY_TZ)


def time_until_midnight(now: datetime) -> str:
    next_midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    secs = max(0, int((next_midnight - now).total_seconds()))
    hours, rem = divmod(secs, 3600)
    minutes = rem // 60
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours}h"
    if minutes:
        return f"{minutes}m"
    return "<1m"


async def pick_daily_topic(
    group: dict,
    order: list[dict],
    account_locks: dict[int, asyncio.Lock],
    bot=None,
) -> tuple[int, str] | None:
    topics = None
    found = False
    for acc in order:
        lock = account_locks[acc["id"]]
        async with lock:
            client = clients.get(acc["id"])
            if not client:
                continue
            try:
                peer = await resolve_group(client, group, bot=bot)
                entity = await client.get_entity(peer)
                if not getattr(entity, "forum", False):
                    return None
                res = await client(
                    GetForumTopicsRequest(peer, offset_date=None, offset_id=0, offset_topic=0, limit=100)
                )
                topics = [
                    (t.id, t.title)
                    for t in res.topics
                    if getattr(t, "title", None) and t.id != GENERAL_TOPIC_ID and not getattr(t, "closed", False)
                ]
                found = True
                break
            except DEAD_SESSION_ERRORS:
                continue
            except Exception:
                continue
    if not found:
        top = db.get_most_used_topic(group["id"])
        if top:
            title = top["topic_title"] or ("General" if top["topic_id"] == GENERAL_TOPIC_ID else str(top["topic_id"]))
            return (top["topic_id"], title)
        return None
    open_map = {GENERAL_TOPIC_ID: "General", **{tid: title for tid, title in (topics or [])}}
    for row in db.list_topic_usage(group["id"]):
        tid = row["topic_id"]
        if tid in open_map:
            return (tid, open_map[tid])
    return (GENERAL_TOPIC_ID, "General")


async def run_daily(
    app: Application,
    chat_id: int,
    groups: list[dict],
    accounts: list[dict],
    ads: list[dict],
) -> int:
    group_status = [f"• {html.escape(g['title'] or str(g['chat_id']))}: starting…" for g in groups]
    header = (
        f"Daily post – {len(groups)} group(s), {len(accounts)} account(s), "
        f"{GAP_SECONDS}s gap per group"
    )
    status = await app.bot.send_message(
        chat_id,
        header + "\n\n" + "\n".join(group_status),
        parse_mode=ParseMode.HTML,
    )
    status_lock = asyncio.Lock()
    last_edit = 0.0

    async def update_status(force: bool = False, footer: str = ""):
        nonlocal last_edit
        async with status_lock:
            now = time.monotonic()
            if not force and now - last_edit < 2.0:
                return
            last_edit = now
            body = header + "\n\n" + "\n".join(group_status)
            if footer:
                body += "\n\n" + footer
            if len(body) > 4000:
                body = body[:3990] + "\n…"
            try:
                await status.edit_text(body, parse_mode=ParseMode.HTML)
            except Exception:
                pass

    account_locks = {a["id"]: asyncio.Lock() for a in accounts}
    account_last_sent: dict[int, float] = {}

    async def post_group(idx: int, group: dict) -> int:
        title = html.escape(group["title"] or str(group["chat_id"]))
        order = accounts[idx % len(accounts) :] + accounts[: idx % len(accounts)]
        topic = await pick_daily_topic(group, order, account_locks, bot=app.bot)
        topic_label = f" ({html.escape(topic[1])})" if topic else ""
        pool: list[dict] = []
        sent = 0
        failed = 0
        last_sent = 0.0

        def set_line(done: bool = False):
            extra = f" ({failed} failed)" if failed else ""
            mark = " ✓" if done else ""
            group_status[idx] = f"• {title}{topic_label}: {sent}/{len(order)} sent{extra}{mark}"

        set_line()
        await update_status()

        for acc in order:
            if not pool:
                pool = random.sample(ads, len(ads))
            ad = pool.pop()
            if last_sent:
                wait = last_sent + GAP_SECONDS - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
            async with account_locks[acc["id"]]:
                client = clients.get(acc["id"])
                if not client:
                    failed += 1
                    set_line()
                    await update_status()
                    continue
                acc_prev = account_last_sent.get(acc["id"], 0.0)
                if acc_prev:
                    acc_wait = acc_prev + ACCOUNT_SEND_GAP - time.monotonic()
                    if acc_wait > 0:
                        await asyncio.sleep(acc_wait)
                try:
                    peer = await resolve_group(client, group, bot=app.bot)
                    await send_ad_with_autojoin(client, group, peer, ad["text"], topic[0] if topic else None, bot=app.bot)
                    now = time.monotonic()
                    account_last_sent[acc["id"]] = now
                    last_sent = now
                    sent += 1
                except DEAD_SESSION_ERRORS as e:
                    db.set_account_active(acc["id"], False)
                    clients.pop(acc["id"], None)
                    failed += 1
                    log.warning("daily: account #%s session dead (%s)", acc["id"], type(e).__name__)
                except (
                    errors.FloodWaitError,
                    errors.PeerFloodError,
                    errors.ChatWriteForbiddenError,
                    errors.UserBannedInChannelError,
                    errors.ChannelPrivateError,
                ) as e:
                    failed += 1
                    log.warning("daily: account #%s failed in %s (%s)", acc["id"], group["chat_id"], type(e).__name__)
                except Exception:
                    failed += 1
                    log.exception("daily: send failed for account %s in group %s", acc["id"], group["chat_id"])
            set_line()
            await update_status()

        set_line(done=True)
        await update_status()
        return sent

    results = await asyncio.gather(*(post_group(i, g) for i, g in enumerate(groups)))
    total_sent = sum(results)
    total_target = len(groups) * len(accounts)
    await update_status(
        force=True,
        footer=f"Done: {total_sent}/{total_target} sent across {len(groups)} group(s).",
    )
    return total_sent


@control_only
async def cmd_daily(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global round_running
    now = daily_now()
    today = now.strftime("%Y-%m-%d")
    if db.get_setting(DAILY_LAST_DATE_KEY) == today:
        tz_label = now.tzname() or DAILY_TZ_NAME
        await update.message.reply_text(
            f"Daily post already used today. Resets at 12:00 AM {tz_label} (in {time_until_midnight(now)})."
        )
        return
    if round_running:
        await update.message.reply_text("A round is already running. Wait for it to finish and try again.")
        return
    groups = db.list_groups()
    if not groups:
        await update.message.reply_text("No groups available right now.")
        return
    accounts = [a for a in db.list_accounts(active_only=True) if a["id"] in clients]
    ads = db.list_ads()
    if not accounts or not ads:
        await update.message.reply_text("No online accounts or no ads right now, nothing was posted.")
        return

    round_running = True
    db.set_setting(DAILY_LAST_DATE_KEY, today)
    chat_id = update.effective_chat.id

    async def job():
        global round_running
        try:
            await run_daily(context.application, chat_id, groups, accounts, ads)
        except Exception:
            log.exception("daily round failed")
            await context.bot.send_message(chat_id, "Daily round crashed, check logs.")
        finally:
            round_running = False

    context.application.create_task(job())


def groups_keyboard(uid: int, groups: list[dict]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(g["title"] or str(g["chat_id"]), callback_data=f"post:{uid}:{g['id']}")] for g in groups]
    )


async def show_groups(chat, uid: int):
    groups = db.list_groups()
    if not groups:
        await chat.send_message("No groups available right now.")
        return
    await chat.send_message("Post to which group?", reply_markup=groups_keyboard(uid, groups))


@control_only
async def cmd_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_groups(update.effective_chat, update.effective_user.id)


async def cb_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    parts = q.data.split(":")
    uid = int(parts[1])
    if update.effective_chat.id != CONTROL_CHAT_ID or q.from_user.id != uid:
        await q.answer()
        return
    group = db.get_group(int(parts[2]))
    await q.answer()
    if not group:
        await q.edit_message_text("Group no longer exists.")
        return
    title = group["title"] or str(group["chat_id"])

    if len(parts) == 4:
        topic_id = int(parts[3])
        topic_title = topic_titles.get((group["id"], topic_id), "General" if topic_id == GENERAL_TOPIC_ID else str(topic_id))
        await q.edit_message_text(f"Starting round for {title} → {topic_title}…")
        await start_round(update, context, group, (topic_id, topic_title))
        return

    try:
        topics = await fetch_topics(group, bot=context.bot)
    except Exception:
        log.exception("topics failed")
        await q.edit_message_text(f"Couldn't reach {title} with any account. Try again later.")
        return
    if topics is None:
        await q.edit_message_text(f"Starting round for {title}…")
        await start_round(update, context, group, None)
        return
    topic_titles[(group["id"], GENERAL_TOPIC_ID)] = "General"
    for tid, ttitle in topics:
        topic_titles[(group["id"], tid)] = ttitle
    kb = [[InlineKeyboardButton("General", callback_data=f"post:{uid}:{group['id']}:{GENERAL_TOPIC_ID}")]]
    kb += [[InlineKeyboardButton(t, callback_data=f"post:{uid}:{group['id']}:{tid}")] for tid, t in topics]
    await q.edit_message_text(f"{title} – post in which topic?", reply_markup=InlineKeyboardMarkup(kb))


# ---------- text input router ----------

@control_only
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    reply_to = update.message.reply_to_message
    if not reply_to or not reply_to.from_user or reply_to.from_user.id != context.bot.id:
        return
    state = pending.get(update.effective_user.id)
    if not state:
        return
    if not is_admin(update):
        return
    text = update.message.text
    step = state["step"]
    try:
        if step == "password":
            await login_password(update, context, state, text)
        elif step == "ad":
            ad_id = db.add_ad(update.message.text_html)
            pending.pop(update.effective_user.id, None)
            await update.message.reply_text(f"Ad #{ad_id} saved.")
    except Exception as e:
        log.exception("step %s failed", step)
        await drop_pending(update.effective_user.id)
        await update.effective_chat.send_message(f"Failed: {e}\nStart again.")


# ---------- lifecycle ----------

async def leave_group(bot, g: dict, public: bool) -> str:
    note = ""
    if not public:
        # private group: the bot's invite link may stop working once it leaves, so join the accounts first
        joined = 0
        for acc_id, client in list(clients.items()):
            try:
                await resolve_group(client, g, bot=bot)
                joined += 1
            except Exception as e:
                log.warning("account #%s couldn't join %s: %s", acc_id, g["chat_id"], e)
            await asyncio.sleep(3)
        note += f"\nPrivate group: {joined}/{len(clients)} online account(s) are in it."
    try:
        await bot.leave_chat(g["chat_id"])
        note += "\nThe bot left the group."
    except Exception as e:
        note += f"\nCouldn't leave the group: {e}"
    return note


async def leave_saved_groups(app: Application):
    for g in db.list_groups():
        try:
            member = await app.bot.get_chat_member(g["chat_id"], app.bot.id)
            if member.status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
                continue
            chat = await app.bot.get_chat(g["chat_id"])
        except Exception:
            continue
        note = await leave_group(app.bot, g, bool(chat.username))
        log.info("group %s (%s):%s", g["chat_id"], g["title"], note.replace("\n", " "))


async def post_init(app: Application):
    for acc in db.list_accounts(active_only=True):
        client = new_client(acc["session"])
        try:
            await client.connect()
            if await client.is_user_authorized():
                clients[acc["id"]] = client
                log.info("account #%s %s online", acc["id"], acc["phone"])
                continue
            log.warning("account #%s %s is logged out", acc["id"], acc["phone"])
            db.set_account_active(acc["id"], False)
        except Exception:
            log.exception("account #%s failed to connect", acc["id"])
        await client.disconnect()
    log.info("control_chat=%s admins=%s gap=%ss accounts_online=%s", CONTROL_CHAT_ID, sorted(ADMIN_IDS), GAP_SECONDS, len(clients))
    asyncio.create_task(leave_saved_groups(app))


async def post_shutdown(app: Application):
    for client in list(clients.values()):
        try:
            await client.disconnect()
        except Exception:
            pass


def main():
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("addaccount", cmd_addaccount))
    app.add_handler(CommandHandler("accounts", cmd_accounts))
    app.add_handler(CommandHandler("delaccount", cmd_delaccount))
    app.add_handler(CommandHandler("addad", cmd_addad))
    app.add_handler(CommandHandler("ads", cmd_ads))
    app.add_handler(CommandHandler("delad", cmd_delad))
    app.add_handler(CommandHandler("addgroup", cmd_addgroup))
    app.add_handler(CommandHandler("groups", cmd_groups))
    app.add_handler(CommandHandler("delgroup", cmd_delgroup))
    app.add_handler(CommandHandler("post", cmd_post))
    app.add_handler(CommandHandler("daily", cmd_daily))
    app.add_handler(CallbackQueryHandler(cb_post, pattern=r"^post:\d+:\d+(:\d+)?$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
