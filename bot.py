"""
YouTube Shorts Scheduler Bot
-----------------------------
Telegram bot that lets you upload videos, add a caption and schedule date/time,
then automatically posts them to your YouTube channel as Shorts.

Also supports auto-reposting from a source YouTube channel daily,
and daily Amharic quote Shorts (see quote_feature.py).

ENV VARS:
  BOT_TOKEN=              Telegram bot token
  ADMIN_ID=               Your Telegram user ID
  YOUTUBE_CLIENT_SECRET=  Path to client_secret JSON file (or inline JSON string)
  YOUTUBE_TOKEN_FILE=     Path to store OAuth token (default: token.json)
  YOUTUBE_TOKEN=          Full token JSON string (for Render, overrides file)
  DATABASE_URL=           PostgreSQL connection string (Neon)
  PORT=                   HTTP port for Render (default: 10000)
"""

import asyncio
import json
import os
import logging
import tempfile
import subprocess
import aiohttp
from aiohttp import web
from datetime import datetime, time as dtime
from dotenv import load_dotenv

from telegram import Update, ReplyKeyboardMarkup, ReplyKeyboardRemove
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ConversationHandler,
    ContextTypes, filters
)

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
import psycopg
from urllib.parse import urlparse, parse_qs

load_dotenv()

import book_feature
import quote_feature  # after load_dotenv so QUOTE_* settings in .env are seen

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN             = os.environ["BOT_TOKEN"]
ADMIN_ID              = int(os.environ.get("ADMIN_ID", "0"))
DATABASE_URL          = os.environ["DATABASE_URL"]
YOUTUBE_CLIENT_SECRET = os.environ.get("YOUTUBE_CLIENT_SECRET", "./client_secret.json")
YOUTUBE_TOKEN_FILE    = os.environ.get("YOUTUBE_TOKEN_FILE", "./token.json")

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

# Conversation states
WAIT_VIDEO, WAIT_TITLE, WAIT_SCHEDULE = range(3)


# ── DB ────────────────────────────────────────────────────────────────────────

def get_conn():
    return psycopg.connect(DATABASE_URL)


def init_db():
    with get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS scheduled_videos (
                id SERIAL PRIMARY KEY,
                file_id TEXT,
                source_url TEXT,
                title TEXT NOT NULL,
                description TEXT DEFAULT '',
                scheduled_at TIMESTAMP NOT NULL,
                posted BOOLEAN DEFAULT FALSE,
                posted_at TIMESTAMP,
                youtube_id TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        conn.commit()


def get_setting(key: str, default: str = "") -> str:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT value FROM bot_settings WHERE key=%s", (key,)
        ).fetchone()
    return row[0] if row else default


def set_setting(key: str, value: str):
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO bot_settings (key, value) VALUES (%s, %s)
            ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value
        """, (key, value))
        conn.commit()


# ── YouTube auth ──────────────────────────────────────────────────────────────

def get_youtube_service():
    creds = None
    # token saved by /authcode (database) wins over env var and file
    token_json = get_setting("youtube_token", "") or os.environ.get("YOUTUBE_TOKEN", "")
    if token_json.strip().startswith("{"):
        creds = Credentials.from_authorized_user_info(json.loads(token_json), SCOPES)
    elif os.path.exists(YOUTUBE_TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(YOUTUBE_TOKEN_FILE, SCOPES)

    if creds and creds.refresh_token and not creds.valid:
        try:
            creds.refresh(Request())
        except Exception as e:
            raise RuntimeError(f"YouTube login expired. Send /auth ({e})")
        set_setting("youtube_token", creds.to_json())

    if not creds or not creds.valid:
        raise RuntimeError("YouTube not authorized. Send /auth")

    return build("youtube", "v3", credentials=creds)


async def cmd_auth(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        raw = YOUTUBE_CLIENT_SECRET.strip()
        if not raw.startswith("{") and os.path.exists(raw):
            with open(raw) as f:
                raw = f.read()
        if raw.startswith("{"):
            config = json.loads(raw)
        else:
            # no client file: reuse the client id/secret stored in YOUTUBE_TOKEN
            old = json.loads(os.environ.get("YOUTUBE_TOKEN") or get_setting("youtube_token", "") or "{}")
            config = {"installed": {
                "client_id": old["client_id"],
                "client_secret": old["client_secret"],
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
            }}
        flow = InstalledAppFlow.from_client_config(
            config, SCOPES, redirect_uri="http://localhost:8080/")
        url, _ = flow.authorization_url(access_type="offline", prompt="consent")
    except Exception as e:
        await update.message.reply_text(f"❌ YOUTUBE_CLIENT_SECRET problem:\n{e}")
        return
    ctx.user_data["flow"] = flow
    await update.message.reply_text(
        f"1. Open this link and sign in:\n{url}\n\n"
        "2. The last page will not load. That is normal.\n"
        "3. Copy its full address and send:\n/authcode <address>")


async def cmd_authcode(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    flow = ctx.user_data.get("flow")
    if not flow or not ctx.args:
        await update.message.reply_text("Send /auth first, then /authcode <address>")
        return
    text = ctx.args[0]
    code = parse_qs(urlparse(text).query).get("code", [text])[0]
    try:
        await asyncio.get_event_loop().run_in_executor(None, lambda: flow.fetch_token(code=code))
        set_setting("youtube_token", flow.credentials.to_json())
    except Exception as e:
        await update.message.reply_text(f"❌ Login failed. Send /auth and try again.\n{e}")
        return
    ctx.user_data.pop("flow", None)
    await update.message.reply_text("✅ YouTube connected! Now send /quotenow")


# ── Download from YouTube URL ─────────────────────────────────────────────────

async def download_youtube_video(url: str, output_path: str) -> str:
    """Download a YouTube video using yt-dlp. Returns the actual file path."""
    loop = asyncio.get_event_loop()

    def _download():
        cmd = [
            "yt-dlp",
            "--format", "bestvideo[ext=mp4][height<=1080]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "--merge-output-format", "mp4",
            "--output", output_path,
            "--force-overwrites",
            "--no-playlist",
            url
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            raise RuntimeError(f"yt-dlp failed: {result.stderr}")
        return output_path

    return await loop.run_in_executor(None, _download)


async def get_channel_latest_video(channel_url: str) -> tuple[str, str]:
    """Get the latest video URL and title from a YouTube channel."""
    loop = asyncio.get_event_loop()

    def _fetch():
        cmd = [
            "yt-dlp",
            "--flat-playlist",
            "--playlist-end", "5",
            "--print", "%(id)s\t%(title)s",
            channel_url
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            raise RuntimeError(f"yt-dlp channel fetch failed: {result.stderr}")
        lines = [l.strip() for l in result.stdout.strip().split("\n") if l.strip()]
        if not lines:
            raise RuntimeError("No videos found on channel")
        # Return first (latest) video
        parts = lines[0].split("\t", 1)
        video_id = parts[0]
        title = parts[1] if len(parts) > 1 else "Untitled"
        return f"https://www.youtube.com/watch?v={video_id}", title

    return await loop.run_in_executor(None, _fetch)


# ── Upload to YouTube ─────────────────────────────────────────────────────────

async def upload_to_youtube(video_path: str, title: str, description: str = "") -> str:
    loop = asyncio.get_event_loop()

    def _upload():
        youtube = get_youtube_service()
        body = {
            "snippet": {
                "title": title,
                "description": description + "\n\n#Shorts",
                "tags": ["Shorts"],
                "categoryId": "22",
            },
            "status": {
                "privacyStatus": "public",
                "selfDeclaredMadeForKids": False,
            },
        }
        media = MediaFileUpload(video_path, chunksize=-1, resumable=True)
        request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
        response = None
        while response is None:
            _, response = request.next_chunk()
        return response["id"]

    video_id = await loop.run_in_executor(None, _upload)
    return video_id


# ── Scheduler loop ────────────────────────────────────────────────────────────

async def scheduler_loop(bot):
    """Check every minute for videos due to be posted."""
    while True:
        try:
            with get_conn() as conn:
                rows = conn.execute("""
                    SELECT id, file_id, source_url, title, description
                    FROM scheduled_videos
                    WHERE posted = FALSE AND scheduled_at <= NOW()
                    ORDER BY scheduled_at ASC
                """).fetchall()

            for row_id, file_id, source_url, title, description in rows:
                logger.info(f"[scheduler] Processing video id={row_id} title={title}")
                tmp_path = None
                try:
                    tmp_fd, tmp_path = tempfile.mkstemp(suffix=".mp4")
                    os.close(tmp_fd)

                    if source_url:
                        # Download from YouTube URL
                        await download_youtube_video(source_url, tmp_path)
                    elif file_id:
                        # Download from Telegram file
                        file = await bot.get_file(file_id)
                        await file.download_to_drive(tmp_path)
                    else:
                        raise RuntimeError("No file_id or source_url")

                    yt_id = await upload_to_youtube(tmp_path, title, description or "")

                    with get_conn() as conn:
                        conn.execute("""
                            UPDATE scheduled_videos
                            SET posted=TRUE, posted_at=NOW(), youtube_id=%s
                            WHERE id=%s
                        """, (yt_id, row_id))
                        conn.commit()

                    await bot.send_message(
                        ADMIN_ID,
                        f"✅ ቪዲዮ ተለቀቀ!\n\n📹 {title}\n🔗 https://youtube.com/shorts/{yt_id}"
                    )
                    logger.info(f"[scheduler] ✅ Posted: https://youtube.com/shorts/{yt_id}")

                except Exception as e:
                    logger.error(f"[scheduler] ❌ Failed id={row_id}: {e}")
                    with get_conn() as conn:
                        conn.execute(
                            "UPDATE scheduled_videos SET posted=TRUE, youtube_id=%s WHERE id=%s",
                            (f"ERROR: {e}", row_id)
                        )
                        conn.commit()
                    await bot.send_message(ADMIN_ID, f"❌ ቪዲዮ መለቀቅ አልተቻለም:\n{title}\n\nስህተት: {e}")
                finally:
                    if tmp_path and os.path.exists(tmp_path):
                        try:
                            os.unlink(tmp_path)
                        except Exception:
                            pass

        except Exception as e:
            logger.error(f"[scheduler] DB error: {e}")

        await asyncio.sleep(60)


# ── Auto-repost loop ──────────────────────────────────────────────────────────

async def auto_repost_loop(bot):
    """Daily auto-repost rotating through all source channels."""
    while True:
        try:
            enabled     = get_setting("autorepost", "off")
            repost_time = get_setting("repost_time", "20:00")
            channels    = get_source_channels()

            if enabled == "on" and channels:
                now = datetime.now()
                try:
                    hour, minute = map(int, repost_time.split(":"))
                except Exception:
                    hour, minute = 20, 0

                now_hm = (now.hour, now.minute)
                if now_hm == (hour, minute):
                    today_str   = now.strftime("%Y-%m-%d")
                    last_repost = get_setting("last_autorepost_date", "")

                    if last_repost != today_str:
                        logger.info(f"[autorepost] Time to repost! {len(channels)} channels")

                        # Pick next channel by rotating (index stored in settings)
                        last_idx = int(get_setting("last_channel_idx", "-1"))
                        next_idx = (last_idx + 1) % len(channels)
                        source   = channels[next_idx]

                        try:
                            video_url, title = await get_channel_latest_video(source)

                            with get_conn() as conn:
                                existing = conn.execute(
                                    "SELECT id FROM scheduled_videos WHERE source_url=%s",
                                    (video_url,)
                                ).fetchone()

                            if existing:
                                # Try next channel
                                logger.info(f"[autorepost] Already reposted from {source}, trying next")
                                next_idx = (next_idx + 1) % len(channels)
                                source   = channels[next_idx]
                                video_url, title = await get_channel_latest_video(source)

                            with get_conn() as conn:
                                conn.execute(
                                    "INSERT INTO scheduled_videos (source_url, title, scheduled_at) VALUES (%s, %s, NOW())",
                                    (video_url, title)
                                )
                                conn.commit()

                            set_setting("last_autorepost_date", today_str)
                            set_setting("last_channel_idx", str(next_idx))

                            await bot.send_message(
                                ADMIN_ID,
                                f"🔄 Auto-repost ተጀምሯል!\n\n"
                                f"📡 ምንጭ: {source}\n"
                                f"📹 {title}\n\n"
                                f"ቦቱ አሁን ያወርደዋል እና ይለቅቃል..."
                            )
                            logger.info(f"[autorepost] Scheduled from channel {next_idx+1}: {title}")

                        except Exception as e:
                            logger.error(f"[autorepost] Error: {e}")
                            await bot.send_message(ADMIN_ID, f"❌ Auto-repost ስህተት:\n{e}")

        except Exception as e:
            logger.error(f"[autorepost] Loop error: {e}")

        await asyncio.sleep(60)


# ── Telegram handlers ─────────────────────────────────────────────────────────

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("⛔ ይህ ቦት ለግል አጠቃቀም ብቻ ነው።")
        return
    await update.message.reply_text(
        "📹 YouTube Shorts Scheduler Bot\n\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "📤 *ቪዲዮ ለማስቀጠር:*\n"
        "• ቪዲዮ ፋይል ይላኩ\n"
        "• ወይም YouTube URL ይላኩ\n\n"
        "🔄 *Auto-repost:*\n"
        "/setsource <channel URL>\n"
        "/settime <HH:MM> (ለምሳሌ: 20:00)\n"
        "/autorepost on\n\n"
        "💬 *Quote Shorts:*\n"
        "/quotenow\n"
        "/quotetimes 08:00,13:00,20:00\n"
        "/autoquote on\n"
        "/addquote <text>\n\n"
        "📋 *ሌሎች ትዕዛዞች:*\n"
        "/list — ቀጠሮዎችን ይመልከቱ\n"
        "/status — የ auto-repost ሁኔታ\n"
        "/cancel — ይቅር\n"
        "━━━━━━━━━━━━━━━━━━",
        reply_markup=ReplyKeyboardRemove(),
        parse_mode="Markdown"
    )


async def receive_video(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return ConversationHandler.END

    video = update.message.video or update.message.document
    if not video:
        await update.message.reply_text("ቪዲዮ ብቻ ይላኩ።")
        return WAIT_VIDEO

    ctx.user_data["file_id"] = video.file_id
    ctx.user_data["source_url"] = None
    await update.message.reply_text("✅ ቪዲዮ ተቀብሏል!\n\n📝 የቪዲዮውን ርዕስ ያስፍሩ:")
    return WAIT_TITLE


async def receive_url(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle YouTube URL sent as a message."""
    if update.effective_user.id != ADMIN_ID:
        return ConversationHandler.END

    url = update.message.text.strip()
    ctx.user_data["source_url"] = url
    ctx.user_data["file_id"] = None

    await update.message.reply_text(
        f"✅ YouTube URL ተቀብሏል!\n\n"
        f"🔗 {url}\n\n"
        f"📝 የቪዲዮውን ርዕስ ያስፍሩ (ወይም ✅ ለዋናው ርዕስ ይጠቀሙ):"
    )
    return WAIT_TITLE


async def receive_title(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["title"] = update.message.text.strip()

    keyboard = ReplyKeyboardMarkup(
        [["አሁን ይለቀቅ"]],
        resize_keyboard=True, one_time_keyboard=True
    )
    await update.message.reply_text(
        "🕐 መቼ ይለቀቅ?\n\n"
        "• **አሁን ይለቀቅ** ለወዲያውኑ\n"
        "• ወይም ቀን እና ሰዓት ያስፍሩ:\n"
        "  ቅርጸት: `2026-11-15 20:00`",
        reply_markup=keyboard,
        parse_mode="Markdown"
    )
    return WAIT_SCHEDULE


async def receive_schedule(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()

    if text == "አሁን ይለቀቅ":
        scheduled_at = datetime.now()
    else:
        try:
            scheduled_at = datetime.strptime(text, "%Y-%m-%d %H:%M")
        except ValueError:
            await update.message.reply_text(
                "❌ ቅርጸት ትክክል አይደለም። እንደዚህ ያስፍሩ: `2026-11-15 20:00`\nወይም **አሁን ይለቀቅ** ይምረጡ።",
                parse_mode="Markdown"
            )
            return WAIT_SCHEDULE

    file_id    = ctx.user_data.get("file_id")
    source_url = ctx.user_data.get("source_url")
    title      = ctx.user_data["title"]

    with get_conn() as conn:
        conn.execute(
            "INSERT INTO scheduled_videos (file_id, source_url, title, scheduled_at) VALUES (%s, %s, %s, %s)",
            (file_id, source_url, title, scheduled_at)
        )
        conn.commit()

    time_str = "አሁን ወዲያውኑ" if text == "አሁን ይለቀቅ" else scheduled_at.strftime("%Y-%m-%d %H:%M")

    await update.message.reply_text(
        f"✅ ቀጠሮ ተይዟል!\n\n📹 {title}\n🕐 {time_str}\n\n"
        f"ቦቱ በተቀናበረው ሰዓት ወደ YouTube Shorts ይለቅቃል።",
        reply_markup=ReplyKeyboardRemove()
    )
    return ConversationHandler.END


async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("❌ ተሰርዟል።", reply_markup=ReplyKeyboardRemove())
    return ConversationHandler.END


async def list_scheduled(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT title, scheduled_at, posted, youtube_id, source_url
            FROM scheduled_videos
            ORDER BY scheduled_at DESC LIMIT 20
        """).fetchall()
    if not rows:
        await update.message.reply_text("ምንም ቀጠሮ የለም።")
        return
    lines = ["📋 የቀጠሮ ዝርዝር:\n"]
    for title, sched, posted, yt_id, source_url in rows:
        status = "✅" if posted else "⏳"
        time_str = sched.strftime("%Y-%m-%d %H:%M")
        src = " 🔄" if source_url else ""
        link = f"\n   🔗 youtube.com/shorts/{yt_id}" if posted and yt_id and not str(yt_id).startswith("ERROR") else ""
        lines.append(f"{status}{src} {title} — {time_str}{link}")
    await update.message.reply_text("\n".join(lines))


def get_source_channels() -> list:
    raw = get_setting("source_channels", "")
    return [c.strip() for c in raw.split("\n") if c.strip()]


def save_source_channels(channels: list):
    set_setting("source_channels", "\n".join(channels))


async def cmd_set_source(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not ctx.args:
        channels = get_source_channels()
        if channels:
            lines = "\n".join(f"{i+1}. {c}" for i, c in enumerate(channels))
            await update.message.reply_text(
                f"📡 Source channels ({len(channels)}):\n\n{lines}\n\n"
                f"ለመጨመር: `/setsource https://youtube.com/@channel`\n"
                f"ለማስወገድ: `/removesource 1` (ቁጥር)",
                parse_mode="Markdown"
            )
        else:
            await update.message.reply_text(
                "❌ ምንም source channel የለም።\n`/setsource https://youtube.com/@channelname`",
                parse_mode="Markdown"
            )
        return
    url = ctx.args[0].strip()
    channels = get_source_channels()
    if url in channels:
        await update.message.reply_text("⚠️ ይህ channel ቀድሞ ተጨምሯል።")
        return
    channels.append(url)
    save_source_channels(channels)
    await update.message.reply_text(
        f"✅ Source channel ተጨምሯል! ({len(channels)} ጠቅላላ)\n\n🔗 {url}\n\n"
        f"አሁን `/autorepost on` ብለው auto-repost ያብሩ።",
        parse_mode="Markdown"
    )


async def cmd_remove_source(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    channels = get_source_channels()
    if not ctx.args:
        await update.message.reply_text("❌ ቁጥር ያስፍሩ: `/removesource 1`", parse_mode="Markdown")
        return
    try:
        idx = int(ctx.args[0]) - 1
        removed = channels.pop(idx)
        save_source_channels(channels)
        await update.message.reply_text(f"✅ ተወግዷል:\n{removed}")
    except (ValueError, IndexError):
        await update.message.reply_text("❌ ትክክለኛ ቁጥር ያስፍሩ።")


async def cmd_set_time(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not ctx.args:
        await update.message.reply_text(
            "❌ ሰዓት ያስፍሩ:\n`/settime 20:00`",
            parse_mode="Markdown"
        )
        return
    t = ctx.args[0].strip()
    try:
        hour, minute = map(int, t.split(":"))
        assert 0 <= hour <= 23 and 0 <= minute <= 59
    except Exception:
        await update.message.reply_text("❌ ቅርጸት ትክክል አይደለም። ለምሳሌ: `/settime 20:00`", parse_mode="Markdown")
        return
    set_setting("repost_time", t)
    await update.message.reply_text(f"✅ የቀጠሮ ሰዓት ተቀናብሯል: {t} ቦ.ሠ. ዕለት ዕለት")


async def cmd_autorepost(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not ctx.args or ctx.args[0].lower() not in ("on", "off"):
        await update.message.reply_text("❌ `/autorepost on` ወይም `/autorepost off`", parse_mode="Markdown")
        return
    state = ctx.args[0].lower()
    set_setting("autorepost", state)

    if state == "on":
        channels    = get_source_channels()
        repost_time = get_setting("repost_time", "20:00")
        if not channels:
            await update.message.reply_text(
                "⚠️ ምንም source channel አልተጨመረም!\n`/setsource <URL>` ያስፍሩ።",
                parse_mode="Markdown"
            )
            return
        ch_lines = "\n".join(f"  {i+1}. {c}" for i, c in enumerate(channels))
        await update.message.reply_text(
            f"✅ Auto-repost ተበርቷል!\n\n"
            f"📡 Channels ({len(channels)}):\n{ch_lines}\n\n"
            f"🕐 ሰዓት: {repost_time} ዕለት ዕለት\n\n"
            f"ቦቱ ዕለት ዕለት channels ሲቀያይር ቪዲዮ ይለቅቃል።"
        )
    else:
        await update.message.reply_text("✅ Auto-repost ተዘግቷል።")


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    enabled     = get_setting("autorepost", "off")
    repost_time = get_setting("repost_time", "20:00")
    last        = get_setting("last_autorepost_date", "ገና አልተለቀቀም")
    channels    = get_source_channels()

    status_icon = "🟢" if enabled == "on" else "🔴"
    ch_lines = "\n".join(f"  {i+1}. {c}" for i, c in enumerate(channels)) if channels else "  ምንም የለም"
    await update.message.reply_text(
        f"📊 Bot Status\n\n"
        f"{status_icon} Auto-repost: {enabled.upper()}\n"
        f"🕐 ሰዓት: {repost_time} ዕለት ዕለት\n"
        f"📅 ላለፈው repost: {last}\n\n"
        f"📡 Source channels ({len(channels)}):\n{ch_lines}"
    )


# ── Web server ────────────────────────────────────────────────────────────────

async def health(request):
    return web.Response(text="OK - YouTube Shorts Scheduler Bot")


async def start_web_server():
    port = int(os.environ.get("PORT", 10000))
    web_app = web.Application()
    web_app.router.add_get("/", health)
    web_app.router.add_get("/ping", health)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"[web] Listening on port {port}")


async def self_ping_loop():
    port = int(os.environ.get("PORT", 10000))
    # Render sets RENDER_EXTERNAL_URL; a public ping is what counts as traffic
    base = os.environ.get("RENDER_EXTERNAL_URL", f"http://0.0.0.0:{port}")
    await asyncio.sleep(30)
    while True:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"{base}/ping") as resp:
                    logger.info(f"[self-ping] {resp.status}")
        except Exception as e:
            logger.warning(f"[self-ping] failed: {e}")
        await asyncio.sleep(240)


# ── Main ──────────────────────────────────────────────────────────────────────

async def run():
    init_db()
    await start_web_server()

    tg_app = Application.builder().token(BOT_TOKEN).build()

    deps = dict(
        ADMIN_ID=ADMIN_ID,
        get_setting=get_setting,
        set_setting=set_setting,
        get_conn=get_conn,
        upload_to_youtube=upload_to_youtube,
    )

    # URL pattern for YouTube links
    yt_url_filter = filters.Regex(r'https?://(www\.)?(youtube\.com|youtu\.be)/\S+') & ~filters.COMMAND

    conv = ConversationHandler(
        entry_points=[
            MessageHandler(filters.VIDEO | filters.Document.VIDEO, receive_video),
            MessageHandler(yt_url_filter, receive_url),
        ],
        states={
            WAIT_VIDEO:    [MessageHandler(filters.VIDEO | filters.Document.VIDEO, receive_video)],
            WAIT_TITLE:    [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_title)],
            WAIT_SCHEDULE: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_schedule)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    tg_app.add_handler(CommandHandler("start", start))
    tg_app.add_handler(CommandHandler("list", list_scheduled))
    tg_app.add_handler(CommandHandler("status", cmd_status))
    tg_app.add_handler(CommandHandler("setsource", cmd_set_source))
    tg_app.add_handler(CommandHandler("removesource", cmd_remove_source))
    tg_app.add_handler(CommandHandler("settime", cmd_set_time))
    tg_app.add_handler(CommandHandler("autorepost", cmd_autorepost))
    tg_app.add_handler(CommandHandler("auth", cmd_auth))
    tg_app.add_handler(CommandHandler("authcode", cmd_authcode))
    tg_app.add_handler(conv)
    quote_feature.register(tg_app, deps)
    book_feature.register(tg_app, deps)

    async with tg_app:
        await tg_app.start()
        await tg_app.updater.start_polling(allowed_updates=["message"])
        tasks = [
            asyncio.create_task(scheduler_loop(tg_app.bot)),
            asyncio.create_task(auto_repost_loop(tg_app.bot)),
            asyncio.create_task(quote_feature.quote_loop(tg_app.bot, deps)),
            asyncio.create_task(book_feature.book_loop(tg_app.bot, deps)),
            asyncio.create_task(self_ping_loop()),
        ]
        await asyncio.Event().wait()
        await tg_app.updater.stop()
        await tg_app.stop()


if __name__ == "__main__":
    asyncio.run(run())
