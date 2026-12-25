"""
Book narration Shorts. Uses helpers, font and backgrounds from quote_feature.

  send a .txt file (UTF-8)   add its text to the book
  /addpage <text>            add text typed or pasted in chat
  /booktitle <name>
  /booksize 450              characters per video (150-1200)
  /booknow                   post the next part now
  /booktimes 09:00,18:00     Ethiopia time
  /autobook on|off
  /bookstatus
  /bookrestart               start again from part 1
  /bookclear                 delete the stored text
"""
import asyncio
import logging
import os
import re
import tempfile
import textwrap

from telegram import Update
from telegram.ext import CommandHandler, ContextTypes, MessageHandler, filters

import quote_feature as q

logger = logging.getLogger(__name__)
_lock = asyncio.Lock()


def _take(text: str, pos: int, size: int):
    """Next piece from pos, ending at a sentence if possible. Returns (piece, new_pos)."""
    chunk = text[pos:pos + size]
    if pos + size < len(text):
        cut = max(chunk.rfind(c) for c in "።!?፧.\n")
        if cut < size // 3:
            cut = max(chunk.rfind(" "), chunk.rfind("፡"))
        if cut > 0:
            chunk = chunk[:cut + 1]
    return " ".join(chunk.split()), pos + len(chunk)


def _render(voice: str, text: str, header: str, out: str, workdir: str):
    dur = q._audio_seconds(voice) + 1.0
    screens = textwrap.wrap(text, width=90)
    total = sum(len(s) for s in screens)
    font = q.QUOTE_FONT.replace("\\", "/").replace(":", "\\:")

    def draw(name, content, size, y, enable=""):
        path = os.path.join(workdir, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        p = path.replace("\\", "/").replace(":", "\\:")
        return (f"drawtext=fontfile='{font}':textfile='{p}':expansion=none:fontcolor=white:"
                f"fontsize={size}:line_spacing=16:borderw=3:bordercolor=black@0.6:"
                f"x=(w-text_w)/2:y={y}{enable}")

    parts = ["scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280",
             "drawbox=x=0:y=0:w=iw:h=ih:color=black@0.45:t=fill",
             draw("head.txt", header, 34, "120")]
    start = 0.0
    for i, s in enumerate(screens):
        end = start + (dur - 1.0) * len(s) / total
        if i == len(screens) - 1:
            end = dur
        parts.append(draw(f"s{i}.txt", "\n".join(textwrap.wrap(s, width=20)), 46,
                          "(h-text_h)/2", f":enable='gte(t,{start:.2f})*lt(t,{end:.2f})'"))
        start = end

    q._run([q._ffmpeg_exe(), "-y", "-stream_loop", "-1", "-i", q._pick_background(), "-i", voice,
            "-vf", ",".join(parts), "-t", f"{dur:.2f}", "-map", "0:v", "-map", "1:a",
            "-af", "apad", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", out], timeout=900)


async def post_next(bot, deps) -> None:
    get, put = deps["get_setting"], deps["set_setting"]
    async with _lock:
        text = get("book_text", "")
        pos = int(get("book_pos", "0"))
        if not text[pos:].strip():
            raise RuntimeError("No text left. Send a .txt file or use /addpage")
        piece, new_pos = _take(text, pos, int(get("book_size", "450")))
        number = int(get("book_part", "0")) + 1
        name = get("book_title", "መጽሐፍ")
        title = f"{name[:80]} | ክፍል {number}"
        with tempfile.TemporaryDirectory() as tmp:
            voice, out = os.path.join(tmp, "v.mp3"), os.path.join(tmp, "o.mp4")
            await q._make_voice(piece, voice)
            await asyncio.get_event_loop().run_in_executor(
                None, _render, voice, piece, f"ክፍል {number}", out, tmp)
            yt_id = await deps["upload_to_youtube"](out, title, name)
        put("book_pos", str(new_pos))
        put("book_part", str(number))
        await bot.send_message(deps["ADMIN_ID"], f"✅ {title}\n🔗 https://youtube.com/shorts/{yt_id}")


async def book_loop(bot, deps):
    get, put = deps["get_setting"], deps["set_setting"]
    while True:
        try:
            if get("autobook", "off") == "on":
                now = q._now_local()
                slot = now.strftime("%Y-%m-%d %H:%M")
                if slot[-5:] in get("book_times", "18:00").split(",") and get("last_book_slot") != slot:
                    put("last_book_slot", slot)
                    try:
                        await post_next(bot, deps)
                    except Exception as e:
                        await bot.send_message(deps["ADMIN_ID"], f"❌ Book: {e}")
        except Exception as e:
            logger.error(f"[book] {e}")
        await asyncio.sleep(30)


def register(tg_app, deps):
    get, put = deps["get_setting"], deps["set_setting"]

    def admin(fn):
        async def wrapped(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
            if update.effective_user.id == deps["ADMIN_ID"]:
                await fn(update, ctx)
        return wrapped

    async def add(update, new):
        text = (get("book_text", "") + "\n" + new.strip()).lstrip()
        put("book_text", text)
        await update.message.reply_text(f"✅ Added. Total: {len(text)} characters")

    async def txt_file(update, ctx):
        f = await update.message.document.get_file()
        data = await f.download_as_bytearray()
        try:
            await add(update, data.decode("utf-8-sig"))
        except UnicodeDecodeError:
            await update.message.reply_text("❌ Save the file as UTF-8 text")

    async def addpage(update, ctx):
        words = update.message.text.split(maxsplit=1)
        if len(words) < 2:
            await update.message.reply_text("/addpage <text>")
            return
        await add(update, words[1])

    async def booktitle(update, ctx):
        if ctx.args:
            put("book_title", " ".join(ctx.args))
        await update.message.reply_text(f"📖 {get('book_title', 'መጽሐፍ')}")

    async def booksize(update, ctx):
        if ctx.args and ctx.args[0].isdigit() and 150 <= int(ctx.args[0]) <= 1200:
            put("book_size", ctx.args[0])
        await update.message.reply_text(f"Characters per video: {get('book_size', '450')}")

    async def booktimes(update, ctx):
        value = "".join(ctx.args)
        if value:
            times = value.split(",")
            if len(times) > 3 or not all(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t) for t in times):
                await update.message.reply_text("Up to 3 times, like /booktimes 09:00,18:00")
                return
            put("book_times", value)
        await update.message.reply_text(f"🕐 {get('book_times', '18:00')}")

    async def autobook(update, ctx):
        if ctx.args and ctx.args[0].lower() in ("on", "off"):
            put("autobook", ctx.args[0].lower())
        await update.message.reply_text(f"Auto-book: {get('autobook', 'off')}")

    async def status(update, ctx):
        text, pos = get("book_text", ""), int(get("book_pos", "0"))
        left = max(len(text) - pos, 0)
        size = int(get("book_size", "450"))
        await update.message.reply_text(
            f"📖 {get('book_title', 'መጽሐፍ')}\nPosted parts: {get('book_part', '0')}\n"
            f"About {-(-left // size)} parts left")

    async def booknow(update, ctx):
        await update.message.reply_text("⏳ Making the next part...")
        try:
            await post_next(ctx.bot, deps)
        except Exception as e:
            await update.message.reply_text(f"❌ {e}")

    async def restart(update, ctx):
        put("book_pos", "0")
        put("book_part", "0")
        await update.message.reply_text("✅ Back to part 1")

    async def clear(update, ctx):
        put("book_text", "")
        await restart(update, ctx)

    tg_app.add_handler(MessageHandler(filters.Document.FileExtension("txt"), admin(txt_file)))
    for name, fn in [("addpage", addpage), ("booktitle", booktitle), ("booksize", booksize),
                     ("booktimes", booktimes), ("autobook", autobook), ("bookstatus", status),
                     ("booknow", booknow), ("bookrestart", restart), ("bookclear", clear)]:
        tg_app.add_handler(CommandHandler(name, admin(fn)))
