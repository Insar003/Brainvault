import hashlib
import hmac
import io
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
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
    WebAppInfo,
)
from docx import Document as DocxDocument
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from pypdf import PdfReader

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
MAX_PARSE_BYTES = 15 * 1024 * 1024  # 15 MB cap for free Render RAM safety

bot: Optional[Bot] = (
    Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    if BOT_TOKEN
    else None
)
dp = Dispatcher()
router = Router()
dp.include_router(router)

db_pool: Optional[asyncpg.Pool] = None

# Temporary state for "Create new folder" flow in Telegram chat: user_id -> note_id
pending_new_folder: dict[int, int] = {}

# Built-in discipline detector (name -> keyword stems)
DISCIPLINE_RULES: list[tuple[str, list[str]]] = [
    (
        "Информационные основы защиты информации",
        [
            "информационные основы защит",
            "защита информац",
            "защиты информац",
            "кибербезопасн",
            "криптограф",
            "шифрован",
            "иози",
        ],
    ),
    (
        "Сертификация и стандартизация",
        [
            "сертификац",
            "стандартизац",
            "метролог",
            "гост ",
            "iso ",
            "исо ",
        ],
    ),
    (
        "Основы экономики и финансовой грамотности",
        [
            "основы экономик",
            "финансов",
            "бизнес-план",
            "бизнес план",
            "biznes-plan",
            "экономик",
            "маркетинг",
            "бюджет",
        ],
    ),
    (
        "Экология и безопасность жизнедеятельности",
        [
            "экологи",
            "безопасность жизнедеятельн",
            "безопасности жизнедеятельн",
            "бжд",
            "охрана труда",
        ],
    ),
    (
        "Культурология",
        [
            "культуролог",
            "мировая культура",
        ],
    ),
    (
        "Социология",
        [
            "социолог",
        ],
    ),
    (
        "Философия",
        [
            "философ",
            "онтолог",
            "гносеолог",
        ],
    ),
]

STUDY_ROOT_NAME = "Уроки"


def normalize_dsn(dsn: str) -> str:
    """Normalize Neon PostgreSQL URL for asyncpg compatibility."""
    if not dsn:
        return ""
    if dsn.startswith("postgres://"):
        dsn = "postgresql://" + dsn[len("postgres://") :]
    parsed = urlparse(dsn)
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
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
            CREATE TABLE IF NOT EXISTS folders (
                id SERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                name TEXT NOT NULL,
                parent_id INTEGER REFERENCES folders(id) ON DELETE CASCADE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_folders_user_parent
                ON folders (user_id, parent_id);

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
            ALTER TABLE notes ADD COLUMN IF NOT EXISTS folder_id INTEGER REFERENCES folders(id) ON DELETE SET NULL;
            ALTER TABLE notes ADD COLUMN IF NOT EXISTS extracted_text TEXT NOT NULL DEFAULT '';
            CREATE INDEX IF NOT EXISTS idx_notes_user_created
                ON notes (user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_notes_user_folder
                ON notes (user_id, folder_id);
            """
        )
    logger.info("PostgreSQL database initialized (v2 with nested folders & text extraction).")


async def close_db() -> None:
    global db_pool
    if db_pool is not None:
        await db_pool.close()
        db_pool = None


def require_pool() -> asyncpg.Pool:
    if db_pool is None:
        raise HTTPException(status_code=503, detail="База данных не подключена.")
    return db_pool


# -------------------- Text Extraction & Auto-Classification --------------------


def extract_text_from_bytes(file_name: str, data: bytes) -> str:
    """Extract plain text from DOCX, PDF, or TXT files."""
    lower = (file_name or "").lower()
    text_parts: list[str] = []

    try:
        if lower.endswith(".docx"):
            doc = DocxDocument(io.BytesIO(data))
            for p in doc.paragraphs:
                if p.text.strip():
                    text_parts.append(p.text.strip())
            for table in doc.tables:
                for row in table.rows:
                    row_text = " | ".join(
                        cell.text.strip() for cell in row.cells if cell.text.strip()
                    )
                    if row_text:
                        text_parts.append(row_text)
        elif lower.endswith(".pdf"):
            reader = PdfReader(io.BytesIO(data))
            for page in reader.pages[:40]:
                page_text = (page.extract_text() or "").strip()
                if page_text:
                    text_parts.append(page_text)
        elif lower.endswith((".txt", ".md", ".csv", ".py", ".html", ".json")):
            text_parts.append(data.decode("utf-8", errors="ignore"))
    except Exception as exc:
        logger.warning("Text extraction failed for %s: %s", file_name, exc)

    full_text = "\n".join(text_parts)
    # Keep up to 40k chars so DB stays fast and compact
    return re.sub(r"\s{3,}", "\n", full_text).strip()[:40000]


def extract_tags(text: str) -> list[str]:
    raw_tags = re.findall(r"#([\wа-яА-ЯёЁқҚғҒңҢүҮұҰһҺөӨіІ\-]+)", text or "")
    cleaned = []
    seen = set()
    for tag in raw_tags:
        low = tag.lower()
        if low not in seen:
            seen.add(low)
            cleaned.append(tag)
    return cleaned


async def get_or_create_folder(
    conn: asyncpg.Connection, user_id: int, name: str, parent_id: Optional[int] = None
) -> int:
    name = name.strip()[:80]
    if parent_id is None:
        row = await conn.fetchrow(
            "SELECT id FROM folders WHERE user_id = $1 AND parent_id IS NULL AND LOWER(name) = LOWER($2)",
            user_id,
            name,
        )
    else:
        row = await conn.fetchrow(
            "SELECT id FROM folders WHERE user_id = $1 AND parent_id = $2 AND LOWER(name) = LOWER($3)",
            user_id,
            parent_id,
            name,
        )
    if row:
        return int(row["id"])
    created = await conn.fetchrow(
        "INSERT INTO folders (user_id, name, parent_id) VALUES ($1, $2, $3) RETURNING id",
        user_id,
        name,
        parent_id,
    )
    return int(created["id"])


async def get_folder_tree(conn: asyncpg.Connection, user_id: int) -> list[dict]:
    """Return user's folders ordered as a depth-first tree with full path strings."""
    rows = await conn.fetch(
        """
        SELECT f.id, f.name, f.parent_id,
               (SELECT COUNT(*)::int FROM notes n WHERE n.user_id = f.user_id AND n.folder_id = f.id) AS notes_count,
               (SELECT COUNT(*)::int FROM folders c WHERE c.user_id = f.user_id AND c.parent_id = f.id) AS sub_count
        FROM folders f
        WHERE f.user_id = $1
        ORDER BY f.name ASC
        """,
        user_id,
    )
    by_parent: dict[Optional[int], list[dict]] = {}
    for r in rows:
        item = dict(r)
        by_parent.setdefault(item["parent_id"], []).append(item)

    result: list[dict] = []

    def walk(parent_id: Optional[int], depth: int, prefix: str) -> None:
        for folder in by_parent.get(parent_id, []):
            path = f"{prefix} › {folder['name']}" if prefix else folder["name"]
            folder["depth"] = depth
            folder["path"] = path
            result.append(folder)
            walk(folder["id"], depth + 1, path)

    walk(None, 0, "")
    return result


async def auto_detect_folder(
    conn: asyncpg.Connection,
    user_id: int,
    file_name: str,
    caption_or_text: str,
    extracted_text: str,
    tags: list[str],
) -> tuple[Optional[int], Optional[str]]:
    """
    Try to detect a target folder automatically:
    1) Explicit hashtag matching an existing folder or built-in discipline.
    2) Match against user's existing folder names in filename + first 4000 chars of document.
    3) Match against built-in discipline rules -> auto-creates 'Уроки / <Discipline>'.
    Returns (folder_id, display_path) or (None, None) if uncertain.
    """
    tree = await get_folder_tree(conn, user_id)
    # Prioritize filename + caption + first 4000 chars (title page / header)
    haystack = f"{file_name or ''}\n{caption_or_text or ''}\n{(extracted_text or '')[:4000]}".lower()

    # 1. Explicit #hashtag matching an existing folder
    if tags:
        first_tag = tags[0].replace("_", " ").lower()
        for f in tree:
            if f["name"].lower() == first_tag or first_tag in f["name"].lower():
                return f["id"], f["path"]

    # 2. Check existing user folders (skip generic root like "Уроки" so subfolders win)
    best_existing: Optional[dict] = None
    best_len = 0
    for f in tree:
        fname = f["name"].lower().strip()
        if len(fname) < 4 or fname in {"уроки", "личное", "общее", "разное", "файлы"}:
            continue
        # Match full name or significant stem (first word >= 5 chars)
        first_word = fname.split()[0]
        matched = fname in haystack or (len(first_word) >= 5 and first_word[:6] in haystack)
        if matched and len(fname) > best_len:
            best_existing = f
            best_len = len(fname)
    if best_existing:
        return best_existing["id"], best_existing["path"]

    # 3. Check built-in discipline rules -> auto-create inside 'Уроки'
    for disc_name, keywords in DISCIPLINE_RULES:
        if any(kw in haystack for kw in keywords):
            study_root_id = await get_or_create_folder(conn, user_id, STUDY_ROOT_NAME, None)
            disc_folder_id = await get_or_create_folder(conn, user_id, disc_name, study_root_id)
            return disc_folder_id, f"{STUDY_ROOT_NAME} › {disc_name}"

    return None, None


# -------------------- Keyboards & Telegram Auth --------------------


def make_open_app_keyboard(note_id: Optional[int] = None) -> Optional[InlineKeyboardMarkup]:
    rows = []
    if PUBLIC_URL:
        rows.append(
            [InlineKeyboardButton(text="📂 Открыть BrainVault", web_app=WebAppInfo(url=PUBLIC_URL))]
        )
    if note_id is not None:
        rows.append(
            [InlineKeyboardButton(text="🔀 Выбрать другую папку", callback_data=f"pk:{note_id}")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def build_folder_picker_keyboard(
    conn: asyncpg.Connection, user_id: int, note_id: int
) -> InlineKeyboardMarkup:
    tree = await get_folder_tree(conn, user_id)
    rows: list[list[InlineKeyboardButton]] = []

    for f in tree[:24]:
        indent = "↳ " * min(f["depth"], 3)
        label = f"{indent}📁 {f['name']}"
        if len(label) > 38:
            label = label[:37] + "…"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"mv:{note_id}:{f['id']}")])

    rows.append(
        [InlineKeyboardButton(text="➕ Создать новую папку", callback_data=f"nf:{note_id}")]
    )
    rows.append(
        [InlineKeyboardButton(text="📥 Без папки", callback_data=f"mv:{note_id}:0")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def verify_telegram_init_data(init_data: str) -> dict:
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


# -------------------- Telegram Bot Handlers --------------------


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    text = (
        "<b>BrainVault v2.0</b> 🧠\n\n"
        "Умный архив с вложенными папками (как в Google Диске) и чтением файлов.\n\n"
        "<b>Как работает:</b>\n"
        "• Кидай <b>PDF, Word (.docx), фото, ссылки или заметки</b>.\n"
        "• Бот сам читает текст внутри Word/PDF, узнаёт предмет и раскладывает файл в нужную папку внутри <b>Уроки</b>.\n"
        "• Если предмет не распознан — бот покажет кнопки всех твоих папок, кнопку <b>➕ Создать новую</b> и <b>📥 Без папки</b>.\n"
        "• Команда <code>/find слово</code> ищет прямо в чате по названиям и тексту внутри файлов."
    )
    await message.answer(text, reply_markup=make_open_app_keyboard())


@router.message(Command("find"))
async def cmd_find(message: Message) -> None:
    if message.from_user is None or db_pool is None:
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer("Напиши запрос после команды, например: <code>/find сертификация</code>")
        return
    q = parts[1].strip()
    user_id = message.from_user.id

    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, title, subject, item_type
            FROM notes
            WHERE user_id = $1 AND (
                title ILIKE $2 OR subject ILIKE $2 OR tags ILIKE $2
                OR content ILIKE $2 OR extracted_text ILIKE $2 OR COALESCE(file_name, '') ILIKE $2
            )
            ORDER BY created_at DESC
            LIMIT 8
            """,
            user_id,
            f"%{q}%",
        )

    if not rows:
        await message.answer(f"По запросу <b>{q}</b> ничего не найдено.")
        return

    buttons = [
        [InlineKeyboardButton(text=f"📩 {r['title'][:36]}", callback_data=f"sd:{r['id']}")]
        for r in rows
    ]
    await message.answer(
        f"🔍 Найдено по запросу <b>{q}</b> ({len(rows)}):",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@router.callback_query(F.data.startswith("pk:"))
async def cb_pick_folder(callback: CallbackQuery) -> None:
    if callback.from_user is None or db_pool is None or callback.message is None:
        return
    note_id = int(callback.data.split(":")[1])
    async with db_pool.acquire() as conn:
        kb = await build_folder_picker_keyboard(conn, callback.from_user.id, note_id)
    await callback.message.edit_text(
        "📁 <b>Выбери папку для этого файла:</b>",
        reply_markup=kb,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("mv:"))
async def cb_move_note(callback: CallbackQuery) -> None:
    if callback.from_user is None or db_pool is None or callback.message is None:
        return
    _, note_id_s, folder_id_s = callback.data.split(":")
    note_id = int(note_id_s)
    folder_id = int(folder_id_s)
    user_id = callback.from_user.id

    async with db_pool.acquire() as conn:
        if folder_id == 0:
            await conn.execute(
                "UPDATE notes SET folder_id = NULL, subject = 'Без папки' WHERE id = $1 AND user_id = $2",
                note_id,
                user_id,
            )
            path_label = "Без папки"
        else:
            tree = await get_folder_tree(conn, user_id)
            folder = next((f for f in tree if f["id"] == folder_id), None)
            if not folder:
                await callback.answer("Папка не найдена", show_alert=True)
                return
            await conn.execute(
                "UPDATE notes SET folder_id = $1, subject = $2 WHERE id = $3 AND user_id = $4",
                folder_id,
                folder["name"],
                note_id,
                user_id,
            )
            path_label = folder["path"]

    await callback.message.edit_text(
        f"✅ <b>Готово!</b> Файл сохранён в: <b>{path_label}</b>",
        reply_markup=make_open_app_keyboard(note_id),
    )
    await callback.answer("Перемещено")


@router.callback_query(F.data.startswith("nf:"))
async def cb_new_folder_prompt(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    note_id = int(callback.data.split(":")[1])
    pending_new_folder[callback.from_user.id] = note_id
    await callback.message.edit_text(
        "✏️ <b>Напиши название новой папки</b> в ответном сообщении.\n\n"
        "<i>Подсказка: чтобы создать папку внутри другой, напиши через слэш, например:</i>\n"
        "<code>Уроки / Философия / Конспекты</code>"
    )
    await callback.answer()


@router.callback_query(F.data.startswith("sd:"))
async def cb_send_note(callback: CallbackQuery) -> None:
    if callback.from_user is None or db_pool is None:
        return
    note_id = int(callback.data.split(":")[1])
    try:
        await send_note_by_id(callback.from_user.id, note_id)
        await callback.answer("Отправлено!")
    except Exception:
        await callback.answer("Не удалось отправить файл", show_alert=True)


@router.message(F.document | F.photo | F.voice | F.audio | F.video | F.text)
async def save_incoming_message(message: Message) -> None:
    if message.from_user is None or db_pool is None:
        return

    user_id = message.from_user.id

    # Handle pending "Create new folder" reply
    if message.text and not message.text.startswith("/") and user_id in pending_new_folder:
        note_id = pending_new_folder.pop(user_id)
        raw_path = message.text.strip()
        segments = [seg.strip() for seg in raw_path.split("/") if seg.strip()]
        if not segments:
            await message.answer("Название пустое, попробуй ещё раз.")
            return

        async with db_pool.acquire() as conn:
            parent_id: Optional[int] = None
            for seg in segments:
                parent_id = await get_or_create_folder(conn, user_id, seg, parent_id)
            await conn.execute(
                "UPDATE notes SET folder_id = $1, subject = $2 WHERE id = $3 AND user_id = $4",
                parent_id,
                segments[-1],
                note_id,
                user_id,
            )

        pretty_path = " › ".join(segments)
        await message.answer(
            f"✅ Создал папку <b>{pretty_path}</b> и положил туда файл!",
            reply_markup=make_open_app_keyboard(note_id),
        )
        return

    caption_or_text = (message.caption or message.text or "").strip()
    tags_list = extract_tags(caption_or_text)
    tags_str = " ".join(f"#{t}" for t in tags_list)

    item_type = "text"
    title = ""
    content = caption_or_text
    file_id: Optional[str] = None
    file_name: Optional[str] = None
    extracted_text = ""

    if message.document:
        item_type = "document"
        file_id = message.document.file_id
        file_name = message.document.file_name or "Документ"
        title = file_name
        # Download and extract text for DOCX / PDF / TXT
        if bot is not None and (message.document.file_size or 0) <= MAX_PARSE_BYTES:
            if file_name.lower().endswith((".docx", ".pdf", ".txt", ".md")):
                try:
                    tg_file = await bot.get_file(file_id)
                    buf = io.BytesIO()
                    await bot.download_file(tg_file.file_path, destination=buf)
                    extracted_text = extract_text_from_bytes(file_name, buf.getvalue())
                except Exception as exc:
                    logger.warning("Could not download/parse %s: %s", file_name, exc)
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
        folder_id, detected_path = await auto_detect_folder(
            conn, user_id, file_name or title, caption_or_text, extracted_text, tags_list
        )
        subject_label = detected_path.split(" › ")[-1] if detected_path else "Без папки"

        row = await conn.fetchrow(
            """
            INSERT INTO notes (user_id, item_type, title, subject, tags, content, file_id, file_name, folder_id, extracted_text)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            RETURNING id
            """,
            user_id,
            item_type,
            title,
            subject_label,
            tags_str,
            content,
            file_id,
            file_name,
            folder_id,
            extracted_text,
        )
        note_id = int(row["id"])

        if folder_id is not None and detected_path:
            parsed_badge = "\n🔎 <i>Текст файла проиндексирован для поиска</i>" if extracted_text else ""
            await message.answer(
                f"✅ <b>Распознал и сохранил!</b>\n"
                f"📄 {title}\n"
                f"📁 Папка: <b>{detected_path}</b>{parsed_badge}",
                reply_markup=make_open_app_keyboard(note_id),
            )
        else:
            kb = await build_folder_picker_keyboard(conn, user_id, note_id)
            parsed_badge = " (текст внутри проиндексирован)" if extracted_text else ""
            await message.answer(
                f"📥 <b>Файл получен{parsed_badge}:</b> {title}\n\n"
                f"Не понял автоматически, в какую папку положить — <b>куда добавить?</b>",
                reply_markup=kb,
            )


async def send_note_by_id(user_id: int, item_id: int) -> None:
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


# -------------------- FastAPI Lifecycle & REST API --------------------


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
    yield
    await close_db()
    if bot is not None:
        await bot.session.close()


app = FastAPI(title="BrainVault v2", lifespan=lifespan)


class FolderCreate(BaseModel):
    name: str
    parent_id: Optional[int] = None


class FolderRename(BaseModel):
    name: str


class ItemCreate(BaseModel):
    title: str
    folder_id: Optional[int] = None
    tags: str = ""
    content: str = ""
    item_type: str = "text"


class ItemUpdate(BaseModel):
    title: Optional[str] = None
    folder_id: Optional[int] = None
    clear_folder: bool = False
    tags: Optional[str] = None
    content: Optional[str] = None


@app.get("/")
async def serve_mini_app():
    if not INDEX_PATH.exists():
        raise HTTPException(status_code=404, detail="index.html не найден.")
    return FileResponse(INDEX_PATH, media_type="text/html; charset=utf-8")


@app.get("/health")
async def health():
    return {"status": "ok", "version": 2, "db": db_pool is not None, "bot": bot is not None}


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


def make_snippet(text: str, query: str) -> str:
    if not text or not query:
        return ""
    idx = text.lower().find(query.lower())
    if idx == -1:
        return ""
    start = max(0, idx - 45)
    end = min(len(text), idx + len(query) + 75)
    snippet = text[start:end].replace("\n", " ").strip()
    if start > 0:
        snippet = "…" + snippet
    if end < len(text):
        snippet = snippet + "…"
    return snippet


@app.get("/api/browse")
async def browse(
    folder_id: Optional[int] = Query(default=None),
    q: str = Query(default=""),
    item_type: str = Query(default="all"),
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_telegram_init_data(x_telegram_init_data)
    user_id = int(user["id"])
    pool = require_pool()

    async with pool.acquire() as conn:
        all_folders = await get_folder_tree(conn, user_id)
        folder_map = {f["id"]: f for f in all_folders}

        # Build breadcrumbs for current folder
        breadcrumbs: list[dict] = []
        cur = folder_id
        seen_ids = set()
        while cur is not None and cur in folder_map and cur not in seen_ids:
            seen_ids.add(cur)
            f = folder_map[cur]
            breadcrumbs.append({"id": f["id"], "name": f["name"]})
            cur = f["parent_id"]
        breadcrumbs.reverse()

        # Subfolders of current folder (hidden when actively searching)
        if q.strip():
            subfolders = [
                f for f in all_folders if q.strip().lower() in f["name"].lower()
            ]
        else:
            subfolders = [f for f in all_folders if f["parent_id"] == folder_id]

        # Notes query
        conditions = ["user_id = $1"]
        params: list = [user_id]

        if q.strip():
            params.append(f"%{q.strip()}%")
            idx = len(params)
            conditions.append(
                f"(title ILIKE ${idx} OR subject ILIKE ${idx} OR tags ILIKE ${idx} "
                f"OR content ILIKE ${idx} OR extracted_text ILIKE ${idx} OR COALESCE(file_name, '') ILIKE ${idx})"
            )
        else:
            if folder_id is None:
                conditions.append("folder_id IS NULL")
            else:
                params.append(folder_id)
                conditions.append(f"folder_id = ${len(params)}")

        if item_type and item_type != "all":
            if item_type == "media":
                conditions.append("item_type IN ('photo', 'video', 'voice', 'audio')")
            else:
                params.append(item_type)
                conditions.append(f"item_type = ${len(params)}")

        where_sql = " AND ".join(conditions)
        rows = await conn.fetch(
            f"""
            SELECT id, item_type, title, subject, tags, content, file_id, file_name, folder_id, extracted_text, created_at
            FROM notes
            WHERE {where_sql}
            ORDER BY created_at DESC
            LIMIT 200
            """,
            *params,
        )

    q_clean = q.strip()
    items = []
    for r in rows:
        fid = r["folder_id"]
        fpath = folder_map[fid]["path"] if fid in folder_map else "Без папки"
        snippet = make_snippet(r["extracted_text"] or "", q_clean) if q_clean else ""
        items.append(
            {
                "id": r["id"],
                "item_type": r["item_type"],
                "title": r["title"],
                "folder_id": fid,
                "folder_path": fpath,
                "tags": r["tags"],
                "content": r["content"],
                "has_file": bool(r["file_id"]),
                "has_extracted": bool(r["extracted_text"]),
                "snippet": snippet,
                "file_name": r["file_name"],
                "created_at": r["created_at"].isoformat(),
            }
        )

    return {
        "breadcrumbs": breadcrumbs,
        "subfolders": subfolders,
        "all_folders": [{"id": f["id"], "name": f["name"], "path": f["path"], "depth": f["depth"]} for f in all_folders],
        "items": items,
        "user": {"first_name": user.get("first_name", "")},
    }


@app.post("/api/folders")
async def create_folder_api(
    payload: FolderCreate,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_telegram_init_data(x_telegram_init_data)
    user_id = int(user["id"])
    pool = require_pool()
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Название папки не может быть пустым.")

    async with pool.acquire() as conn:
        fid = await get_or_create_folder(conn, user_id, name, payload.parent_id)
    return {"id": fid, "name": name, "parent_id": payload.parent_id}


@app.patch("/api/folders/{folder_id}")
async def rename_folder_api(
    folder_id: int,
    payload: FolderRename,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_telegram_init_data(x_telegram_init_data)
    user_id = int(user["id"])
    pool = require_pool()
    name = payload.name.strip()[:80]
    if not name:
        raise HTTPException(status_code=400, detail="Название не может быть пустым.")

    async with pool.acquire() as conn:
        res = await conn.execute(
            "UPDATE folders SET name = $1 WHERE id = $2 AND user_id = $3",
            name,
            folder_id,
            user_id,
        )
        await conn.execute(
            "UPDATE notes SET subject = $1 WHERE folder_id = $2 AND user_id = $3",
            name,
            folder_id,
            user_id,
        )
    if res == "UPDATE 0":
        raise HTTPException(status_code=404, detail="Папка не найдена.")
    return {"ok": True}


@app.delete("/api/folders/{folder_id}")
async def delete_folder_api(
    folder_id: int,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_telegram_init_data(x_telegram_init_data)
    user_id = int(user["id"])
    pool = require_pool()
    async with pool.acquire() as conn:
        # Files inside deleted folder stay safe (move to "Без папки" via ON DELETE SET NULL)
        res = await conn.execute(
            "DELETE FROM folders WHERE id = $1 AND user_id = $2",
            folder_id,
            user_id,
        )
    if res == "DELETE 0":
        raise HTTPException(status_code=404, detail="Папка не найдена.")
    return {"ok": True}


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

    async with pool.acquire() as conn:
        subject = "Без папки"
        if payload.folder_id is not None:
            frow = await conn.fetchrow(
                "SELECT name FROM folders WHERE id = $1 AND user_id = $2",
                payload.folder_id,
                user_id,
            )
            if frow:
                subject = frow["name"]

        row = await conn.fetchrow(
            """
            INSERT INTO notes (user_id, item_type, title, subject, tags, content, folder_id)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            RETURNING id
            """,
            user_id,
            item_type,
            title[:150],
            subject,
            payload.tags.strip()[:200],
            payload.content.strip(),
            payload.folder_id,
        )
    return {"id": row["id"], "ok": True}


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
        new_tags = (payload.tags if payload.tags is not None else existing["tags"]).strip()
        new_content = (payload.content if payload.content is not None else existing["content"]).strip()

        new_folder_id = existing["folder_id"]
        new_subject = existing["subject"]

        if payload.clear_folder:
            new_folder_id = None
            new_subject = "Без папки"
        elif payload.folder_id is not None:
            frow = await conn.fetchrow(
                "SELECT name FROM folders WHERE id = $1 AND user_id = $2",
                payload.folder_id,
                user_id,
            )
            if not frow:
                raise HTTPException(status_code=404, detail="Папка не найдена.")
            new_folder_id = payload.folder_id
            new_subject = frow["name"]

        await conn.execute(
            """
            UPDATE notes
            SET title = $1, subject = $2, tags = $3, content = $4, folder_id = $5
            WHERE id = $6 AND user_id = $7
            """,
            new_title[:150],
            new_subject,
            new_tags[:200],
            new_content,
            new_folder_id,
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
    await send_note_by_id(int(user["id"]), item_id)
    return {"ok": True}
