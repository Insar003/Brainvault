import hashlib
import hmac
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import asyncpg
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
    WebAppInfo,
)
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("brainvault")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
RAW_DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
PUBLIC_URL = (
    os.getenv("WEBHOOK_URL", "").strip()
    or os.getenv("RENDER_EXTERNAL_URL", "").strip()
).rstrip("/")

WEBHOOK_SECRET = (
    hashlib.sha256(f"bv-secret:{BOT_TOKEN}".encode()).hexdigest()[:32]
    if BOT_TOKEN
    else "dev-secret"
)

BASE_DIR = Path(__file__).resolve().parent
INDEX_PATH = BASE_DIR / "index.html"

bot: Optional[Bot] = (
    Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    if BOT_TOKEN
    else None
)
dp = Dispatcher()
router = Router()
dp.include_router(router)

db_pool: Optional[asyncpg.Pool] = None


def normalize_dsn(dsn: str) -> str:
    """Normalize Neon PostgreSQL URL for asyncpg compatibility."""
    if not dsn:
        return ""
    if dsn.startswith("postgres://"):
        dsn = "postgresql://" + dsn[len("postgres://") :]
    parsed = urlparse(dsn)
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    # asyncpg does not support channel_binding query param in some versions
    params.pop("channel_binding", None)
    new_query = urlencode(params)
    return urlunparse(parsed._replace(query=new_query))


async def init_db() -> None:
    global db_pool
    if not RAW_DATABASE_URL:
        logger.warning("DATABASE_URL is not set. Database features will be unavailable.")
        return

    dsn = normalize_dsn(RAW_DATABASE_URL)
    db_pool = await asyncpg.create_pool(dsn=dsn, min_size=1, max_size=5)
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notes (
                id SERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                item_type TEXT NOT NULL,
                title TEXT NOT NULL,
                subject TEXT NOT NULL DEFAULT 'Без папки',
                tags TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                file_id TEXT,
                file_name TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_notes_user_created
                ON notes (user_id, created_at DESC);
            """
        )
    logger.info("PostgreSQL database initialized.")


async def close_db() -> None:
    global db_pool
    if db_pool is not None:
        await db_pool.close()
        db_pool = None


def extract_subject_and_tags(text: str) -> tuple[str, str]:
    """Extract #hashtags from text. First hashtag becomes the subject folder."""
    raw_tags = re.findall(r"#([\wа-яА-ЯёЁқҚғҒңҢүҮұҰһҺөӨіІ\-]+)", text or "")
    cleaned = []
    seen = set()
    for tag in raw_tags:
        low = tag.lower()
        if low not in seen:
            seen.add(low)
            cleaned.append(tag)
    if not cleaned:
        return "Без папки", ""
    subject = cleaned[0].replace("_", " ").capitalize()
    tags_str = " ".join(f"#{t}" for t in cleaned)
    return subject, tags_str


def make_open_app_keyboard() -> Optional[InlineKeyboardMarkup]:
    if not PUBLIC_URL:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📂 Открыть BrainVault",
                    web_app=WebAppInfo(url=PUBLIC_URL),
                )
            ]
        ]
    )


def verify_telegram_init_data(init_data: str) -> dict:
    """Validate Telegram Mini App initData via HMAC-SHA256."""
    if not BOT_TOKEN:
        raise HTTPException(status_code=500, detail="BOT_TOKEN не настроен на сервере.")
    if not init_data:
        raise HTTPException(status_code=401, detail="Отсутствуют данные авторизации Telegram.")

    parsed = dict(parse_qsl(init_data, strict_parsing=False))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="Некорректная подпись Telegram.")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    computed_hash = hmac.new(
        secret_key, data_check_string.encode(), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(computed_hash, received_hash):
        raise HTTPException(status_code=401, detail="Ошибка проверки подписи Telegram.")

    user_raw = parsed.get("user")
    if not user_raw:
        raise HTTPException(status_code=401, detail="Пользователь Telegram не найден.")
    return json.loads(user_raw)


def require_pool() -> asyncpg.Pool:
    if db_pool is None:
        raise HTTPException(status_code=503, detail="База данных не подключена.")
    return db_pool


# -------------------- Telegram Bot Handlers --------------------


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    text = (
        "<b>Привет! Это BrainVault</b> 🧠\n\n"
        "Твой личный облачный архив конспектов, файлов и ссылок.\n\n"
        "<b>Как пользоваться:</b>\n"
        "• Просто отправь или перешли мне <b>PDF, Word, фото доски, голосовое, ссылку или заметку</b>.\n"
        "• Добавь хештег в подпись (например, <code>#криптография</code> или <code>#философия</code>) — я сам положу файл в нужную папку.\n"
        "• Открой Mini App по кнопке ниже, чтобы искать конспекты и получать любой файл обратно в чат в один клик."
    )
    await message.answer(text, reply_markup=make_open_app_keyboard())


@router.message(F.document | F.photo | F.voice | F.audio | F.video | F.text)
async def save_incoming_message(message: Message) -> None:
    if message.from_user is None:
        return
    if db_pool is None:
        await message.answer("⚠️ База данных ещё не настроена. Проверь переменную DATABASE_URL.")
        return

    user_id = message.from_user.id
    caption_or_text = (message.caption or message.text or "").strip()
    subject, tags = extract_subject_and_tags(caption_or_text)

    item_type = "text"
    title = ""
    content = caption_or_text
    file_id: Optional[str] = None
    file_name: Optional[str] = None

    if message.document:
        item_type = "document"
        file_id = message.document.file_id
        file_name = message.document.file_name or "Документ"
        title = file_name
    elif message.photo:
        item_type = "photo"
        file_id = message.photo[-1].file_id
        file_name = "Фото конспекта"
        clean_caption = re.sub(r"#[\wа-яА-ЯёЁқҚғҒңҢүҮұҰһҺөӨіІ\-]+", "", caption_or_text).strip()
        title = clean_caption[:80] if clean_caption else "Фото конспекта"
    elif message.voice:
        item_type = "voice"
        file_id = message.voice.file_id
        file_name = "Голосовая заметка"
        title = caption_or_text[:80] if caption_or_text else "Голосовая заметка"
    elif message.audio:
        item_type = "audio"
        file_id = message.audio.file_id
        file_name = message.audio.file_name or message.audio.title or "Аудиофайл"
        title = file_name
    elif message.video:
        item_type = "video"
        file_id = message.video.file_id
        file_name = message.video.file_name or "Видео"
        title = caption_or_text[:80] if caption_or_text else file_name
    elif message.text:
        if message.text.startswith("/"):
            return
        url_match = re.search(r"https?://\S+", message.text)
        if url_match:
            item_type = "link"
            url = url_match.group(0)
            host = urlparse(url).netloc.replace("www.", "")
            clean_text = re.sub(r"https?://\S+", "", caption_or_text)
            clean_text = re.sub(r"#[\wа-яА-ЯёЁқҚғҒңҢүҮұҰһҺөӨіІ\-]+", "", clean_text).strip()
            title = clean_text[:80] if clean_text else f"Ссылка: {host}"
        else:
            item_type = "text"
            clean_text = re.sub(r"#[\wа-яА-ЯёЁқҚғҒңҢүҮұҰһҺөӨіІ\-]+", "", caption_or_text).strip()
            first_line = clean_text.splitlines()[0] if clean_text else "Заметка"
            title = first_line[:80]

    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO notes (user_id, item_type, title, subject, tags, content, file_id, file_name)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """,
            user_id,
            item_type,
            title,
            subject,
            tags,
            content,
            file_id,
            file_name,
        )

    type_labels = {
        "document": "📄 Файл",
        "photo": "🖼 Фото",
        "link": "🔗 Ссылка",
        "text": "📝 Заметка",
        "voice": "🎙 Голосовое",
        "audio": "🎵 Аудио",
        "video": "🎬 Видео",
    }
    label = type_labels.get(item_type, "📌 Материал")
    await message.answer(
        f"✅ <b>Сохранено в BrainVault</b>\n"
        f"{label}: {title}\n"
        f"📁 Папка: <b>{subject}</b>",
        reply_markup=make_open_app_keyboard(),
    )


# -------------------- FastAPI Lifecycle & Routes --------------------


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_db()
    if bot is not None and PUBLIC_URL:
        webhook_url = f"{PUBLIC_URL}/webhook"
        try:
            await bot.set_webhook(
                url=webhook_url,
                secret_token=WEBHOOK_SECRET,
                drop_pending_updates=False,
            )
            logger.info("Telegram webhook set to %s", webhook_url)
        except Exception as exc:
            logger.error("Failed to set Telegram webhook: %s", exc)
    else:
        logger.warning("Webhook was not set (missing BOT_TOKEN or PUBLIC_URL).")

    yield

    await close_db()
    if bot is not None:
        await bot.session.close()


app = FastAPI(title="BrainVault", lifespan=lifespan)


class ItemCreate(BaseModel):
    title: str
    subject: str = "Без папки"
    tags: str = ""
    content: str = ""
    item_type: str = "text"


class ItemUpdate(BaseModel):
    title: Optional[str] = None
    subject: Optional[str] = None
    tags: Optional[str] = None
    content: Optional[str] = None


@app.get("/")
async def serve_mini_app():
    if not INDEX_PATH.exists():
        raise HTTPException(status_code=404, detail="index.html не найден.")
    return FileResponse(INDEX_PATH, media_type="text/html; charset=utf-8")


@app.get("/health")
async def health():
    return {"status": "ok", "db": db_pool is not None, "bot": bot is not None}


@app.post("/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: Optional[str] = Header(default=None),
):
    if bot is None:
        raise HTTPException(status_code=503, detail="Bot is not configured.")
    if x_telegram_bot_api_secret_token != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Invalid webhook secret.")
    data = await request.json()
    update = Update.model_validate(data, context={"bot": bot})
    await dp.feed_update(bot=bot, update=update)
    return JSONResponse({"ok": True})


@app.get("/api/items")
async def list_items(
    q: str = Query(default=""),
    subject: str = Query(default=""),
    item_type: str = Query(default=""),
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_telegram_init_data(x_telegram_init_data)
    user_id = int(user["id"])
    pool = require_pool()

    conditions = ["user_id = $1"]
    params: list = [user_id]

    if subject and subject != "Все":
        params.append(subject)
        conditions.append(f"subject = ${len(params)}")

    if item_type and item_type != "all":
        if item_type == "media":
            conditions.append("item_type IN ('photo', 'video', 'voice', 'audio')")
        else:
            params.append(item_type)
            conditions.append(f"item_type = ${len(params)}")

    if q.strip():
        params.append(f"%{q.strip()}%")
        idx = len(params)
        conditions.append(
            f"(title ILIKE ${idx} OR subject ILIKE ${idx} OR tags ILIKE ${idx} "
            f"OR content ILIKE ${idx} OR COALESCE(file_name, '') ILIKE ${idx})"
        )

    where_sql = " AND ".join(conditions)

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT id, item_type, title, subject, tags, content, file_id, file_name, created_at
            FROM notes
            WHERE {where_sql}
            ORDER BY created_at DESC
            LIMIT 200
            """,
            *params,
        )
        subj_rows = await conn.fetch(
            """
            SELECT subject, COUNT(*)::int AS cnt
            FROM notes
            WHERE user_id = $1
            GROUP BY subject
            ORDER BY cnt DESC, subject ASC
            """,
            user_id,
        )

    items = [
        {
            "id": r["id"],
            "item_type": r["item_type"],
            "title": r["title"],
            "subject": r["subject"],
            "tags": r["tags"],
            "content": r["content"],
            "has_file": bool(r["file_id"]),
            "file_name": r["file_name"],
            "created_at": r["created_at"].isoformat(),
        }
        for r in rows
    ]
    subjects = [{"name": r["subject"], "count": r["cnt"]} for r in subj_rows]
    return {"items": items, "subjects": subjects, "user": {"first_name": user.get("first_name", "")}}


@app.post("/api/items")
async def create_item(
    payload: ItemCreate,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_telegram_init_data(x_telegram_init_data)
    user_id = int(user["id"])
    pool = require_pool()

    title = payload.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Название не может быть пустым.")

    item_type = payload.item_type
    if item_type == "text" and re.search(r"https?://\S+", payload.content or ""):
        item_type = "link"

    subject = payload.subject.strip() or "Без папки"
    tags = payload.tags.strip()

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO notes (user_id, item_type, title, subject, tags, content)
            VALUES ($1, $2, $3, $4, $5, $6)
            RETURNING id, item_type, title, subject, tags, content, file_id, file_name, created_at
            """,
            user_id,
            item_type,
            title[:150],
            subject[:60],
            tags[:200],
            payload.content.strip(),
        )

    return {
        "id": row["id"],
        "item_type": row["item_type"],
        "title": row["title"],
        "subject": row["subject"],
        "tags": row["tags"],
        "content": row["content"],
        "has_file": False,
        "file_name": None,
        "created_at": row["created_at"].isoformat(),
    }


@app.patch("/api/items/{item_id}")
async def update_item(
    item_id: int,
    payload: ItemUpdate,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_telegram_init_data(x_telegram_init_data)
    user_id = int(user["id"])
    pool = require_pool()

    async with pool.acquire() as conn:
        existing = await conn.fetchrow(
            "SELECT * FROM notes WHERE id = $1 AND user_id = $2", item_id, user_id
        )
        if not existing:
            raise HTTPException(status_code=404, detail="Запись не найдена.")

        new_title = (payload.title if payload.title is not None else existing["title"]).strip() or existing["title"]
        new_subject = (payload.subject if payload.subject is not None else existing["subject"]).strip() or "Без папки"
        new_tags = (payload.tags if payload.tags is not None else existing["tags"]).strip()
        new_content = (payload.content if payload.content is not None else existing["content"]).strip()

        await conn.execute(
            """
            UPDATE notes
            SET title = $1, subject = $2, tags = $3, content = $4
            WHERE id = $5 AND user_id = $6
            """,
            new_title[:150],
            new_subject[:60],
            new_tags[:200],
            new_content,
            item_id,
            user_id,
        )

    return {"ok": True}


@app.delete("/api/items/{item_id}")
async def delete_item(
    item_id: int,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_telegram_init_data(x_telegram_init_data)
    user_id = int(user["id"])
    pool = require_pool()

    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM notes WHERE id = $1 AND user_id = $2", item_id, user_id
        )
    if result == "DELETE 0":
        raise HTTPException(status_code=404, detail="Запись не найдена.")
    return {"ok": True}


@app.post("/api/items/{item_id}/send")
async def send_item_to_chat(
    item_id: int,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_telegram_init_data(x_telegram_init_data)
    user_id = int(user["id"])
    pool = require_pool()
    if bot is None:
        raise HTTPException(status_code=503, detail="Бот не настроен.")

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM notes WHERE id = $1 AND user_id = $2", item_id, user_id
        )
    if not row:
        raise HTTPException(status_code=404, detail="Запись не найдена.")

    caption = f"📁 <b>{row['subject']}</b> — {row['title']}"
    if row["content"] and row["content"] != row["title"]:
        caption += f"\n\n{row['content'][:800]}"

    item_type = row["item_type"]
    file_id = row["file_id"]

    try:
        if item_type == "document" and file_id:
            await bot.send_document(chat_id=user_id, document=file_id, caption=caption)
        elif item_type == "photo" and file_id:
            await bot.send_photo(chat_id=user_id, photo=file_id, caption=caption)
        elif item_type == "voice" and file_id:
            await bot.send_voice(chat_id=user_id, voice=file_id, caption=caption)
        elif item_type == "audio" and file_id:
            await bot.send_audio(chat_id=user_id, audio=file_id, caption=caption)
        elif item_type == "video" and file_id:
            await bot.send_video(chat_id=user_id, video=file_id, caption=caption)
        else:
            await bot.send_message(chat_id=user_id, text=caption)
    except Exception as exc:
        logger.error("Failed to send item %s to chat: %s", item_id, exc)
        raise HTTPException(status_code=500, detail="Не удалось отправить файл в чат.")

    return {"ok": True}
