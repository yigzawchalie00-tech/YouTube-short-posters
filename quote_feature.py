"""
Quote Shorts add-on for the YouTube Shorts Scheduler Bot.
Background clips from ./backgrounds + Amharic text + Amharic voice. No API key needed.

Commands (admin only):
  /autoquote on|off
  /quotetimes 08:00,13:00,20:00   (Ethiopia time, max 5 per day)
  /addquote <text>
  /quotenow

NEEDS: pip install edge-tts imageio-ffmpeg, and font.ttf next to this file.
"""

import asyncio
import glob
import logging
import os
import random
import shutil
import subprocess
import tempfile
import textwrap
from datetime import datetime, timedelta

from telegram import Update
from telegram.ext import CommandHandler, ContextTypes

logger = logging.getLogger(__name__)

HERE = os.path.dirname(os.path.abspath(__file__))
QUOTE_FONT = os.environ.get("QUOTE_FONT", os.path.join(HERE, "font.ttf"))
QUOTE_VOICE = os.environ.get("QUOTE_VOICE", "am-ET-MekdesNeural")
QUOTE_TZ_OFFSET = float(os.environ.get("QUOTE_TZ_OFFSET", "3"))
MAX_PER_DAY = 5

BUILTIN_QUOTES = [
    "ትልቅ ህልም በትንሽ ጅምር ይጀምራል።",
    "ዛሬ የምትዘራውን ነገ ታጭዳለህ።",
    "ትዕግስት መራራ ናት፣ ፍሬዋ ግን ጣፋጭ ነው።",
    "ውድቀት መጨረሻ አይደለም፤ የመማር ጅምር ነው።",
    "ጊዜህን በጥበብ ተጠቀም፤ አይመለስምና።",
    "በራስህ እመን፤ ሌሎችም ያምኑሃል።",
    "ትናንት አልፏል፣ ዛሬ ስጦታ ነው፣ ነገ ተስፋ ነው።",
    "ጠንክሮ መሥራት ከዕድል ይበልጣል።",
    "ሰላም ከሀብት ይበልጣል።",
    "ትንሽ ትንሽ እየተራመድክ ትልቅ ርቀት ትደርሳለህ።",
    "እግዚአብሔርን አስቀድም፤ ሁሉም ይከተላል።",
    "እውቀት ያለው ሰው ብርሃን ያለው ሰው ነው።",
    "ዛሬ ጀምር፤ ነገ ብዙ ይረፍዳል።",
    "አትቸኩል፤ ግን አታቁም።",
]


def _now_local() -> datetime:
    return datetime.utcnow() + timedelta(hours=QUOTE_TZ_OFFSET)


def _ffmpeg_exe() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _run(cmd: list, timeout: int = 300) -> None:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {r.stderr[-400:]}")


def _audio_seconds(path: str) -> float:
    import re
    r = subprocess.run([_ffmpeg_exe(), "-i", path], capture_output=True, text=True, timeout=60)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.?\d*)", r.stderr)
    if not m:
        raise RuntimeError("could not read voice length")
    h, mi, se = m.groups()
    return int(h) * 3600 + int(mi) * 60 + float(se)


def _pick_background() -> str:
    clips = glob.glob(os.path.join(HERE, "backgrounds", "*.mp4"))
    if not clips:
        raise RuntimeError("no .mp4 files in the backgrounds folder")
    return random.choice(clips)


async def _make_voice(text: str, dest: str) -> None:
    import edge_tts
    await edge_tts.Communicate(text, QUOTE_VOICE).save(dest)


def _render(bg: str, voice, quote: str, out: str, workdir: str) -> None:
    txt = os.path.join(workdir, "quote.txt")
    with open(txt, "w", encoding="utf-8") as f:
        f.write("\n".join(textwrap.wrap(quote, width=18)))

    dur = _audio_seconds(voice) + 1.5 if voice else 12.0
    dur = max(8.0, min(dur, 40.0))

    font = QUOTE_FONT.replace("\\", "/").replace(":", "\\:")
    txtp = txt.replace("\\", "/").replace(":", "\\:")
    vf = (
        "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,"
        "drawbox=x=0:y=0:w=iw:h=ih:color=black@0.35:t=fill,"
        f"drawtext=fontfile='{font}':textfile='{txtp}':fontcolor=white:fontsize=52:"
        "line_spacing=16:borderw=3:bordercolor=black@0.6:"
        "x=(w-text_w)/2:y=(h-text_h)/2"
    )
    cmd = [_ffmpeg_exe(), "-y", "-stream_loop", "-1", "-i", bg]
    if voice:
        cmd += ["-i", voice]
    cmd += ["-vf", vf, "-t", f"{dur:.2f}", "-map", "0:v"]
    if voice:
        cmd += ["-map", "1:a", "-af", "apad", "-c:a", "aac"]
    else:
        cmd += ["-an"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", out]
    _run(cmd)


def _all_quotes(get_setting) -> list:
    extra = [q.strip() for q in get_setting("extra_quotes", "").split("\n") if q.strip()]
    return BUILTIN_QUOTES + extra


async def make_and_post(bot, deps) -> str:
    get_setting, set_setting = deps["get_setting"], deps["set_setting"]
    quotes = _all_quotes(get_setting)
    idx = int(get_setting("quote_idx", "0")) % len(quotes)
    quote = quotes[idx]
    set_setting("quote_idx", str((idx + 1) % len(quotes)))

    loop = asyncio.get_event_loop()
    with tempfile.TemporaryDirectory() as tmp:
        voice = os.path.join(tmp, "voice.mp3")
        out = os.path.join(tmp, "out.mp4")
        try:
            await _make_voice(quote, voice)
        except Exception as e:
            logger.warning(f"[quote] voice failed, posting without voice: {e}")
            voice = None

        await loop.run_in_executor(None, _render, _pick_background(), voice, quote, out, tmp)
        yt_id = await deps["upload_to_youtube"](out, quote[:90], "")

    with deps["get_conn"]() as conn:
        conn.execute(
            "INSERT INTO scheduled_videos (title, scheduled_at, posted, posted_at, youtube_id) "
            "VALUES (%s, NOW(), TRUE, NOW(), %s)", (quote[:200], yt_id))
        conn.commit()
    await bot.send_message(
        deps["ADMIN_ID"], f"✅ Quote Short ተለቀቀ!\n\n📝 {quote}\n🔗 https://youtube.com/shorts/{yt_id}")
    return yt_id


async def quote_loop(bot, deps):
    get_setting, set_setting = deps["get_setting"], deps["set_setting"]
    while True:
        try:
            if get_setting("autoquote", "off") == "on":
                now = _now_local()
                hm = now.strftime("%H:%M")
                times = [t.strip() for t in get_setting("quote_times", "08:00,13:00,20:00").split(",")][:MAX_PER_DAY]
                slot = now.strftime("%Y-%m-%d ") + hm
                if hm in times and get_setting("last_quote_slot", "") != slot:
                    set_setting("last_quote_slot", slot)
                    try:
                        await make_and_post(bot, deps)
                    except Exception as e:
                        logger.error(f"[quote] failed: {e}")
                        await bot.send_message(deps["ADMIN_ID"], f"❌ Quote Short አልተሳካም:\n{e}")
        except Exception as e:
            logger.error(f"[quote] loop error: {e}")
        await asyncio.sleep(30)


def register(tg_app, deps):
    ADMIN_ID = deps["ADMIN_ID"]
    get_setting, set_setting = deps["get_setting"], deps["set_setting"]

    async def cmd_autoquote(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != ADMIN_ID:
            return
        if not ctx.args or ctx.args[0].lower() not in ("on", "off"):
            await update.message.reply_text("`/autoquote on` ወይም `/autoquote off`", parse_mode="Markdown")
            return
        state = ctx.args[0].lower()
        set_setting("autoquote", state)
        msg = f"✅ Auto-quote {state.upper()}"
        if state == "on":
            msg += f"\n🕐 {get_setting('quote_times', '08:00,13:00,20:00')} (Ethiopia time)"
        await update.message.reply_text(msg)

    async def cmd_quotetimes(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != ADMIN_ID:
            return
        if not ctx.args:
            await update.message.reply_text("ምሳሌ: `/quotetimes 08:00,13:00,20:00`", parse_mode="Markdown")
            return
        try:
            times = []
            for t in "".join(ctx.args).split(","):
                h, m = map(int, t.split(":"))
                assert 0 <= h <= 23 and 0 <= m <= 59
                times.append(f"{h:02d}:{m:02d}")
            assert 1 <= len(times) <= MAX_PER_DAY
        except Exception:
            await update.message.reply_text(f"❌ ቅርጸት ትክክል አይደለም። ከ1 እስከ {MAX_PER_DAY} ሰዓቶች: `08:00,13:00`", parse_mode="Markdown")
            return
        set_setting("quote_times", ",".join(times))
        await update.message.reply_text(f"✅ ሰዓቶች: {', '.join(times)}")

    async def cmd_addquote(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != ADMIN_ID:
            return
        text = " ".join(ctx.args).strip()
        if not text:
            await update.message.reply_text("ምሳሌ: `/addquote ትዕግስት ድል ያመጣል።`", parse_mode="Markdown")
            return
        extra = get_setting("extra_quotes", "")
        set_setting("extra_quotes", (extra + "\n" + text).strip())
        await update.message.reply_text(f"✅ ተጨምሯል። ጠቅላላ: {len(_all_quotes(get_setting))}")

    async def cmd_quotenow(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != ADMIN_ID:
            return
        await update.message.reply_text("⏳ ቪዲዮ እየተሰራ ነው (1-3 ደቂቃ)...")
        try:
            await make_and_post(ctx.bot, deps)
        except Exception as e:
            await update.message.reply_text(f"❌ ስህተት:\n{e}")

    tg_app.add_handler(CommandHandler("autoquote", cmd_autoquote))
    tg_app.add_handler(CommandHandler("quotetimes", cmd_quotetimes))
    tg_app.add_handler(CommandHandler("addquote", cmd_addquote))
    tg_app.add_handler(CommandHandler("quotenow", cmd_quotenow))
