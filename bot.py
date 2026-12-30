"""Private Telegram bot: answers ONLY from your library, with exact citations.

Reza's setup (private mode, the default):
  - Only the owner (ADMIN_IDS / ALLOWED_IDS) may ask questions or see sources.
  - The bot answers only in a private chat with the owner; in groups it is silent.
  - Unknown users can only use /whoami, which shows them their own numeric id.
  - The owner adds sources by sending PDF/DOCX/TXT/MD files here, or /addurl.

Setup:
  1) @BotFather -> /newbot -> copy the token (never send it in chat).
  2) Set TELEGRAM_BOT_TOKEN, ADMIN_IDS and ALLOWED_IDS in the host's variables
     (or .env). Get your numeric id from @userinfobot or this bot's /whoami.
  3) pip install -r requirements.txt && python bot.py
"""
import asyncio
import os
import tempfile

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

from app import access
from app.answer import (_cite_label, _evidence_quote, _wrap_mark,
                        answer_question, compose_answer_text, merged_passage)
from app.ingest import ingest_file, ingest_url
from app.store import get_chunk, get_mode, list_sources, log_qa, recent_qa, set_mode

load_dotenv()
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")

# Library asset release shipped with this code (v110: +«لمن الملك اليوم»,
# 8,061 sources / 456,952 chunks). Railway dashboard variables still
# point at the v3 assets and cannot be edited from here, so a stale
# (older-release) LIBRARY_DB_URL / EMBEDDINGS_URL / FTS_URL is ignored
# in favour of the matching asset below; a same-or-newer dashboard
# variable still wins. Bump _ASSET_RELEASE with every library change
# so code, library, embeddings and FTS always swap together.
_ASSET_RELEASE = 5
_ASSET_BASE = ("https://github.com/omursot/telegram-library-bot"
               f"/releases/download/v{_ASSET_RELEASE}")

def _asset_url(env_name: str, filename: str) -> str:
    import re
    env = os.getenv(env_name, "")
    m = re.search(r"/releases/download/v(\d+)/", env)
    if env and (m is None or int(m.group(1)) >= _ASSET_RELEASE):
        return env
    return f"{_ASSET_BASE}/{filename}"

def ensure_library_db():
    """On hosts with an empty volume (Railway first deploy), download the
    prebuilt library.db from LIBRARY_DB_URL (e.g. a GitHub release asset)."""
    from app.store import db_path
    path = db_path()
    url = _asset_url("LIBRARY_DB_URL", "library.db")
    marker = path + ".url"
    if os.path.exists(path) and os.path.getsize(path) > 0:
        # Re-download when the configured library URL changes (repaired
        # library releases), not only on first deploy.
        try:
            if not url or open(marker).read().strip() == url:
                return
        except Exception:
            if not url:
                return
    if not url:
        return
    import urllib.request
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".download"
    # The volume (500MB on Railway) cannot hold the old library AND the
    # new download side by side. Preserve the small runtime tables in
    # memory, delete the old library (and any partial download left by a
    # crashed boot) to free space, then download.
    saved = {}
    if os.path.exists(path) and os.path.getsize(path) > 0:
        try:
            import sqlite3
            old = sqlite3.connect(path)
            for table in ("user_modes", "qa_log", "translations"):
                try:
                    cols = [r[1] for r in old.execute(f"PRAGMA table_info({table})")]
                    if cols:
                        saved[table] = (cols, old.execute(f"SELECT * FROM {table}").fetchall())
                except Exception:
                    pass
            old.close()
        except Exception:
            pass
    for stale in (tmp, path, path + "-wal", path + "-shm", path + "-journal"):
        try:
            os.remove(stale)
        except Exception:
            pass
    with urllib.request.urlopen(url) as resp, open(tmp, "wb") as fh:
        import shutil
        shutil.copyfileobj(resp, fh, length=1024 * 1024)
    if saved:
        try:
            import sqlite3
            new = sqlite3.connect(tmp)
            for table, (cols, rows) in saved.items():
                try:
                    new.execute(f"CREATE TABLE IF NOT EXISTS {table} ({','.join(cols)})")
                    if rows:
                        ph = ",".join("?" * len(cols))
                        new.executemany(f"INSERT OR IGNORE INTO {table} VALUES ({ph})", rows)
                except Exception:
                    pass
            new.commit()
            new.close()
        except Exception:
            pass
    os.replace(tmp, path)
    try:
        open(marker, "w").write(url)
    except Exception:
        pass

def ensure_semantic_assets():
    """Download the precomputed embeddings + ONNX model on first run when
    EMBEDDINGS_URL / EMBED_MODEL_BASE_URL point at hosted copies (e.g. GitHub
    release assets). Without them the bot still answers with keyword search."""
    from app.store import db_path
    base_dir = os.path.dirname(os.path.abspath(db_path()))
    jobs = []
    emb_url = _asset_url("EMBEDDINGS_URL", "embeddings.npz")
    if emb_url:
        # EMBEDDINGS_PATH may point at ephemeral storage (Railway: /tmp) so
        # the volume only holds library.db.
        emb_dest = os.getenv("EMBEDDINGS_PATH") or os.path.join(base_dir, "embeddings.npz")
        jobs.append((emb_url, emb_dest))
    model_base = os.getenv("EMBED_MODEL_BASE_URL", "").rstrip("/")
    if model_base:
        model_dir = os.getenv("EMBED_ONNX_DIR") or os.path.join(base_dir, "models", "minilm")
        # Release assets are flat files; save them into the local layout.
        for asset, rel in (("model_quantized.onnx", "onnx/model_quantized.onnx"),
                           ("tokenizer-pruned.json", "tokenizer-pruned.json"),
                           ("tokenizer.json", "tokenizer.json")):
            jobs.append((f"{model_base}/{asset}", os.path.join(model_dir, rel)))
    import urllib.request
    for url, dest in jobs:
        marker = dest + ".url"
        if os.path.exists(dest) and os.path.getsize(dest) > 0:
            try:
                if open(marker).read().strip() == url:
                    continue
            except Exception:
                pass  # no marker (older deploy): re-download once so a
                # changed EMBEDDINGS_URL actually replaces the old index
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            tmp = dest + ".download"
            # Free space first: a stale partial download or the previous
            # index must not sit beside the new one on a small disk.
            for stale in (tmp, dest):
                try:
                    os.remove(stale)
                except Exception:
                    pass
            if dest.endswith(".npz"):
                base = dest[:-4]
                for stale in (base + ".q.npy", base + ".scales.npy",
                              base + ".ids.json"):
                    try:
                        os.remove(stale)
                    except Exception:
                        pass
            with urllib.request.urlopen(url) as resp, open(tmp, "wb") as fh:
                import shutil
                shutil.copyfileobj(resp, fh, length=1024 * 1024)
            os.replace(tmp, dest)
            try:
                open(marker, "w").write(url)
            except Exception:
                pass
            if dest.endswith(".npz"):
                # The loader prefers the memmap trio over the npz; drop a
                # stale trio so the freshly downloaded index is the one
                # that loads.
                base = dest[:-4]
                for stale in (base + ".q.npy", base + ".scales.npy",
                              base + ".ids.json"):
                    try:
                        os.remove(stale)
                    except Exception:
                        pass
        except Exception:
            pass  # semantic search stays off; keyword search still answers

def ensure_fts_db():
    """Download the prebuilt FTS index (+ phrase table) from FTS_URL
    when configured, so boot warm-up never rebuilds the index for
    456,910 chunks from scratch (135.8s locally; ~17 min and a
    restart loop on Railway's 512MB, 2026-12-19). The asset carries
    its library version in fts_meta; _fts_ensure validates it and
    falls back to a rebuild on mismatch, so a stale or corrupt
    download degrades to the old behaviour instead of breaking
    search. Built by app/ftsbuild.py."""
    url = _asset_url("FTS_URL", "fts_asset.db")
    if not url:
        return
    from app.retrieval import _fts_path
    dest = _fts_path()
    marker = dest + ".url"
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        try:
            if open(marker).read().strip() == url:
                return
        except Exception:
            pass
    import urllib.request
    try:
        os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
        tmp = dest + ".download"
        for stale in (tmp,):
            try:
                os.remove(stale)
            except Exception:
                pass
        with urllib.request.urlopen(url) as resp, open(tmp, "wb") as fh:
            import shutil
            shutil.copyfileobj(resp, fh, length=1024 * 1024)
        # validate before replacing: a truncated download must not
        # destroy a working index
        import sqlite3
        probe = sqlite3.connect(tmp)
        try:
            row = probe.execute(
                "SELECT value FROM fts_meta WHERE key='chunk_count'"
            ).fetchone()
            ok = bool(row and int(row[0]) > 0)
        except Exception:
            ok = False
        probe.close()
        if not ok:
            os.remove(tmp)
            print("FTS asset download invalid; keeping local index",
                  flush=True)
            return
        os.replace(tmp, dest)
        try:
            open(marker, "w").write(url)
        except Exception:
            pass
        print("FTS asset downloaded", flush=True)
    except Exception as e:
        print(f"FTS asset download failed: {e}", flush=True)

def ensure_phrase_asset():
    """Download the compact phrase-DF asset (phrase_hash.bin, v113
    speed) beside the FTS index. It replaces per-phrase SQLite
    seeks / FTS count scans in display cleaning with mmap binary
    searches and definitive misses. Failure is non-fatal: the
    phrase_df table inside the FTS asset remains as fallback."""
    url = os.getenv("PHRASE_HASH_URL") or (
        "https://github.com/omursot/telegram-library-bot"
        "/releases/download/v6/phrase_hash.bin.gz")
    from app.retrieval import _phrase_asset_path
    dest = _phrase_asset_path()
    marker = dest + ".url"
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        try:
            if open(marker).read().strip() == url:
                return
        except Exception:
            pass
    import urllib.request
    try:
        os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
        tmp = dest + ".download"
        try:
            os.remove(tmp)
        except Exception:
            pass
        gz_tmp = tmp + ".gz"
        with urllib.request.urlopen(url) as resp, open(gz_tmp, "wb") as fh:
            import shutil
            shutil.copyfileobj(resp, fh, length=1024 * 1024)
        if url.endswith(".gz"):
            import gzip
            import shutil
            with gzip.open(gz_tmp, "rb") as src, open(tmp, "wb") as fh:
                shutil.copyfileobj(src, fh, length=1024 * 1024)
            os.remove(gz_tmp)
        else:
            os.replace(gz_tmp, tmp)
        with open(tmp, "rb") as fh:
            magic = fh.read(4)
        if magic != b"YPH1" or os.path.getsize(tmp) < 1_000_000:
            os.remove(tmp)
            print("phrase asset download invalid; keeping fallback",
                  flush=True)
            return
        os.replace(tmp, dest)
        try:
            open(marker, "w").write(url)
        except Exception:
            pass
        print("phrase asset downloaded", flush=True)
    except Exception as e:
        print(f"phrase asset download failed: {e}", flush=True)

ensure_library_db()
ensure_semantic_assets()
ensure_fts_db()
ensure_phrase_asset()
LAST_HITS: dict[int, list[str]] = {}
LAST_Q: dict[int, str] = {}
MODE_LABEL = {"fast": "⚡ حالت سریع", "deep": "🔍 حالت عمیق"}

def _mode_keyboard(current: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(("✅ " if current == "fast" else "") + "⚡ سریع", callback_data="mode:fast"),
        InlineKeyboardButton(("✅ " if current == "deep" else "") + "🔍 عمیق", callback_data="mode:deep"),
    ]])

def _chat_type(update: Update) -> str:
    return update.effective_chat.type if update.effective_chat else "private"

async def _deny(update: Update):
    uid = update.effective_user.id
    await update.message.reply_text(
        "این ربات خصوصی است.\n"
        f"آیدی عددی تلگرام شما: {uid}\n"
        "اگر مالک ربات هستید، این عدد را در تنظیمات سرور (ADMIN_IDS و ALLOWED_IDS) وارد کنید.")

async def whoami(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"آیدی عددی تلگرام شما: {update.effective_user.id}")

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not access.can_ask(update.effective_user.id, _chat_type(update)):
        await _deny(update); return
    mode = get_mode(update.effective_user.id)
    await update.message.reply_text(
        "سلام رضا جان! سؤالت را بپرس؛ فقط از روی کتاب‌ها و مقاله‌های کتابخانه‌ات جواب می‌دهم و منبع دقیقش را می‌آورم.\n"
        f"حالت پاسخ فعلی: {MODE_LABEL[mode]}\n"
        "⚡ سریع: پاسخ کوتاه و مستقیم از بهترین منابع.\n"
        "🔍 عمیق: جست‌وجوی گسترده‌تر در منابع بیشتر و پاسخ کامل و ساخت‌یافته؛ کمی دیرتر آماده می‌شود.\n"
        "دستورها: /fast حالت سریع، /deep حالت عمیق، /sources فهرست منابع، /history سؤال‌های اخیر\n"
        "برای افزودن منبع، فایل PDF/DOCX/TXT/MD بفرست یا از /addurl استفاده کن.",
        reply_markup=_mode_keyboard(mode))

async def mode_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not access.can_ask(update.effective_user.id, _chat_type(update)):
        await _deny(update); return
    mode = get_mode(update.effective_user.id)
    await update.message.reply_text(
        f"حالت پاسخ فعلی: {MODE_LABEL[mode]}\nحالت را انتخاب کن:",
        reply_markup=_mode_keyboard(mode))

async def fast_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not access.can_ask(update.effective_user.id, _chat_type(update)):
        await _deny(update); return
    set_mode(update.effective_user.id, "fast")
    await update.message.reply_text("⚡ حالت سریع فعال شد؛ پاسخ‌ها کوتاه و مستقیم می‌آیند.")

async def deep_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not access.can_ask(update.effective_user.id, _chat_type(update)):
        await _deny(update); return
    set_mode(update.effective_user.id, "deep")
    await update.message.reply_text("🔍 حالت عمیق فعال شد؛ منابع بیشتری بررسی می‌شود و پاسخ کامل‌تر می‌آید، کمی دیرتر.")

async def mode_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not access.can_ask(q.from_user.id, "private"):
        await q.message.reply_text("این ربات خصوصی است."); return
    mode = q.data.split(":")[1]
    set_mode(q.from_user.id, mode)
    await q.message.reply_text(f"{MODE_LABEL[mode]} فعال شد.")

async def sources(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not access.can_see_sources(update.effective_user.id, _chat_type(update)):
        await _deny(update); return
    rows = list_sources()
    if not rows:
        await update.message.reply_text("هنوز منبعی اضافه نشده است.")
        return
    text = "\n".join(f"• {r['title']}" + (f" — {r['author']}" if r['author'] else "") + f" ({r['n']} بخش)" for r in rows)
    await update.message.reply_text("منابع کتابخانه:\n" + text)

async def history(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not access.can_ask(update.effective_user.id, _chat_type(update)):
        await _deny(update); return
    rows = recent_qa(update.effective_user.id, limit=5)
    if not rows:
        await update.message.reply_text("هنوز سؤالی ثبت نشده است.")
        return
    text = "\n\n".join(f"❓ {r['question']}\n{r['answer'][:300]}" for r in rows)
    await update.message.reply_text("سؤال‌های اخیر:\n\n" + text[:3800])

async def addurl(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not access.can_add_source(update.effective_user.id, _chat_type(update)):
        await _deny(update); return
    if not ctx.args:
        await update.message.reply_text("مثال: /addurl https://example.com/article"); return
    await update.message.reply_text("در حال افزودن مقاله…")
    try:
        sid, n = ingest_url(ctx.args[0])
        await update.message.reply_text(f"اضافه شد ✅ ({n} بخش)")
    except Exception as e:
        await update.message.reply_text(f"نشد: {e}")

async def handle_file(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not access.can_add_source(update.effective_user.id, _chat_type(update)):
        return  # silent for non-owners and in groups
    doc = update.message.document
    name = doc.file_name or "source"
    if os.path.splitext(name)[1].lower() not in (".pdf", ".docx", ".txt", ".md"):
        await update.message.reply_text("فقط PDF, DOCX, TXT, MD قبول می‌کنم."); return
    await update.message.reply_text("فایل رسید؛ در حال خواندن و نمایه‌سازی…")
    tg_file = await doc.get_file()
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, name)
        await tg_file.download_to_drive(path)
        try:
            sid, n = ingest_file(path)
            await update.message.reply_text(f"«{name}» به کتابخانه اضافه شد ✅ ({n} بخش). حالا از آن سؤال بپرس.")
        except Exception as e:
            await update.message.reply_text(f"نشد: {e}")

async def _answer_and_send(message, uid: int, q: str, mode: str):
    async def _typing():
        while True:
            await message.chat.send_action("typing")
            await asyncio.sleep(4)
    typing = asyncio.create_task(_typing())
    try:
        result = await asyncio.to_thread(answer_question, q, mode)
    finally:
        typing.cancel()
    hits = result["hits"]
    text = compose_answer_text(q, result)
    log_qa(uid, q, text, [ch.chunk_id for ch, _ in hits])
    LAST_HITS[uid] = [ch.chunk_id for ch, _ in hits]
    LAST_Q[uid] = q
    rows = []
    if hits:
        rows += [[InlineKeyboardButton(f"متن کامل منبع {i}", callback_data=f"full:{i-1}")]
                 for i in range(1, len(hits) + 1)]
    other = "deep" if mode == "fast" else "fast"
    rows.append([InlineKeyboardButton(
        "🔍 همین سؤال را عمیق‌تر جواب بده" if other == "deep" else "⚡ همین سؤال را سریع و خلاصه جواب بده",
        callback_data=f"re:{other}")])
    keyboard = InlineKeyboardMarkup(rows)
    text = f"{MODE_LABEL[mode]}\n" + text
    for i, part in enumerate(_split_message(text)):
        await message.reply_text(part, reply_markup=keyboard if i == 0 else None)

async def handle_question(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if _chat_type(update) != "private":
        return  # private bot: never answer in groups
    if not access.can_ask(update.effective_user.id, _chat_type(update)):
        await _deny(update); return
    q = update.message.text.strip()
    await _answer_and_send(update.message, update.effective_user.id, q,
                           get_mode(update.effective_user.id))

async def reanswer(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not access.can_ask(q.from_user.id, "private"):
        await q.message.reply_text("این ربات خصوصی است."); return
    mode = q.data.split(":")[1]
    set_mode(q.from_user.id, mode)
    last = LAST_Q.get(q.from_user.id)
    if not last:
        await q.message.reply_text(f"{MODE_LABEL[mode]} فعال شد؛ سؤالت را بپرس."); return
    await _answer_and_send(q.message, q.from_user.id, last, mode)

def _split_message(text: str, limit: int = 4000) -> list[str]:
    """Split a long message at paragraph/sentence boundaries instead
    of cutting mid-word every 4000 chars (Telegram's cap)."""
    parts = []
    rest = text
    while len(rest) > limit:
        cut = rest.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = rest.rfind(". ", 0, limit)
        if cut < limit // 2:
            cut = rest.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        parts.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest:
        parts.append(rest)
    return parts


async def full_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not access.can_ask(q.from_user.id, "private"):
        await q.message.reply_text("این ربات خصوصی است."); return
    idx = int(q.data.split(":")[1])
    ids = LAST_HITS.get(q.from_user.id, [])
    if idx >= len(ids):
        await q.message.reply_text("این منبع دیگر در دسترس نیست؛ سؤال را دوباره بپرس."); return
    ch = get_chunk(ids[idx])
    if not ch:
        await q.message.reply_text("پیدا نشد."); return
    last_q = LAST_Q.get(q.from_user.id, "")
    p = merged_passage(ch, _evidence_quote(last_q, ch) if last_q else "")
    head = _cite_label(idx + 1, ch, pages=p["pages"]).splitlines()[0]
    body = _wrap_mark(p["text"], p["mark"])
    for part in _split_message(head + "\n\n" + body):
        await q.message.reply_text(part)

def _start_web():
    """Serve the public Q&A web app in the same process when the host
    gives us a PORT (Railway public networking). One process keeps the
    library, embeddings and memory footprint shared with the bot."""
    port = os.getenv("PORT")
    if not port:
        return
    import threading

    import uvicorn

    from app.web import app as web_app
    threading.Thread(
        target=uvicorn.run, args=(web_app,),
        kwargs={"host": "0.0.0.0", "port": int(port), "log_level": "warning",
                "timeout_keep_alive": 75, "limit_concurrency": 64, "backlog": 512},
        daemon=True).start()
    print(f"Web app listening on port {port}", flush=True)

def main():
    if not TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN تنظیم نشده است.")
    _start_web()
    if access.private_mode() and not access.admin_ids():
        print("WARNING: private mode but ADMIN_IDS is empty; use /whoami and set ADMIN_IDS/ALLOWED_IDS.")
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("mode", mode_cmd))
    app.add_handler(CommandHandler("fast", fast_cmd))
    app.add_handler(CommandHandler("deep", deep_cmd))
    app.add_handler(CommandHandler("whoami", whoami))
    app.add_handler(CommandHandler("sources", sources))
    app.add_handler(CommandHandler("history", history))
    app.add_handler(CommandHandler("addurl", addurl))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_file))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_question))
    app.add_handler(CallbackQueryHandler(full_text, pattern=r"^full:"))
    app.add_handler(CallbackQueryHandler(mode_callback, pattern=r"^mode:"))
    app.add_handler(CallbackQueryHandler(reanswer, pattern=r"^re:"))
    print("Private bot is running (polling)…")
    app.run_polling()

if __name__ == "__main__":
    main()
