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
import os
import tempfile

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

from app import access
from app.answer import answer_question
from app.ingest import ingest_file, ingest_url
from app.store import get_chunk, list_sources, log_qa, recent_qa

load_dotenv()
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")

def ensure_library_db():
    """On hosts with an empty volume (Railway first deploy), download the
    prebuilt library.db from LIBRARY_DB_URL (e.g. a GitHub release asset)."""
    from app.store import db_path
    path = db_path()
    url = os.getenv("LIBRARY_DB_URL", "")
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return
    if not url:
        return
    import urllib.request
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".download"
    urllib.request.urlretrieve(url, tmp)
    os.replace(tmp, path)

def ensure_semantic_assets():
    """Download the precomputed embeddings + ONNX model on first run when
    EMBEDDINGS_URL / EMBED_MODEL_BASE_URL point at hosted copies (e.g. GitHub
    release assets). Without them the bot still answers with keyword search."""
    from app.store import db_path
    base_dir = os.path.dirname(os.path.abspath(db_path()))
    jobs = []
    emb_url = os.getenv("EMBEDDINGS_URL", "")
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
        if os.path.exists(dest) and os.path.getsize(dest) > 0:
            continue
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            tmp = dest + ".download"
            urllib.request.urlretrieve(url, tmp)
            os.replace(tmp, dest)
        except Exception:
            pass  # semantic search stays off; keyword search still answers

ensure_library_db()
ensure_semantic_assets()
LAST_HITS: dict[int, list[str]] = {}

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
    await update.message.reply_text(
        "سلام رضا جان! سؤالت را بپرس؛ فقط از روی کتاب‌ها و مقاله‌های کتابخانه‌ات جواب می‌دهم و منبع دقیقش را می‌آورم.\n"
        "دستورها: /sources فهرست منابع، /history سؤال‌های اخیر\n"
        "برای افزودن منبع، فایل PDF/DOCX/TXT/MD بفرست یا از /addurl استفاده کن.")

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

async def handle_question(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if _chat_type(update) != "private":
        return  # private bot: never answer in groups
    if not access.can_ask(update.effective_user.id, _chat_type(update)):
        await _deny(update); return
    q = update.message.text.strip()
    await update.message.chat.send_action("typing")
    text, hits = answer_question(q)
    log_qa(update.effective_user.id, q, text, [ch.chunk_id for ch, _ in hits])
    LAST_HITS[update.effective_user.id] = [ch.chunk_id for ch, _ in hits]
    keyboard = None
    if hits:
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(f"متن کامل منبع {i}", callback_data=f"full:{i-1}")]
                                         for i in range(1, len(hits) + 1)])
    for i in range(0, len(text), 4000):
        await update.message.reply_text(text[i:i + 4000], reply_markup=keyboard if i == 0 else None)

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
    head = f"{ch.title}" + (f"، صفحه {ch.page}" if ch.page else "") + (f"، {ch.section}" if ch.section else "")
    await q.message.reply_text(head + "\n\n" + ch.text[:3800])

def main():
    if not TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN تنظیم نشده است.")
    if access.private_mode() and not access.admin_ids():
        print("WARNING: private mode but ADMIN_IDS is empty; use /whoami and set ADMIN_IDS/ALLOWED_IDS.")
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("whoami", whoami))
    app.add_handler(CommandHandler("sources", sources))
    app.add_handler(CommandHandler("history", history))
    app.add_handler(CommandHandler("addurl", addurl))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_file))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_question))
    app.add_handler(CallbackQueryHandler(full_text, pattern=r"^full:"))
    print("Private bot is running (polling)…")
    app.run_polling()

if __name__ == "__main__":
    main()
