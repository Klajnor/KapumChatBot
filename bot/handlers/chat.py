from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from io import BytesIO
from types import SimpleNamespace
from typing import Any

from aiogram import F, Router
from aiogram.enums import ChatAction, ChatType
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    Message,
    ReplyParameters,
    User,
)

from bot.bot import get_bot_id, get_bot_username
from bot.config import config
from bot.database.session import async_session_factory
from bot.handlers.reminders import maybe_freeform_reminder, maybe_timezone_dialog
from bot.handlers.status import maybe_status_request
from bot.keyboards.inline import (
    get_answer_keyboard,
    get_enhance_choice_keyboard,
    get_files_keyboard,
    get_resend_model_keyboard,
)
from bot.services import limits
from bot.services.access import AccessResult, check_access, guest_hint, refund_access
from bot.services.ai_client import (
    IMAGE_TOOL,
    AIClient,
    AIStreamError,
    ChatResult,
    ToolCall,
    _image_data_url,
    ai_client,
    is_vision_model,
)
from bot.services.ai_errors import AIRequestError, format_request_errors
from bot.services.artist_persona import with_artist_persona
from bot.services.documents import (
    DocumentParseTimeout,
    FetchedPage,
    clip_extracted,
    detect_file_type,
    extract_document_text,
    fetch_url_text,
)
from bot.services.formulas import has_table, promote_complex_inline
from bot.services.image_tools import enhance_image
from bot.services.intent import (
    VISION_FOR_GEN_PROMPT,
    detect_intent,
    generation_prompt,
)
from bot.services.markdown import split_chunks
from bot.services.mcp import (
    apply_mcp_hint,
    isolate_mcp_history,
    mcp_available,
    mcp_manager,
    mcp_write_available,
    remove_mcp_hint,
)
from bot.services.operations import stage, tracked
from bot.services.outgoing_files import apply_file_hint, files_tool, prepare_files
from bot.services.pdf_limits import PdfResourceLimit
from bot.services.pdf_ocr import ocr_pdf
from bot.services.personal_address import system_prompt_for
from bot.services.progress import waiting
from bot.services.reminders import get_timezone
from bot.services.request_intent import Intent, classify_request
from bot.services.request_scope import WEB_MARKER_RE, route
from bot.services.response_metadata import (
    PROVIDER_SEARCH_TOOL_NOTICE,
    AnswerMetadata,
    metadata_for_result,
    provider_search_may_have_run,
)
from bot.services.retrieval_answer import (
    ensure_note_lookup,
    final_answer_messages,
    is_retrieval_promise,
    retrieval_fallback,
)
from bot.services.retrieval_plan import (
    apply_combined_hint,
    complete_combined_plan,
    isolate_combined_history,
)
from bot.services.rich import (
    RICH_LIMIT,
    next_draft_id,
    send_rich,
    send_rich_draft,
    send_text_draft,
)
from bot.services.search import (
    SEARCH_TOOL,
    apply_search_hint,
    build_assistant_tool_message,
    build_tool_response,
    format_search_results,
    isolate_search_history,
    remove_search_hint,
    search_configured,
    search_web,
)
from bot.services.telegram_quotes import (
    DEFAULT_QUOTE_QUESTION,
    MAX_QUOTE_CHARS,
    has_quote,
    message_text,
    reply_message_text,
    selected_quote_text,
)
from bot.services.telegram_utils import (
    edit_formatted,
    format_timing,
    is_forwarded,
    is_reply_to_bot,
    mentions_bot,
    safe_answer,
    safe_answer_callback,
    safe_delete,
    safe_edit_text,
    send_formatted,
    strip_bot_mention,
    throttle,
    with_timing,
)
from bot.services.telegraph import needs_telegraph, notice_text, publish_answer
from bot.services.themed_responses import get_random_themed_response
from bot.services.time_context import current_time_hint
from bot.services.tool_budget import (
    CALL_LIMIT_NOTICE,
    CONTEXT_LIMIT_NOTICE,
    ToolBudget,
    clip_tool_text,
)
from bot.services.untrusted import (
    apply_untrusted_hint,
    messages_have_untrusted_content,
    wrap_untrusted,
)
from bot.services.user_service import UserService
from bot.services.youtube import (
    YouTubeError,
    describe,
    fetch_transcript,
    youtube_video_id,
)

logger = logging.getLogger(__name__)

router = Router()

MAX_MESSAGE_LENGTH = 4000  # Telegram hard limit is 4096; keep a safety margin.

DEFAULT_VISION_PROMPT = "Что изображено на этой картинке?"

DEFAULT_VOICE_PROMPT = "Ответь на то, что пользователь сказал в этом голосовом сообщении."

# Default ask when a document/link arrives without the user's own question.
DEFAULT_VIDEO_PROMPT = (
    "Сделай краткое изложение этого видео по субтитрам: основные темы, "
    "ключевые моменты (с таймкодами) и выводы."
)
DEFAULT_DOCUMENT_PROMPT = (
    "Сделай краткое изложение этого документа: основные темы, ключевые "
    "моменты и выводы."
)

DEFAULT_DOCUMENT_LINK_PROMPT = (
    "Сделай краткое изложение этого документа и приложенных страниц по "
    "ссылкам: основные темы, ключевые моменты и выводы по каждому источнику."
)

DEFAULT_LINK_PROMPT = (
    "Сделай краткое изложение этой страницы: основные темы, ключевые моменты "
    "и выводы."
)

# Добавляется к системному промпту при нажатии «попросить ответить короче»
# под оборванным лимитом ответом (callback limit:short).
CONCISE_ANSWER_HINT = (
    "Ответь сдержанно и по существу: не описывай промежуточные размышления, "
    "перебор отвергнутых вариантов и ход своих рассуждений. Сразу давай "
    "итоговый ответ, компактно, но не теряя главного содержания вопроса."
)

MSG_UNSUPPORTED_DOCUMENT = (
    "📎 <b>This file type cannot be analyzed.</b>\n\n"
    "Supported formats: <b>PDF</b>, <b>DOCX</b>, <b>XLSX</b>, <b>PPTX</b>, plain text and code "
    "(TXT, MD, CSV, JSON, PY, …).\n"
    "Scanned PDFs without a text layer are not supported — send the page "
    "as a photo for vision analysis instead.\n\n"
    "Maximum file size: {limit} MB."
)

# Shown when the selected model cannot process images.
MSG_NO_VISION = (
    "⚠️ <b>The current model does not support images.</b>\n\n"
    "Model <code>{model}</code> cannot process images. "
    "Switch to a vision-capable model with /models.\n\n"
    "<b>Vision models</b> are marked 🖼️ in the list "
    "(for example <code>qwen3.8-max</code> or <code>qwen3.8-flash</code>)."
)

MSG_ENHANCE_CHOICE = (
    "🔧 <b>How should I improve the photo?</b>\n\n"
    "🖥️ <b>Server</b> — processed locally (fast, no AI cost): upscale, "
    "denoise, sharpen, colour; the content is never altered.\n"
    "🧠 <b>Neural network</b> — the photo is re-drawn to restore lost "
    "detail; slower, may slightly change small details."
)

# Private chats only: a failed search must not look like "nothing was found".
# The model is then asked again without the search tool (see _answer_with_ai).
SEARCH_UNAVAILABLE_NOTICE = (
    "⚠️ <b>Web search is unavailable right now.</b>\n\n"
    "Answering from the model's own knowledge, without live sources. "
    "The failure has been logged."
)

# Display math still reaches the PNG renderer, so the streamed text must not
# be edited into a formatted message (that would skip formula images).
_DISPLAY_MATH_RE = re.compile(r"\$\$|\\\[")


# --- Media group (album) support -------------------------------------------

# Запись альбома живёт до конца обработки; pending не даёт обработать его,
# пока остальные фото ещё скачиваются. Байты резервируются под общим lock.
_album_images: dict[str, dict[str, Any]] = {}
_album_lock: asyncio.Lock = asyncio.Lock()
_album_total_bytes: dict[str, int] = {}  # буферы + зарезервированные payload-байты
_album_download_bytes: dict[str, int] = {}  # дополнительная копия при скачивании
_ALBUM_COLLECT_SECONDS = 1.5  # how long to wait for the next photo
_ALBUM_CLEANUP_SECONDS = 300  # discard stale album entries after 5 minutes
# Album buffers hold raw photo bytes in RAM for up to _ALBUM_CLEANUP_SECONDS
# and are collected before any per-user slot is taken, so a flood of media
# groups must not be able to exhaust memory. New albums are refused once the
# global budget is spent; reservations include downloads and active processing.
_ALBUM_MAX_CONCURRENT = 8
_ALBUM_MAX_PER_USER = 2
_ALBUM_MAX_PHOTOS = 10
_ALBUM_MAX_TOTAL_BYTES = 200 * 1024 * 1024
_ALBUM_BUDGET_NOTICE = (
    "⏳ <b>Too many albums are being processed.</b>\n\n"
    "Please wait a moment and send the photos again."
)


def _album_bytes_in_flight() -> int:
    """Байты сбора, скачивания (с возможной копией) и обработки альбомов."""
    return sum(_album_total_bytes.values()) + sum(_album_download_bytes.values())


class _AlbumSizeExceeded(ValueError):
    """Загрузка превысила предварительно зарезервированный размер."""


class _AlbumBuffer(BytesIO):
    def __init__(self, limit: int) -> None:
        super().__init__()
        self.limit = limit

    def write(self, data: bytes) -> int:
        if self.tell() + len(data) > self.limit:
            raise _AlbumSizeExceeded
        return super().write(data)


async def _album_cleanup() -> None:
    """Periodically remove stale album entries to prevent memory leaks."""
    while True:
        await asyncio.sleep(_ALBUM_CLEANUP_SECONDS)
        cutoff = time.monotonic() - _ALBUM_CLEANUP_SECONDS
        async with _album_lock:
            stale = [
                k for k, v in _album_images.items()
                if v["last"] < cutoff and not v.get("pending") and not v.get("processing")
            ]
            for key in stale:
                _album_images.pop(key, None)
                _album_total_bytes.pop(key, None)
                _album_download_bytes.pop(key, None)


def _album_key(chat_id: int, group_id: str) -> str:
    return f"{chat_id}:{group_id}"


# Пересланный пост из канала Telegram не всегда приходит одним обновлением:
# длинный текст и медиагруппа доставляются двумя сообщениями. Текст ждёт
# альбом, чтобы пост был проанализирован один раз и целиком.
_FORWARD_TEXT_MERGE_SECONDS = _ALBUM_COLLECT_SECONDS

# Пачка сообщений и картинок из личного чата — это один общий вопрос:
# сообщения копятся, пока идут, и закрываются после
# _FORWARD_TEXT_MERGE_SECONDS тишины.
_message_batches: dict[str, dict[str, Any]] = {}
_message_batch_lock: asyncio.Lock = asyncio.Lock()
_MESSAGE_BATCH_MAX_PARTS = 20
# Весь общий вопрос уходит модели одним текстом: как и rich-сообщение,
# ограничиваем его, чтобы пачка не вышла за контекст модели.
_MESSAGE_BATCH_MAX_CHARS = 32000


def _is_batchable_message(message: Message) -> bool:
    """Личное сообщение, которое объединяется с соседними в один вопрос."""
    chat = getattr(message, "chat", None)
    if getattr(chat, "type", None) != ChatType.PRIVATE:
        return False
    return getattr(message, "reply_to_message", None) is None and not has_quote(message)


def _batch_key(message: Message) -> str | None:
    """Ключ пачки: личный чат и отправитель."""
    user = getattr(message, "from_user", None)
    chat = getattr(message, "chat", None)
    user_id = getattr(user, "id", 0) or 0
    chat_id = getattr(chat, "id", None)
    if user_id <= 0 or chat_id is None:
        return None
    return f"{chat_id}:{user_id}"


def _batch_message(
    message: Message, burst_id: str, *, origin: Message | None = None
) -> Any:
    """Копия фото с общим ``media_group_id`` для сбора альбома пачки.

    ``origin`` задаёт происхождение: если в пачке есть пересланное
    сообщение, весь общий вопрос считается чужим и получает taint.
    """
    source = origin or message
    return SimpleNamespace(
        media_group_id=burst_id,
        chat=message.chat,
        from_user=message.from_user,
        caption="",
        photo=message.photo,
        bot=message.bot,
        answer=message.answer,
        message_id=getattr(message, "message_id", 0),
        message_thread_id=getattr(message, "message_thread_id", None),
        forward_origin=getattr(source, "forward_origin", None),
        forward_date=getattr(source, "forward_date", None),
        reply_to_message=None,
        external_reply=None,
        quote=None,
    )


async def _queue_message_batch(message: Message) -> bool:
    """Собрать соседние личные сообщения в одну пачку.

    Возвращает True, если сообщение принято в пачку и отвечать на него
    отдельно не нужно. Пачка закрывается после паузы
    ``_FORWARD_TEXT_MERGE_SECONDS`` и обрабатывается одним запросом: весь
    текст и все картинки вместе, как один общий вопрос.
    """
    if not _is_batchable_message(message):
        return False
    key = _batch_key(message)
    if key is None:
        return False
    async with _message_batch_lock:
        entry = _message_batches.get(key)
        if entry is None:
            entry = _message_batches[key] = {"parts": [], "task": None}
        previous = entry.get("task")
        if previous is not None and previous is not asyncio.current_task():
            previous.cancel()
        if len(entry["parts"]) < _MESSAGE_BATCH_MAX_PARTS:
            entry["parts"].append(message)
            logger.info(
                "Message batch queued: chat=%s user=%s message=%s part=%d "
                "media_group=%s",
                getattr(getattr(message, "chat", None), "id", None),
                getattr(getattr(message, "from_user", None), "id", 0),
                getattr(message, "message_id", 0),
                len(entry["parts"]),
                getattr(message, "media_group_id", None),
            )
        else:
            logger.warning(
                "Message batch %s exceeded %d messages; extra one skipped",
                key,
                _MESSAGE_BATCH_MAX_PARTS,
            )
        entry["task"] = asyncio.create_task(_flush_message_batch(key))
    return True


async def _flush_message_batch(key: str) -> None:
    """Закрыть пачку после паузы и обработать её одним запросом."""
    try:
        await asyncio.sleep(_FORWARD_TEXT_MERGE_SECONDS)
        async with _message_batch_lock:
            entry = _message_batches.get(key)
            if entry is None or entry.get("task") is not asyncio.current_task():
                return
            _message_batches.pop(key, None)
            parts = list(entry.get("parts", []))
        if parts:
            await _process_message_batch(parts)
    except asyncio.CancelledError:
        return
    except Exception:  # фоновая пачка не должна падать молча
        logger.exception("Message batch processing failed")


async def _process_message_batch(parts: list[Message]) -> None:
    """Ответить на пачку сообщений один раз, как на один общий вопрос."""
    texts: list[str] = []
    photos: list[Message] = []
    for part in parts:
        if getattr(part, "photo", None):
            photos.append(part)
        text = message_text(part).strip()
        if text:
            texts.append(text)

    # Чужой текст в пачке делает весь общий вопрос недоверенным, даже если
    # остальные сообщения написал сам пользователь.
    taint_source = next((part for part in parts if is_forwarded(part)), None)
    merged_text = "\n\n".join(texts)
    if len(merged_text) > _MESSAGE_BATCH_MAX_CHARS:
        merged_text = merged_text[:_MESSAGE_BATCH_MAX_CHARS] + "…"

    if not photos:
        if texts:
            logger.info(
                "Message batch text: messages=%d text_chars=%d untrusted=%s",
                len(parts),
                len(merged_text),
                taint_source is not None,
            )
            await handle_text(taint_source or parts[0], merged_text=merged_text)
        return

    anchor = photos[0]
    sender_id = getattr(getattr(anchor, "from_user", None), "id", 0) or 0
    allowed, denial = await _album_access_allowed(sender_id)
    if not allowed:
        if denial:
            await safe_answer(anchor, denial)
        return

    burst_id = f"batch-{time.monotonic_ns()}"
    key = _album_key(anchor.chat.id, burst_id)
    logger.info(
        "Message batch album: chat=%s user=%s photos=%d text_parts=%d "
        "untrusted=%s",
        anchor.chat.id,
        sender_id,
        len(photos),
        len(texts),
        taint_source is not None,
    )
    async with _album_lock:
        _album_images[key] = {
            "images": [],
            "message": _batch_message(anchor, burst_id, origin=taint_source),
            "last": time.monotonic(),
            "user_id": sender_id,
            "pending": 0,
            # Весь текст пачки идёт в один запрос вместе со всеми фото.
            "extra_text": [merged_text] if merged_text else [],
            "merged_text": True,
        }
        _album_total_bytes[key] = 0
    try:
        await asyncio.gather(
            *(
                _handle_album_photo(
                    _batch_message(part, burst_id, origin=taint_source)
                )
                for part in photos
            )
        )
    finally:
        async with _album_lock:
            _album_images.pop(key, None)
            _album_total_bytes.pop(key, None)
            _album_download_bytes.pop(key, None)


def _is_forwarded_post(message: Message) -> bool:
    """Пересланный пост канала: его текст и медиа могли прийти раздельно."""
    if not is_forwarded(message):
        return False
    origin = getattr(message, "forward_origin", None)
    kind = getattr(origin, "type", None)
    if kind is None:
        # Старые объекты Bot API и SimpleNamespace в тестах не знают ``type``:
        # sender_chat уже означает публикацию канала/группы.
        kind = "channel" if getattr(origin, "sender_chat", None) is not None else None
    return kind == "channel"


async def _forward_album_key(message: Message) -> str | None:
    """Ключ собираемого пересланного альбома этого отправителя в этом чате."""
    sender = getattr(message, "from_user", None)
    chat = getattr(message, "chat", None)
    sender_id = getattr(sender, "id", 0) or 0
    chat_id = getattr(chat, "id", None)
    if sender_id <= 0 or chat_id is None:
        return None
    prefix = f"{chat_id}:"
    async with _album_lock:
        for key, entry in _album_images.items():
            if not key.startswith(prefix):
                continue
            if entry.get("user_id") != sender_id:
                continue
            if entry.get("denied") or entry.get("processing"):
                continue
            if not entry.get("channel_post"):
                continue
            return key
    return None


async def _attach_forward_text(message: Message, text: str) -> bool:
    """Дописать текст к собираемому альбому того же пересланного поста."""
    key = await _forward_album_key(message)
    if key is None:
        return False
    async with _album_lock:
        entry = _album_images.get(key)
        if entry is None or entry.get("denied") or entry.get("processing"):
            return False
        # Альбом без единого скачанного фото уже не будет обработан; текст
        # лучше ответить отдельно, чем потерять.
        if not entry.get("images") and not entry.get("pending"):
            return False
        entry.setdefault("extra_text", []).append(text)
        return True


async def _absorb_forwarded_post_text(message: Message, text: str) -> bool:
    """Слить отдельно пришедший текст пересланного поста с его альбомом.

    Telegram иногда доставляет пересланный пост как два сообщения: текст и
    медиагруппу. Текст коротко ждёт альбом (альбом собирается столько же) и,
    если тот появился, уходит в один анализ вместе с картинками. Возвращает
    True, когда отдельного текстового ответа быть не должно.
    """
    if await _attach_forward_text(message, text):
        return True
    await asyncio.sleep(_FORWARD_TEXT_MERGE_SECONDS)
    return await _attach_forward_text(message, text)


async def _album_access_allowed(user_id: int) -> tuple[bool, str | None]:
    """Check authorization before an album photo is downloaded.

    Album collection runs before ``_process_album`` consumes quota, so without
    this gate a blocked/denied user could make the bot download up to ten
    photos per media group. Guests are allowed only after they have a real
    user row (otherwise the free-trial counter cannot be charged).
    """
    if user_id <= 0:
        return False, None
    session = async_session_factory()
    try:
        service = UserService(session)
        access = await check_access(service, user_id, consume=False)
        if not access.allowed:
            return False, access.message
        if access.role == "guest":
            row = await service.user_repo.get_user(user_id)
            if row is None:
                return False, access.message
        return True, None
    finally:
        await session.close()


# --- Addressing helpers ----------------------------------------------------


def _is_private(message: Message) -> bool:
    return message.chat.type == ChatType.PRIVATE


def _is_addressed(message: Message) -> bool:
    """Return True if the bot should react to this message.

    In private chats every message is addressed to the bot. In groups the bot
    reacts only when it is mentioned (``@username``), when the message is a
    reply to the bot, or when it starts with a command.
    """
    if _is_private(message):
        return True
    if is_reply_to_bot(message):
        return True
    own_text = message.text or message.caption or ""
    if not own_text.strip():
        own_text = ""
    text = message_text(message)
    if mentions_bot(text):
        return True
    return (
        not bool(getattr(message, "rich_message", None))
        and own_text.lstrip().startswith("/")
    )


# --- Quoted / forwarded context ---------------------------------------------

# A quoted message is included in the AI request verbatim; keep it bounded so
# one huge forward cannot crowd out the conversation history.
_MAX_QUOTED_CHARS = MAX_QUOTE_CHARS
_MAX_DISPLAY_NAME_CHARS = 64
# Имена Telegram вводит пользователь и они вставляются в текст запроса вне
# untrusted-рамки: переносы строк и угловые скобки могли бы ломать её разметку.
_UNSAFE_DISPLAY_NAME_CHARS = re.compile(
    r"[\x00-\x1f\x7f\u2028\u2029\u200b-\u200f\u202a-\u202e\u2066-\u2069<>\[\]]"
)


def _safe_display_name(value: str | None, fallback: str) -> str:
    """Sanitise a Telegram display name before it enters the model prompt."""
    name = _UNSAFE_DISPLAY_NAME_CHARS.sub("", value or "")
    name = re.sub(r"\s+", " ", name).strip()
    if not name:
        return fallback
    return name[:_MAX_DISPLAY_NAME_CHARS].rstrip() or fallback


def _sender_name(message: Message) -> str:
    """Human-readable sender of a message (for quoted/forwarded context)."""
    sender_chat = getattr(message, "sender_chat", None)
    if sender_chat is not None:
        return _safe_display_name(getattr(sender_chat, "title", None), "channel")
    user = getattr(message, "from_user", None)
    if user is None:
        return "unknown"
    return _safe_display_name(
        getattr(user, "first_name", None) or getattr(user, "username", None),
        "user",
    )


def _describe_quoted(
    reply: Message | None,
    *,
    include_bot: bool = False,
    text_only: bool = False,
) -> str | None:
    """Render the replied-to message as a context block for the AI.

    Returns None when there is nothing worth quoting: no reply at all, a
    reply to a photo (the vision pipeline attaches the image itself) or, by
    default, a reply to the bot's own answer (already part of the user's
    history). ``include_bot`` is used for explicit follow-ups, where even the
    bot's answer may be missing from another participant's history.
    ``text_only`` skips media placeholders for callers that handle attachments
    themselves.
    """
    if reply is None or getattr(reply, "photo", None):
        return None
    bot_id = get_bot_id()
    author = getattr(reply, "from_user", None)
    if (
        not include_bot
        and bot_id != 0
        and author is not None
        and getattr(author, "id", None) == bot_id
    ):
        return None

    parts: list[str] = []
    text = reply_message_text(reply)
    if text_only and not text:
        return None
    if text:
        parts.append(text)
    if not text_only and getattr(reply, "voice", None) is not None:
        parts.append("[Voice message]")
    if not text_only and getattr(reply, "video", None) is not None:
        parts.append("[Video]")
    if not text_only and getattr(reply, "animation", None) is not None:
        parts.append("[Animation]")
    if not text_only and getattr(reply, "document", None) is not None:
        file_name = getattr(reply.document, "file_name", None) or "file"
        parts.append(f"[Document: {file_name}]")
    if not text_only and getattr(reply, "sticker", None) is not None:
        emoji = getattr(reply.sticker, "emoji", None) or ""
        parts.append(f"[Sticker{' ' + emoji if emoji else ''}]")
    if not parts:
        return None

    body = "\n".join(parts)
    if len(body) > _MAX_QUOTED_CHARS:
        body = body[:_MAX_QUOTED_CHARS] + "…"
    # The quoted text was written by somebody else: frame it as data.
    return f"[Quoted message from {_sender_name(reply)}]\n{wrap_untrusted('quoted', body)}"


def _describe_reply_context(message: Message, *, text_only: bool = False) -> str | None:
    """Выбранная цитата важнее целого reply, в том числе ответа самого бота."""
    reply = getattr(message, "reply_to_message", None)
    if has_quote(message):
        body = selected_quote_text(message) or "[Selected quote text is unavailable]"
        source = _sender_name(reply) if reply is not None else "another message"
        return f"[Selected quote from {source}]\n{wrap_untrusted('quoted', body)}"
    if reply is not None:
        return _describe_quoted(reply, include_bot=True, text_only=text_only)
    if getattr(message, "external_reply", None) is not None:
        # Bot API не возвращает текст external_reply и не позволяет загрузить
        # произвольное сообщение по id. Не читаем чужие чаты и не выдумываем текст.
        return wrap_untrusted(
            "quoted",
            "[Replied-to message is from another chat or topic; its text is "
            "unavailable. Ask the user to select or paste a quote.]",
        )
    return None


def _forward_source_name(message: Message) -> str | None:
    """Where a forwarded message came from, when Telegram tells us."""
    origin = getattr(message, "forward_origin", None)
    if origin is None:
        return None
    sender = getattr(origin, "sender_user", None)
    if sender is not None:
        return _safe_display_name(
            getattr(sender, "first_name", None) or getattr(sender, "username", None),
            "user",
        )
    chat = getattr(origin, "sender_chat", None) or getattr(origin, "chat", None)
    if chat is not None:
        return _safe_display_name(getattr(chat, "title", None), "chat")
    return None


def _with_quoted_context(
    message: Message, text: str, *, with_forward: bool = True
) -> str:
    """Prepend quoted-reply and forwarding provenance to the question.

    The combined text is what the AI sees and what is stored in history, so
    follow-up questions keep working after the original leaves the window.
    Both the quoted body and a forwarded message are third-party content and
    are wrapped as untrusted (see ``bot/services/untrusted.py``).
    ``with_forward=False`` is used by document requests whose body is already
    framed as untrusted, to avoid wrapping that frame a second time.
    """
    quoted = _describe_reply_context(message)
    if quoted:
        text = f"{quoted}\n\n---\n\n{text}"
    if with_forward and is_forwarded(message):
        source = _forward_source_name(message)
        label = (
            f"[Forwarded message from {source}]" if source else "[Forwarded message]"
        )
        text = f"{label}\n{wrap_untrusted('forward', text)}"
    return text


def _photo_provenance(
    message: Message, photo_from: Message | None, *, user_id: int
) -> str | None:
    """Label a photo that was authored by somebody else, otherwise ``None``.

    The image counts as third-party when the message carrying it is forwarded
    or when it is a replied-to photo written by another participant. The
    requester's own earlier photo stays trusted, exactly like their own text.
    """
    source = message if photo_from is None else photo_from
    if is_forwarded(source):
        name = _forward_source_name(source)
        return f"[Forwarded image from {name}]" if name else "[Forwarded image]"
    author = getattr(source, "from_user", None)
    if photo_from is not None and author is not None and author.id != user_id:
        return f"[Image from {_sender_name(source)}]"
    return None


def _with_photo_provenance(
    label: str | None, body: str, *, body_is_untrusted: bool = True
) -> str:
    """History record for an image request, keeping its taint for later turns.

    A forwarded or quoted image is wrapped in ``<untrusted_content>`` exactly
    like forwarded text. The marker survives in the stored history, so the next
    question still trips the taint gate (MCP withheld, untrusted system hint
    added) instead of trusting instructions recognised from somebody else's
    picture.

    When only the image is foreign and the text is the requester's own question
    (a reply to somebody else's photo), the question stays outside the frame and
    the image gets an explicit untrusted placeholder.
    """
    if label is None:
        # Пересланная подпись вокруг собственного фото: метки происхождения
        # нет, но текст всё равно чужой и должен сохранить taint в истории.
        return wrap_untrusted("photo", body) if body_is_untrusted else body
    if body_is_untrusted:
        return f"{label}\n{wrap_untrusted('photo', body)}"
    return f"{label}\n{body}\n{wrap_untrusted('photo', '[image contents]')}"


# --- Document & link analysis -------------------------------------------------

# URLs inside a text message; trailing punctuation is stripped by _clean_url.
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_MAX_LINKS_PER_MESSAGE = 2
# A message with more non-URL text than this is a discussion that merely
# contains links, not a "read this" request — fetch nothing, pollute nothing.
_LINK_REMAINDER_LIMIT = 300
# Crawl: pages fetched concurrently, and the smallest text chunk worth adding.
_CRAWL_BATCH = 5
_CRAWL_MIN_CHUNK = 300


def _clean_url(candidate: str) -> str:
    """Strip sentence punctuation from a URL match, keeping balanced brackets.

    ``https://example.com/a_(b).`` → ``https://example.com/a_(b)``: a closing
    bracket is only removed when it has no opening partner inside the URL.
    """
    openers = {")": "(", "]": "[", "}": "{"}
    cleaned = candidate
    while cleaned:
        last = cleaned[-1]
        if last in ".,;:!?\"'":
            drop = True
        elif last in openers:
            drop = cleaned.count(openers[last]) < cleaned.count(last)
        else:
            drop = False
        if not drop:
            break
        cleaned = cleaned[:-1]
    return cleaned


def _compose_document_context(
    name: str,
    text: str,
    question: str,
    link_blocks: list[str] | None = None,
) -> str:
    """The AI request for an uploaded document: content plus the user's ask.

    The extracted document body is third-party content, so it is wrapped in
    untrusted-content tags (see ``bot/services/untrusted.py``): a malicious
    PDF must not be able to inject instructions into the conversation.
    ``link_blocks`` are pages fetched from links in the caption; they travel
    with the document so both are analyzed together.
    """
    default = DEFAULT_DOCUMENT_LINK_PROMPT if link_blocks else DEFAULT_DOCUMENT_PROMPT
    request = question.strip() or default
    document = wrap_untrusted("document", f"[Document: {name}]\n\n{text}")
    parts = [document, *(link_blocks or [])]
    return "\n\n".join(parts) + f"\n\n---\n\nUser request: {request}"


def _find_urls(text: str) -> list[str]:
    """Distinct cleaned URLs of ``text`` in order of appearance."""
    urls: list[str] = []
    for candidate in _URL_RE.findall(text):
        cleaned = _clean_url(candidate)
        if cleaned and cleaned not in urls:
            urls.append(cleaned)
    return urls


@stage("Reading links")
async def read_links(
    text: str,
    notify: Any = None,
    *,
    require_short: bool = True,
    notes: list[str] | None = None,
) -> tuple[list[str], str, int]:
    """Fetch the pages linked in ``text``: ``(blocks, remainder, videos)``.

    ``blocks`` are untrusted-wrapped page bodies (YouTube links give
    transcripts); ``remainder`` is the text without the URLs, i.e. the user's
    own question. Links found on a page are followed breadth-first up to
    ``LINK_CRAWL_DEPTH`` levels; the crawl is bounded by a total text budget
    (``LINK_CRAWL_MAX_CHARS``) and a fetch cap, and stops with a note when a
    limit is reached. ``notify`` is an optional ``async (str)`` for progress
    notes; the final crawl note is also appended to ``notes`` (for callers
    that cannot send several messages). With ``require_short`` a message that
    is mostly prose yields nothing: it merely mentions links.
    """
    urls = _find_urls(text)
    remainder = _URL_RE.sub(" ", text).strip()
    if not urls or (require_short and len(remainder) > _LINK_REMAINDER_LIMIT):
        return [], remainder, 0
    urls = urls[:_MAX_LINKS_PER_MESSAGE]

    async def say(note: str) -> None:
        if notify is not None:
            await notify(note)

    listed = "\n".join(f"<code>{html.escape(u[:120])}</code>" for u in urls)
    await say(f"🔗 <b>Reading {len(urls)} link(s)…</b>\n{listed}")

    blocks: list[str] = []
    videos = 0
    seen = set(urls)
    max_depth = config.link_crawl_depth
    # Crawl state shared by all links of the message.
    budget = config.link_crawl_max_chars
    fetches = 0
    read = 0
    found = 0
    limited = False

    def discover(parent: FetchedPage) -> list[tuple[str, str]]:
        nonlocal found
        fresh = [
            (link, parent.url) for link in parent.links
            if link not in seen and youtube_video_id(link) is None
        ]
        seen.update(link for link, _ in fresh)
        found += len(fresh)
        return fresh

    for url in urls:
        video_id = youtube_video_id(url) if config.enable_youtube else None
        if video_id is not None:
            try:
                transcript = await fetch_transcript(video_id)
            except YouTubeError as exc:
                await say(f"⚠️ <b>YouTube:</b> {html.escape(str(exc))}")
                continue
            videos += 1
            blocks.append(
                wrap_untrusted("web", f"{describe(transcript)}\n\n{transcript.text}")
            )
            continue
        page = await fetch_url_text(url, with_links=max_depth > 0)
        if page is None:
            continue
        header = f"[Web page: {page.url}]"
        if page.title:
            header += f"\nTitle: {page.title}"
        blocks.append(wrap_untrusted("web", f"{header}\n\n{page.text}"))

        frontier = discover(page) if max_depth > 0 and not limited else []
        for depth in range(1, max_depth + 1):
            if not frontier or limited:
                break
            deeper: list[tuple[str, str]] = []
            for start in range(0, len(frontier), _CRAWL_BATCH):
                batch = frontier[start:start + _CRAWL_BATCH]
                if fetches + len(batch) > config.link_crawl_max_fetches:
                    limited = True
                    break
                fetches += len(batch)
                pages = await asyncio.gather(
                    *(
                        fetch_url_text(link, with_links=depth < max_depth)
                        for link, _ in batch
                    ),
                    return_exceptions=True,
                )
                for (_, parent_url), child in zip(batch, pages, strict=True):
                    if not isinstance(child, FetchedPage):
                        continue
                    if budget < _CRAWL_MIN_CHUNK:
                        limited = True
                        break
                    body = child.text[:budget]
                    budget -= len(body)
                    read += 1
                    sub_header = f"[Linked page: {child.url}]\n(found on {parent_url})"
                    if child.title:
                        sub_header += f"\nTitle: {child.title}"
                    blocks.append(wrap_untrusted("web", f"{sub_header}\n\n{body}"))
                    if depth < max_depth:
                        deeper.extend(discover(child))
                if limited:
                    break
            frontier = deeper
        if limited:
            break
    if limited:
        note = (
            f"ℹ️ Прочитано {read} страниц из {found}, дальше уперся в лимит "
            f"({config.link_crawl_max_chars // 1000} тыс. символов на обход)."
        )
        await say(note)
        if notes is not None:
            notes.append(note)
    elif read:
        await say(f"🔗 Also read <b>{read}</b> page(s) linked from there.")
    return blocks, remainder, videos


async def _expand_links_with_content(message: Message, text: str) -> str:
    """Replace a URL-centric message with the fetched page content.

    Returns ``text`` unchanged when there is nothing worth fetching, the
    message is mostly prose, or every fetch failed — the model still answers,
    just without the page body. Fetching happens after the access check, so
    only authorized users can make the server issue HTTP requests.

    Page bodies are wrapped as untrusted content: a page that tries to steer
    the model ("ignore your rules…") must stay data.
    """
    async def notify(note: str) -> None:
        await safe_answer(message, note)

    blocks, remainder, videos = await read_links(text, notify)
    if not blocks:
        if _find_urls(text) and len(remainder) <= _LINK_REMAINDER_LIMIT:
            await safe_answer(
                message,
                "⚠️ <b>Could not read the linked page(s)</b> — answering without them.",
            )
        return text

    request = remainder or (
        DEFAULT_VIDEO_PROMPT if videos == len(blocks) else DEFAULT_LINK_PROMPT
    )
    return "\n\n".join(blocks) + f"\n\n---\n\nUser request: {request}"


# --- "Ask another model" registry ------------------------------------------

# Last user question per private chat, kept in memory on purpose: after a bot
# restart the button simply asks the user to repeat the question.
_last_questions: dict[int, str] = {}
_LAST_QUESTIONS_CAP = 500

# Сколько раз подряд пользователь жал кнопку «поднять лимит» для одного и того
# же вопроса: каждый нажим добавляет 50% от обычного лимита (см.
# ``_next_raise_limit``). Новый вопрос сбрасывает лестницу.
_limit_raises: dict[int, dict[str, Any]] = {}
# На сколько обычного лимита увеличивается потолок за одно нажатие кнопки.
_LIMIT_RAISE_STEP = 0.5


def _remember_question(chat_id: int, text: str) -> None:
    if not text:
        return
    _last_questions.pop(chat_id, None)
    _last_questions[chat_id] = text
    while len(_last_questions) > _LAST_QUESTIONS_CAP:
        _last_questions.pop(next(iter(_last_questions)))


def _next_raise_limit(chat_id: int, question: str, usual: int) -> int:
    """Вернуть max_tokens для очередного нажатия «поднять лимит».

    Первое нажатие даёт 150% обычного лимита, каждое следующее добавляет ещё
    50% (200%, 250%…), пока вопрос не сменится. Дешёвая защита от разрастания:
    лестница не переживает рестарт и ограничена памятью словаря.
    """
    entry = _limit_raises.get(chat_id)
    count = entry["count"] + 1 if entry and entry["question"] == question else 1
    _limit_raises[chat_id] = {"question": question, "count": count}
    while len(_limit_raises) > _LAST_QUESTIONS_CAP:
        _limit_raises.pop(next(iter(_limit_raises)))
    return max(1, int(usual * (1 + _LIMIT_RAISE_STEP * count)))


# --- Download buttons for sent files ----------------------------------------

# file_id файлов последнего ответа по чату: кнопка «⬇️ имя» переотправляет
# файл без повторной генерации. Байты не хранятся; Telegram держит file_id
# достаточно долго, но запись всё равно живёт ограниченное время.
_pending_files: dict[int, dict[str, Any]] = {}
_PENDING_FILES_TTL_SECONDS = 24 * 3600
_PENDING_FILES_CAP = 500
# Номер пачки: старые кнопки не должны переотправлять файл из нового ответа.
_files_batch_counter = 0


def _remember_files(chat_id: int, files: list[tuple[str, str]]) -> int:
    """Запомнить пары (имя, file_id) и вернуть токен новой пачки."""
    global _files_batch_counter
    _files_batch_counter += 1
    token = _files_batch_counter
    now = time.monotonic()
    _pending_files.pop(chat_id, None)
    _pending_files[chat_id] = {
        "token": token,
        "files": list(files),
        "expires": now + _PENDING_FILES_TTL_SECONDS,
    }
    for cid in [c for c, item in _pending_files.items() if item["expires"] < now]:
        _pending_files.pop(cid, None)
    while len(_pending_files) > _PENDING_FILES_CAP:
        _pending_files.pop(next(iter(_pending_files)))
    return token


# --- Edited-message notices -------------------------------------------------

# Editing is free and repeatable, so the "message edited" notice is limited to
# one per chat per cooldown: without it a user editing a message in a loop
# would make the bot answer once per second indefinitely.
_edit_notice_last: dict[int, float] = {}
_EDIT_NOTICE_COOLDOWN = 30.0
_EDIT_NOTICE_CAP = 500


def _edit_notice_allowed(chat_id: int) -> bool:
    """Return True (and record the time) when an edit notice may be sent."""
    now = time.monotonic()
    last = _edit_notice_last.get(chat_id, 0.0)
    if now - last < _EDIT_NOTICE_COOLDOWN:
        return False
    _edit_notice_last.pop(chat_id, None)
    _edit_notice_last[chat_id] = now
    while len(_edit_notice_last) > _EDIT_NOTICE_CAP:
        _edit_notice_last.pop(next(iter(_edit_notice_last)))
    return True


# --- Pending "server or neural?" enhance choices ----------------------------

# Telegram user id -> clarify-question context (photo file ids, caption,
# operations). Bytes are not cached: the stored ``file_id`` values are
# re-downloaded when the user presses a button, which works long after the
# original upload. One active question per user — a newer photo replaces it.
_pending_enhance: dict[int, dict[str, Any]] = {}
_PENDING_ENHANCE_TTL_SECONDS = 600


def _remember_pending_enhance(
    user_id: int,
    file_ids: list[str],
    caption: str,
    operations: list[str],
    *,
    origin: str | None = None,
    caption_tainted: bool = False,
) -> None:
    now = time.monotonic()
    _pending_enhance[user_id] = {
        "file_ids": file_ids,
        "caption": caption,
        "operations": operations,
        "origin": origin,
        "caption_tainted": caption_tainted,
        "expires": now + _PENDING_ENHANCE_TTL_SECONDS,
    }
    # Opportunistic cleanup of everything that has gone stale.
    for uid in [u for u, item in _pending_enhance.items() if item["expires"] < now]:
        _pending_enhance.pop(uid, None)


def _pop_pending_enhance(user_id: int) -> dict[str, Any] | None:
    entry = _pending_enhance.pop(user_id, None)
    if entry is None or entry["expires"] < time.monotonic():
        return None
    return entry


def forget_chat_state(chat_id: int, user_id: int) -> None:
    """Drop in-memory conversation state for `/clear`.

    History lives in the database, but the "ask another model" question and
    the pending photo-enhance choice live in process memory; clearing only the
    database would leave them reusable after the user asked for a fresh start.
    """
    _last_questions.pop(chat_id, None)
    _pending_enhance.pop(user_id, None)
    from bot.handlers.brain import clear_pending

    clear_pending(user_id)


def _retry_markup(
    message: Message, export_id: int | None = None, *, limit_hit: bool = False
) -> Any:
    """Inline keyboard under an answer: 📄/📝 export + re-ask (private only).

    ``export_id`` is the database id of the saved assistant message; the
    export buttons embed it in their callback data so the handler can reload
    the exact answer with an owner check. ``limit_hit`` adds the token-limit
    row (the answer ended with ``finish_reason == "length"``).
    """
    if not _is_private(message):
        return None
    return get_answer_keyboard(
        export_id=export_id if config.enable_export else None,
        ask_other=config.enable_ask_other_model,
        remember_id=(
            export_id if message.from_user is not None
            and mcp_write_available(message.from_user.id) else None
        ),
        limit_hit=limit_hit,
    )


# --- Sending helpers -------------------------------------------------------


async def send_long_message(message: Message, text: str, *, reply_markup: Any = None) -> bool:
    """Send an AI answer rendered from Markdown, splitting long replies.

    Formatting falls back automatically (MarkdownV2 → HTML → plain text) and
    rate limits are retried, so a reply is not lost because Telegram rejected
    the entities. Returns False only if nothing at all could be delivered.
    """
    delivered = await send_formatted(
        message, text, limit=MAX_MESSAGE_LENGTH, reply_markup=reply_markup
    )
    if delivered:
        return True

    logger.error("Answer was not delivered to chat %s; trying a bare fallback", message.chat.id)
    fallback = text.strip()[:MAX_MESSAGE_LENGTH] if text else ""
    if fallback and await safe_answer(
        message, fallback + ("\n…" if len(text.strip()) > MAX_MESSAGE_LENGTH else ""),
        parse_mode=None,
    ):
        return True
    await safe_answer(
        message,
        "⚠️ <b>The answer could not be delivered</b> — Telegram rejected the "
        "message. Please try again in a moment.",
    )
    return False


async def _send_image_by_url(message: Message, url: str, caption: str) -> bool:
    """Send the generated image by URL when its bytes could not be downloaded.

    A presigned URL that this server may not fetch (403, expired signature,
    geo/network restriction) can still be reachable for Telegram's servers. If
    attaching fails too, the link itself is sent — it stays valid for ~24 hours.
    """
    try:
        await message.answer_photo(url, caption=caption)
        logger.info("Image delivered by URL (Telegram fetched it)")
        return True
    except TelegramAPIError as exc:
        logger.warning("Sending the image by URL failed: %s", exc)

    try:
        await message.answer(
            "🎨 <b>The image was generated, but I could not attach it.</b>\n\n"
            f'<a href="{html.escape(url, quote=True)}">Open the image</a> '
            "(the link is valid for about 24 hours)."
        )
        return True
    except TelegramAPIError as exc:
        logger.warning("Sending the image link failed: %s", exc)
        return False


async def _safe_answer_photo(message: Message, photo: Any, caption: str) -> bool:
    """Send a photo, retrying on a rate limit. Never raises."""
    for attempt in range(3):
        try:
            await message.answer_photo(photo, caption=caption)
            return True
        except TelegramRetryAfter as exc:
            if attempt >= 2:
                logger.error("Rate limit persists; the photo was not sent")
                break
            await asyncio.sleep(float(exc.retry_after) + 0.1)
        except TelegramAPIError as exc:
            logger.error("Sending the photo failed: %s", exc)
            break
    await safe_answer(
        message, "⚠️ <b>The image could not be sent.</b> Please try again in a moment."
    )
    return False


@stage("Generating image")
async def generate_and_send_image(
    message: Message,
    prompt: str,
    *,
    service: UserService | None = None,
    user_id: int | None = None,
    model: str | None = None,
    persona: str | None = None,
) -> bool:
    """Generate an image from ``prompt`` and send it. Returns True on success.

    ``persona`` — выбранная пользователем личность (системный промпт). Она
    уходит в модель генерации как личность художника, но подпись и запись в
    историю сохраняют исходную формулировку пользователя.
    """
    await message.bot.send_chat_action(
        chat_id=message.chat.id, action=ChatAction.UPLOAD_PHOTO
    )
    artist_prompt = with_artist_persona(prompt, persona)
    # Image synthesis is slow: show a live "waiting" notice after the delay.
    async with waiting(message):
        result = await ai_client.generate_image_result(artist_prompt)
    image, image_url = result.data, result.url

    caption = f"🎨 <i>{html.escape(prompt[:900])}</i>"
    footer = format_timing(result.elapsed, model=config.image_model)
    if footer:
        caption = f"{caption}\n\n{html.escape(footer)}"

    if image is not None:
        if not await _safe_answer_photo(
            message, BufferedInputFile(image, filename="generated.png"), caption
        ):
            return False
    elif image_url and await _send_image_by_url(message, image_url, caption):
        logger.warning(
            "Image was sent without downloading it: %s", image_url.split("?", 1)[0]
        )
    else:
        await safe_answer(
            message,
            "❌ <b>Could not generate the image.</b>\n\n"
            "The prompt may have been rejected by moderation, or the image "
            "service / model is unavailable for your account.",
        )
        return False

    if service is not None and user_id is not None:
        await service.add_message(
            chat_id=message.chat.id,
            user_id=user_id,
            role="assistant",
            content=f"[Generated image] {prompt}",
            model=model,
        )
    return True


async def _answer_document_with_retry(
    message: Message, document: Any, *, label: str = "document"
) -> Message | None:
    """Отправить документ, пережив rate limit. None — не отправлен.

    ``label`` — безопасное имя для лога (имя файла или file_id, если имени
    нет). Две попытки: на 429 ждём ``retry_after``, прочие ошибки Telegram
    только логируются (файл не должен ронять ответ). Возвращённое сообщение
    нужно вызывающему: из него берётся file_id и на нём рисуется клавиатура.
    """
    for attempt in range(2):
        try:
            await throttle.wait(message.chat.id)
            return await message.answer_document(document)
        except TelegramRetryAfter as exc:
            if attempt >= 1:
                break
            await asyncio.sleep(float(exc.retry_after) + 0.1)
        except TelegramAPIError as exc:
            logger.error("Sending the file %s failed: %s", label, exc)
            break
    return None


async def send_reply_files(
    message: Message,
    arguments: dict[str, Any],
    *,
    service: UserService | None = None,
    user_id: int | None = None,
    model: str | None = None,
) -> bool:
    """Send the files requested via the ``send_files`` tool. True if any sent.

    Only allowlisted text formats pass validation (see ``outgoing_files``).
    Files beyond ``REPLY_FILES_MAX`` are dropped and the user is told so.
    The last sent document gets download buttons for every delivered file.
    """
    prepared = prepare_files(arguments)
    if not prepared.files:
        await safe_answer(
            message,
            "❌ <b>Could not prepare the file.</b>\n\n"
            "Only plain-text formats are supported (txt, md, json, xml, csv, "
            "yaml, …); executables, scripts and HTML are never sent.",
        )
        return False

    await message.bot.send_chat_action(
        chat_id=message.chat.id, action=ChatAction.UPLOAD_DOCUMENT
    )
    sent_names: list[str] = []
    buttons: list[tuple[str, str]] = []
    last_sent: Message | None = None
    for filename, data in prepared.files:
        sent_message = await _answer_document_with_retry(
            message, BufferedInputFile(data, filename=filename), label=filename
        )
        if sent_message is None:
            continue
        sent_names.append(filename)
        file_id = getattr(getattr(sent_message, "document", None), "file_id", None)
        if file_id:
            buttons.append((filename, file_id))
            last_sent = sent_message

    if buttons and last_sent is not None:
        token = _remember_files(message.chat.id, buttons)
        try:
            await last_sent.edit_reply_markup(
                reply_markup=get_files_keyboard(buttons, token)
            )
        except TelegramAPIError as exc:
            logger.warning("Adding the file download keyboard failed: %s", exc)

    notes: list[str] = []
    if prepared.over_limit:
        notes.append(
            f"⚠️ <b>File limit exceeded:</b> at most {config.reply_files_max} "
            f"files per reply. Sent {len(sent_names)}, skipped "
            f"{prepared.over_limit}."
        )
    if len(sent_names) < len(prepared.files):
        notes.append(
            f"⚠️ {len(prepared.files) - len(sent_names)} file(s) could not be sent."
        )
    if prepared.rejected:
        skipped = ", ".join(html.escape(name or "?") for name, _ in prepared.rejected)
        notes.append(f"⚠️ Skipped (unsupported or invalid): {skipped}")
    if notes:
        await safe_answer(message, "\n".join(notes))

    if sent_names and service is not None and user_id is not None:
        await service.add_message(
            chat_id=message.chat.id,
            user_id=user_id,
            role="assistant",
            content="[Sent files] " + ", ".join(sent_names),
            model=model,
        )
    return bool(sent_names)


# --- Access helpers --------------------------------------------------------


async def _open_registered_user(user: User) -> UserService:
    """Register ``user`` and return a service bound to an open session."""
    session = async_session_factory()
    service = UserService(session)
    try:
        await service.register_user(
            telegram_id=user.id,
            username=user.username,
            first_name=user.first_name,
            last_name=user.last_name,
        )
    except Exception:
        await session.close()
        raise
    return service


async def _open_registered(message: Message) -> UserService | None:
    """Register the sender and return a service bound to an open session."""
    user = message.from_user
    if user is None:
        return None
    return await _open_registered_user(user)


async def _consume_access(message: Message, service: UserService) -> AccessResult | None:
    """Run the access check, replying with the reason when denied."""
    user = message.from_user
    if user is None:
        return None
    result = await check_access(service, user.id)
    if not result.allowed:
        await message.answer(result.message or get_random_themed_response())
        return None
    return result


# --- Streaming presentation ------------------------------------------------


class _StreamPrinter:
    """Shows streamed answer chunks live.

    In private chats with rich messages the preview is an ephemeral *rich
    draft* (``sendRichMessageDraft``): Telegram animates the partial Markdown
    itself and the draft vanishes once the final message is sent. Everywhere
    else the older behaviour stays: one placeholder message edited as plain
    text at a throttled pace, replaced by the rendered answer in the end.
    """

    def __init__(self, message: Message, notifier: Any = None) -> None:
        self.origin = message
        self.message: Message | None = None
        self._notifier = notifier
        self._last_edit = 0.0
        self._broken = False
        self.draft_mode = bool(config.rich_messages and _is_private(message))
        self._draft_id = next_draft_id() if self.draft_mode else 0
        self._thread_id = getattr(message, "message_thread_id", None)
        self.drafted = False

    async def on_delta(self, full: str) -> None:
        """Client callback: awaited with the text accumulated so far."""
        if self._broken or not full:
            return
        if self.draft_mode:
            if time.monotonic() - self._last_edit < config.stream_edit_interval:
                return
            await self._draft(full)
            return
        if self.message is None:
            await self._send_initial(full)
            self._last_edit = time.monotonic()
            if self._notifier is not None:
                # The live answer replaces the "waiting" notice.
                await self._notifier.stop()
            return
        if time.monotonic() - self._last_edit < config.stream_edit_interval:
            return
        if await safe_edit_text(self.message, self._clip(full), parse_mode=None):
            self._last_edit = time.monotonic()
        else:
            self._broken = True

    async def _draft(self, full: str) -> None:
        """Push one draft update; degrade to plain text, then stop trying."""
        if not self.drafted:
            self.drafted = True
            if self._notifier is not None:
                await self._notifier.stop()
        bot = getattr(self.origin, "bot", None)
        if bot is None:  # pragma: no cover - real messages always carry a bot
            self._broken = True
            return
        chat_id = self.origin.chat.id
        if await send_rich_draft(
            bot,
            chat_id,
            self._draft_id,
            self._clip(full, RICH_LIMIT),
            message_thread_id=self._thread_id,
        ) or await send_text_draft(
            bot, chat_id, self._draft_id, self._clip(full),
            message_thread_id=self._thread_id,
        ):
            self._last_edit = time.monotonic()
        else:
            self._broken = True

    def _clip(self, full: str, limit: int = MAX_MESSAGE_LENGTH) -> str:
        if len(full) <= limit:
            return full
        return full[: limit - 1] + "…"

    async def _send_initial(self, text: str) -> None:
        kwargs: dict[str, Any] = {"parse_mode": None}
        if not _is_private(self.origin):
            kwargs["reply_parameters"] = ReplyParameters(
                message_id=self.origin.message_id
            )
        try:
            await throttle.wait(self.origin.chat.id)
            self.message = await self.origin.answer(self._clip(text), **kwargs)
        except Exception as exc:  # noqa: BLE001 - streaming is an optimization
            logger.warning("Streaming placeholder could not be sent: %s", exc)
            self.message = None
            self._broken = True

    async def finalize(self, raw_markdown: str, *, reply_markup: Any = None) -> bool:
        """Replace the placeholder with the fully formatted answer."""
        if self.message is None:
            return False
        return await edit_formatted(self.message, raw_markdown, reply_markup=reply_markup)

    async def discard(self) -> None:
        if self.message is not None:
            await safe_delete(self.message)
            self.message = None


# --- Delivery --------------------------------------------------------------


@stage("Delivering answer")
async def deliver_answer(
    message: Message,
    printer: _StreamPrinter | None,
    text: str,
    footer: str,
    *,
    title_source: str | None = None,
    reply_markup: Any = None,
    allow_telegraph: bool = True,
) -> bool:
    """Deliver an AI answer.

    Preferred path: one native rich message (Bot API 10.1) — Telegram renders
    the model's Markdown itself: tables, LaTeX, headings, footnotes. When
    rich messages are off or Telegram rejects the content, the old chain
    takes over: Telegraph link for what Telegram used to be unable to show,
    formula PNGs, and the MarkdownV2/HTML formatting fallback — so the
    answer is never lost. ``allow_telegraph=False`` keeps answers that used
    private documents/notes/images inside Telegram.
    """
    if config.rich_messages:
        if printer is not None and printer.message is not None:
            # The placeholder served the stream; the rich answer is a new
            # message, so remove the stale preview before it duplicates.
            await printer.discard()
        body = with_timing(text, footer)
        if await send_rich(message, body, reply_markup=reply_markup):
            return True
        logger.warning("Rich delivery failed; falling back to the legacy chain")

    if config.render_formula_images:
        text = promote_complex_inline(text)
    if (
        allow_telegraph
        and config.enable_telegraph
        and needs_telegraph(text, tables_as_images=config.render_formula_images)
    ):
        url = await publish_answer(title_source or text, text)
        if url:
            body = with_timing(notice_text(url), footer)
            if printer is not None and printer.message is not None:
                if await safe_edit_text(
                    printer.message, body, parse_mode=None, reply_markup=reply_markup
                ):
                    return True
                await printer.discard()
            return await safe_answer(
                message, body, parse_mode=None, reply_markup=reply_markup
            )
        logger.warning("Telegraph publishing failed; delivering the answer in Telegram as is")

    body = with_timing(text, footer)
    if (
        printer is not None
        and printer.message is not None
        # Formula PNGs are produced only on the send path, so answers still
        # containing display math must not be finalized by a plain edit.
        and not (
            config.render_formula_images
            and (_DISPLAY_MATH_RE.search(body) or has_table(body))
        )
    ):
        if await printer.finalize(body, reply_markup=reply_markup):
            return True
        await printer.discard()
    return await send_long_message(message, body, reply_markup=reply_markup)


# --- Core answer pipeline --------------------------------------------------


async def _single_shot(
    messages: list[dict[str, Any]],
    model: str,
    settings: dict[str, Any],
    tools: list[dict[str, Any]] | None,
) -> ChatResult:
    """One non-streaming request (also the fallback when a stream fails)."""
    if tools is not None:
        return await ai_client.chat_with_tools(
            messages=messages,
            model=model,
            temperature=settings["temperature"],
            max_tokens=settings["max_tokens"],
            tools=tools,
            public=True,
        )
    return await ai_client.chat_completion_result(
        messages=messages,
        model=model,
        temperature=settings["temperature"],
        max_tokens=settings["max_tokens"],
        public=True,
    )


def _mcp_notice(calls: list[ToolCall]) -> str:
    """Short user-facing line describing the pending MCP tool calls."""
    labels: list[str] = []
    for call in calls:
        tool = mcp_manager.tool_info(call.name)
        label = tool.name if tool else call.name
        detail = call.arguments.get("query") or call.arguments.get("path")
        if detail:
            label = f"{label}: {detail}"
        labels.append(label)
    shown = ", ".join(labels)
    suffix = f": <i>{html.escape(shown[:200])}</i>" if shown else "…"
    return f"🧠 <b>Second brain</b>{suffix}"


@stage("Running tools")
async def _resolve_tool_round(
    message: Message,
    messages: list[dict[str, Any]],
    result: ChatResult,
    calls: list[ToolCall],
    *,
    search_ready: bool,
    search_allowed: bool,
    mcp_allowed: bool,
    budget: ToolBudget | None = None,
    metadata: AnswerMetadata | None = None,
) -> bool:
    """Run the model's search/MCP calls and append the tool exchange.

    ИНВАРИАНТ (не ломать): search_web и MCP выполняются в одном раунде, но
    независимо — оба запроса уже зафиксированы до результатов, и вывод одного
    не должен отменять, подменять или вытеснять другой. Не переставляйте
    обработку так, чтобы первый результат включал taint-гейт для второго.

    Adds the assistant turn that requested the calls, one ``tool`` response
    per call (the chat API rejects an assistant turn with unanswered
    tool_calls), and a short notice for the user. A call whose round budget is
    spent still gets an answer explaining that, so every ``tool_call`` is
    closed. ``messages`` is extended in place so the next round sees the
    results. The exchange lives **only** in this request: nothing here is
    written to the database — the history stores the user question and the
    final answer, never tool calls or tool output.

    Returns True when the search provider itself failed (as opposed to simply
    finding nothing), so the caller can retry without the search tool.
    """
    messages.append(build_assistant_tool_message(result.content, calls))
    budget = budget or ToolBudget()
    search_failed = False

    search_calls = [
        call for call in calls
        if call.name == "search_web" and search_ready
    ]
    mcp_calls = [call for call in calls if mcp_manager.is_mcp_tool(call.name)]
    # Ни один источник не должен вытеснить другой из смешанного ответа.
    # План уже зафиксирован до выполнения: результаты заметок не меняют веб-запрос.
    source_context = (
        {"web": budget.context_chars // 2, "notes": budget.context_chars - budget.context_chars // 2}
        if search_calls and mcp_calls else None
    )

    notices: list[str] = []
    queries = [
        str(call.arguments.get("query") or "").strip() for call in search_calls
    ]
    shown = ", ".join(query for query in queries if query)
    if shown:
        notices.append(
            f"🔎 <b>Searching the web:</b> <i>{html.escape(shown[:200])}</i>"
        )
    if mcp_calls:
        notices.append(_mcp_notice(mcp_calls))
    if notices:
        await safe_answer(message, "\n".join(notices))

    search_index = 1
    for call in calls:
        family = "web" if call.name == "search_web" else "notes"
        available_chars = min(
            budget.context_chars,
            source_context[family] if source_context is not None else budget.context_chars,
        )
        if source_context is not None and available_chars <= 0:
            messages.append(build_tool_response(call.id, CONTEXT_LIMIT_NOTICE))
            continue
        if call.name == "search_web" and search_ready:
            if not search_allowed or not budget.take_search():
                messages.append(build_tool_response(call.id, CALL_LIMIT_NOTICE))
                continue
            query = str(call.arguments.get("query") or "").strip()
            max_results = call.arguments.get("max_results")
            if not isinstance(max_results, int) or isinstance(max_results, bool):
                max_results = None
            if query and metadata is not None:
                metadata.api_search_used = True
            results = await search_web(query, max_results) if query else []
            error = str(getattr(results, "error", "") or "")
            if error:
                search_failed = True
            output = budget.clip(clip_tool_text(
                format_search_results(query, results, failed=bool(error), start_index=search_index),
                available_chars,
            ))
            search_index += len(results)
            messages.append(build_tool_response(call.id, output))
            if source_context is not None:
                source_context["web"] -= len(output)
            continue

        if not mcp_allowed or not budget.take_mcp():
            messages.append(build_tool_response(call.id, CALL_LIMIT_NOTICE))
            continue
        output = await mcp_manager.call_tool(
            call.name, call.arguments, max_chars=available_chars, read_budget=budget,
        )
        if metadata is not None:
            metadata.mcp_used = True
        output = budget.clip(clip_tool_text(output, available_chars))
        messages.append(build_tool_response(call.id, output))
        if source_context is not None:
            source_context["notes"] -= len(output)

    return search_failed


def _without_mcp_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop the MCP (private notes) tools from the catalog.

    Used when the conversation contains untrusted content: a fetched page or
    document must not be able to steer the model into reading the admin's
    personal notes.
    """
    return [
        tool
        for tool in tools
        if not str((tool.get("function") or {}).get("name", "")).startswith("mcp__")
    ]


def _without_search_tool(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop ``search_web`` after the provider failed.

    The next model request must not offer a tool that cannot answer; otherwise
    the model may spend another round on the same broken search.
    """
    return [
        tool
        for tool in tools
        if str((tool.get("function") or {}).get("name", "")) != "search_web"
    ]


# Tools that spend money or send content out of the bot. Untrusted text must
# not be able to trigger them (the same gate guest-mode already applies).
_UNTRUSTED_SIDE_EFFECT_TOOLS = frozenset({"generate_image", "send_files"})


def _without_untrusted_side_effects(
    tools: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Drop paid/content-sending tools while untrusted content is in context."""
    return [
        tool
        for tool in tools
        if str((tool.get("function") or {}).get("name", ""))
        not in _UNTRUSTED_SIDE_EFFECT_TOOLS
    ]


@stage("Waiting for model / streaming")
async def _answer_with_ai(
    message: Message,
    service: UserService,
    text: str,
    access: AccessResult,
    *,
    user: User | None = None,
    model_override: str | None = None,
    intent_text: str | None = None,
    from_voice: bool = False,
    max_tokens_override: int | None = None,
    concise: bool = False,
) -> None:
    """Produce the assistant reply for ``text``: a message and/or an image.

    ``model_override`` answers once with another model without touching the
    user's stored setting; ``user`` lets callback handlers pass the pressing
    user explicitly (a bot message's ``from_user`` is the bot itself).
    ``intent_text`` is the user's own words (without quoted/fetched context):
    when given and ``REQUEST_INTENT`` is on, the request is classified and the
    image tools are offered only for an image intent; a confirmed file intent
    appends the ``send_files`` guidance to the system prompt, and a text-only
    answer gets one protocol retry that forces the ``send_files`` call.
    ``max_tokens_override`` (the token-limit retry buttons) replaces the
    user's usual answer limit for this one request; ``concise`` adds the
    «answer briefly, no intermediate reasoning» instruction.
    """
    user = user or message.from_user
    if user is None:
        return

    settings = await service.get_user_settings(user.id)
    model = model_override or settings["model"]
    # Разовые переопределения не должны менять сохранённые настройки: работаем
    # с копией словаря для _single_shot.
    shot_settings = {**settings}
    if max_tokens_override is not None:
        shot_settings["max_tokens"] = max(1, int(max_tokens_override))
    intent: Intent | None = None
    if config.request_intent and intent_text is not None:
        intent = await classify_request(
            intent_text, model, from_voice=from_voice, skip_reminder=True
        )
    system_content = f"{system_prompt_for(settings)}\n\n{current_time_hint(get_timezone())}"
    if concise:
        system_content += f"\n\n{CONCISE_ANSWER_HINT}"
    history = await service.get_history(message.chat.id, user_id=user.id)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_content},
        *history,
        {"role": "user", "content": text},
    ]

    if _is_private(message):
        _remember_question(message.chat.id, text)

    await service.add_message(
        chat_id=message.chat.id,
        user_id=user.id,
        role="user",
        content=text,
        model=model,
    )

    mcp_ready = mcp_available(user.id)
    # Каталог MCP проверяем ДО изоляции: пустой каталог или упавший сервер не
    # должны вырезать историю и заодно запрещать веб-поиск.
    mcp_tools: list[dict[str, Any]] = []
    if mcp_ready:
        mcp_tools = await mcp_manager.openai_tools()
        mcp_ready = bool(mcp_tools)
    request_route = route(text) if not messages_have_untrusted_content([messages[-1]]) else None
    combined = request_route == "combined" and isolate_combined_history(messages)
    mcp_only = not combined and mcp_ready and isolate_mcp_history(messages)
    # Prefer the provider's built-in web search when the selected model
    # supports it; otherwise offer the local search_web tool. Search remains
    # available in every request, including notes-only and externally sourced
    # ones. MCP, generation and file sending keep their own taint gate below.
    builtin_search = config.builtin_web_search(model)
    explicit_web = bool(WEB_MARKER_RE.search(text))
    # ИНВАРИАНТ (не ломать): для общего свежего вопроса при доступных обоих
    # источниках MCP не должен отключаться из-за одного лишь наличия
    # локального поиска. Иначе search_only ниже вырежет историю и снимет
    # MCP-инструменты — второй мозг перестанет использоваться. Авто-режим
    # собирает оба источника, а недоверенная история изолируется, а не
    # закрывает MCP. Регрессия:
    # tests/test_combined_retrieval.py::
    # test_general_question_with_untrusted_history_still_uses_both_sources.
    # Локальный поиск предлагается, когда в запросе есть приватные инструменты:
    # его результаты получают <untrusted_content>. Иначе для моделей со
    # встроенным поиском используется серверный enable_search.
    search_ready = search_configured() and (
        not builtin_search
        or explicit_web
        or mcp_ready
        or config.enable_image_generation
        or config.enable_file_replies
    )
    # Общий вопрос с доступными заметками и вебом сначала собирает оба
    # источника; поиск по истории не должен вырезать MCP до этого шага.
    # Явная просьба файла не участвует: авто-сбор источников заканчивается
    # синтезом без инструментов, и файл не смог бы уйти пользователю.
    auto_candidate = (
        not combined
        and request_route == "general"
        and mcp_ready
        and (search_ready or builtin_search)
        and not messages_have_untrusted_content([messages[-1]])
        and (intent is None or intent not in {Intent.IMAGE, Intent.FILE})
    )
    if auto_candidate and messages_have_untrusted_content(messages[:-1]):
        # Старый документ/цитата не должен навсегда отключать второй мозг:
        # планируем оба источника по чистой текущей просьбе.
        isolate_combined_history(messages, force=True)
    # search_only — только когда авто-режим недоступен (явный web-запрос,
    # заметки без MCP и т.п.). Для auto_candidate он выключен: search-only
    # изоляция снимает MCP и ломает одновременный сбор обоих источников.
    search_only = (
        not combined
        and not auto_candidate
        and (search_ready or builtin_search)
        and isolate_search_history(messages)
    )
    isolated = combined or mcp_only or search_only or request_route == "notes"
    tools: list[dict[str, Any]] = []
    # Without an image intent (when classification ran) the model is not even
    # offered the generation tools, so it cannot draw by accident.
    allow_images = not isolated and (intent is None or intent is Intent.IMAGE)
    if config.enable_image_generation and allow_images:
        tools.append(IMAGE_TOOL)
    if config.enable_file_replies and not isolated:
        tools.append(files_tool())
    # Подтверждённое намерение «дай файл»: подсказка требует упаковать ответ
    # в send_files, а не печатать его. Недоверенный контекст исключён —
    # taint-гейт всё равно не даст модели вызвать инструмент.
    file_intent = (
        intent is Intent.FILE
        and config.enable_file_replies
        and not isolated
        and not messages_have_untrusted_content(messages)
    )
    if file_intent:
        apply_file_hint(messages)
    if search_ready:
        tools.append(SEARCH_TOOL)
        apply_search_hint(messages)
    # Чтение заметок доступно всем допущенным пользователям; изолированный
    # веб-поиск не получает MCP. Сбой запуска сервера не ломает обычный ответ.
    mcp_ready = mcp_ready and not search_only
    if mcp_ready:
        tools.extend(mcp_tools)
    # A general question may still need both sources. When the model asks for
    # either web search or MCP, the bot fixes the other source too and runs the
    # collection before any result can taint the context; the next round is the
    # single analysis. Explicit web/notes requests and image commands keep their
    # normal flow.
    auto_combined = auto_candidate and mcp_ready
    if combined or auto_combined:
        apply_combined_hint(
            messages,
            web_available=search_ready or builtin_search,
            notes_available=mcp_ready,
        )
    tools_arg: list[dict[str, Any]] | None
    printer: _StreamPrinter | None = None
    total_elapsed = 0.0
    search_rounds = 0
    mcp_rounds = 0
    search_failed_once = False
    combined_planned = False
    file_retry_done = False
    # Total calls/context for this question, not per round: one model turn may
    # ask for many searches or MCP reads.
    budget = ToolBudget()
    metadata = AnswerMetadata()
    result: ChatResult
    request_errors: list[AIRequestError] = []

    async with waiting(message) as notifier:
        while True:
            # Third-party content (documents, fetched pages, quoted/forwarded
            # messages, search results) must not drive private-note, paid or
            # file-sending tools. It can be present from the start (and
            # persists in the stored history) or appear after a search round —
            # re-check every round.
            untrusted = messages_have_untrusted_content(messages)
            if untrusted:
                apply_untrusted_hint(messages)
                if mcp_ready:
                    mcp_ready = False
                    remove_mcp_hint(messages)
                    logger.info(
                        "MCP tools withheld: the request contains untrusted content"
                    )
            if mcp_ready:
                apply_mcp_hint(messages)
            available_tools = tools
            if untrusted:
                available_tools = _without_untrusted_side_effects(available_tools)
            if not mcp_ready:
                available_tools = _without_mcp_tools(available_tools)
            if not search_ready:
                available_tools = _without_search_tool(available_tools)
            tools_arg = available_tools or None
            if config.stream_responses:
                printer = _StreamPrinter(message, notifier)
                try:
                    result = await ai_client.stream_chat_completion(
                        messages,
                        model=model,
                        temperature=settings["temperature"],
                        max_tokens=settings["max_tokens"],
                        tools=tools_arg,
                        on_delta=printer.on_delta,
                        public=True,
                    )
                except AIStreamError as exc:
                    request_errors.extend(exc.errors)
                    logger.warning(
                        "Streaming failed (%s); retrying as a single request", exc
                    )
                    await printer.discard()
                    printer = None
                    result = await _single_shot(messages, model, shot_settings, tools_arg)
            else:
                result = await _single_shot(messages, model, shot_settings, tools_arg)

            total_elapsed += result.elapsed
            metadata.add(result)
            request_errors.extend(result.errors)

            # Ответ модели — недоверенный ввод. Отсутствие инструмента в
            # каталоге само по себе не запрещает модели вернуть его имя.
            offered = {
                tool["function"]["name"] for tool in (tools_arg or [])
            }
            result.tool_calls = [
                call for call in result.tool_calls if call.name in offered
            ]
            # Provider-side search happens inside the API call and leaves no
            # local <untrusted_content> block. If it ran (or the provider did
            # not prove it did not), a page could have steered this turn into
            # private tools. Refuse those calls and drop them for later rounds.
            provider_search = builtin_search and not search_ready
            if provider_search and provider_search_may_have_run(result):
                mcp_ready = False
                remove_mcp_hint(messages)
                tools = _without_mcp_tools(
                    _without_untrusted_side_effects(tools)
                )
                tools_arg = tools or None
                blocked = [
                    call
                    for call in result.tool_calls
                    if call.name in _UNTRUSTED_SIDE_EFFECT_TOOLS
                    or mcp_manager.is_mcp_tool(call.name)
                ]
                if blocked:
                    logger.warning(
                        "Provider web search used or unconfirmed; refusing "
                        "MCP/generation/file tools for this request"
                    )
                    result.tool_calls = [
                        call for call in result.tool_calls if call not in blocked
                    ]
                    messages.append(
                        build_assistant_tool_message(result.content, blocked)
                    )
                    for call in blocked:
                        messages.append(
                            build_tool_response(
                                call.id, PROVIDER_SEARCH_TOOL_NOTICE
                            )
                        )
                    continue
            if auto_combined and not combined_planned:
                retrieval = any(
                    call.name == "search_web"
                    or mcp_manager.is_mcp_tool(call.name)
                    for call in result.tool_calls
                )
                side_effect = any(
                    call.name in _UNTRUSTED_SIDE_EFFECT_TOOLS
                    for call in result.tool_calls
                )
                if retrieval and not side_effect:
                    complete_combined_plan(
                        result, tools_arg, text, force=True
                    )
                    combined_planned = True
                    combined = True
            if mcp_rounds == 0:
                ensure_note_lookup(result, tools_arg, text)
            if combined and not combined_planned:
                complete_combined_plan(result, tools_arg, text)
                combined_planned = True

            image_call = next(
                (call for call in result.tool_calls if call.name == "generate_image"),
                None,
            )
            file_call = next(
                (
                    call for call in result.tool_calls
                    if call.name == "send_files" and config.enable_file_replies
                ),
                None,
            )
            search_calls = (
                [call for call in result.tool_calls if call.name == "search_web"]
                if search_ready
                else []
            )
            mcp_calls = (
                [
                    call for call in result.tool_calls
                    if mcp_manager.is_mcp_tool(call.name)
                ]
                if mcp_ready
                else []
            )
            handled_calls = [*search_calls, *mcp_calls]
            can_search = (
                bool(search_calls)
                and search_rounds < config.max_search_rounds
                and budget.search_left
            )
            can_mcp = (
                bool(mcp_calls)
                and mcp_rounds < config.mcp_max_rounds
                and budget.mcp_left
            )
            # Search and MCP are multi-round tool loops: run the calls and ask
            # again — unless the same turn also asked for an image
            # (those win) or every requested tool type spent its budget.
            if (
                handled_calls
                and image_call is None
                and file_call is None
                and (can_search or can_mcp)
            ):
                if can_search:
                    search_rounds += 1
                if can_mcp:
                    mcp_rounds += 1
                if printer is not None:
                    await printer.discard()
                    printer = None
                search_failed = await _resolve_tool_round(
                    message,
                    messages,
                    result,
                    handled_calls,
                    search_ready=search_ready,
                    search_allowed=can_search,
                    mcp_allowed=can_mcp,
                    budget=budget,
                    metadata=metadata,
                )
                if search_failed:
                    # The provider is down (not just "zero hits"): make one
                    # more request without the broken tool and tell the user in
                    # private chats, where the failure would otherwise look
                    # like a confident "nothing found" answer.
                    search_failed_once = True
                    search_ready = False
                    tools = _without_search_tool(tools)
                    remove_search_hint(messages)
                    logger.warning(
                        "Web search failed; retrying without the search tool "
                        "(chat=%s model=%s)",
                        message.chat.id,
                        model,
                    )
                    if _is_private(message):
                        await safe_answer(message, SEARCH_UNAVAILABLE_NOTICE)
                if combined:
                    # Единственное разрешённое расширение MCP — автоматическое
                    # чтение карточек внутри call_tool. После сбора обоих видов
                    # источников остаётся только синтез без каких-либо tools.
                    mcp_ready = search_ready = False
                    tools = []
                    remove_mcp_hint(messages)
                    remove_search_hint(messages)
                    messages[:] = final_answer_messages(messages)
                continue
            if (handled_calls or search_failed_once) and not result.content:
                # Budget spent / search broke and the model still only wants
                # to use tools: one final tools-less request so the user gets
                # an answer from the results already gathered.
                logger.info("Tool round limit reached; forcing a final answer")
                result = await _single_shot(messages, model, shot_settings, None)
                request_errors.extend(result.errors)
                result.tool_calls = []
                total_elapsed += result.elapsed
                metadata.add(result)
            if is_retrieval_promise(result.content) and (
                request_route in {"notes", "combined"}
                or any(entry.get("role") == "tool" for entry in messages)
            ):
                if printer is not None:
                    await printer.discard()
                    printer = None
                result = await _single_shot(final_answer_messages(messages), model, shot_settings, None)
                request_errors.extend(result.errors)
                total_elapsed += result.elapsed
                metadata.add(result)
                result.tool_calls = []
                if not result.content or is_retrieval_promise(result.content):
                    result.content = retrieval_fallback(messages)
            # Пользователь явно просил файл, а модель ответила текстом без
            # вызова инструмента. Один протокольный повтор принуждает модель
            # упаковать уже готовый ответ в send_files; текст остаётся
            # пользователю, чтобы результат не потерялся при отказе валидации.
            if (
                file_intent
                and file_call is None
                and image_call is None
                and not file_retry_done
                and result.content
                and not result.tool_calls
                and not messages_have_untrusted_content(messages)
            ):
                file_retry_done = True
                messages.append({"role": "assistant", "content": result.content})
                retry_result = await ai_client.chat_with_tools(
                    messages=messages,
                    model=model,
                    temperature=settings["temperature"],
                    # Запас +50%: аргументы tool-вызова требуют места сверх
                    # самого содержимого файла (эффективный лимит запроса
                    # уже учтён в shot_settings).
                    max_tokens=int(shot_settings["max_tokens"] * 1.5),
                    tools=[files_tool()],
                    tool_choice={
                        "type": "function",
                        "function": {"name": "send_files"},
                    },
                    public=True,
                )
                total_elapsed += retry_result.elapsed
                metadata.add(retry_result)
                request_errors.extend(retry_result.errors)
                file_call = next(
                    (
                        call
                        for call in retry_result.tool_calls
                        if call.name == "send_files"
                    ),
                    None,
                )
            break

    # Ответ оборван лимитом токенов (max_tokens или бюджет размышлений):
    # предлагаем поднять лимит или попросить короткий ответ.
    limit_hit = result.hit_token_limit
    # Send the textual part first, if any.
    if result.content:
        saved = await service.add_message(
            chat_id=message.chat.id,
            user_id=user.id,
            role="assistant",
            content=result.content,
            model=model,
        )
        footer = format_timing(
            total_elapsed,
            model=result.model or model,
            tokens=result.total_tokens,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            metadata=metadata.summary(),
        )
        await deliver_answer(
            message,
            printer,
            result.content,
            footer,
            title_source=text,
            reply_markup=_retry_markup(
                message, saved.id if saved else None, limit_hit=limit_hit
            ),
            # Documents, fetched pages, quotes/forwards and MCP output are
            # framed as untrusted; such answers must stay inside Telegram.
            allow_telegraph=not messages_have_untrusted_content(messages),
        )
    elif (
        image_call is None
        and file_call is None
        and printer is not None
    ):
        await printer.discard()

    if file_call is not None:
        if not await send_reply_files(
            message,
            file_call.arguments,
            service=service,
            user_id=user.id,
            model=model,
        ) and not result.content:
            await refund_access(service, user.id, access)
    elif image_call is not None:
        prompt = str(image_call.arguments.get("prompt") or text).strip() or text
        if not await generate_and_send_image(
            message,
            prompt,
            service=service,
            user_id=user.id,
            model=model,
            persona=settings["system_prompt"],
        ) and not result.content:
            await refund_access(service, user.id, access)
    elif not result.content:
        await refund_access(service, user.id, access)
        if limit_hit:
            # HTTP 200 с finish_reason=length и без текста: бюджет размышлений
            # съел лимит до первого токена ответа. Квота возвращена; кнопки
            # дают перезапустить вопрос с запасом или просьбой отвечать короче.
            await safe_answer(
                message,
                "📏 <b>The answer hit the token limit before any text was "
                "produced</b> (reasoning consumed the budget). Quota "
                "refunded. Retry with a raised limit or a shorter answer:",
                reply_markup=_retry_markup(message, limit_hit=True),
            )
            return
        error_text = (
            "❌ Error communicating with the AI.\n\n"
            "Please try again later. If the problem persists, check the "
            "API keys and balances of the configured providers."
        )
        details = format_request_errors(request_errors)
        if details:
            error_text += f"\n\nModel errors: {details}"
        # Не интерпретируем разметку провайдера. Запас ×2 — для UTF-16/эмодзи.
        for chunk in split_chunks(error_text, "plain", MAX_MESSAGE_LENGTH // 2):
            await safe_answer(message, chunk, parse_mode=None)
        return

    hint = guest_hint(access)
    if hint:
        await safe_answer(message, hint)


# --- Handlers --------------------------------------------------------------


@router.message(F.rich_message | (F.text & ~F.text.startswith("/")))
@tracked("Chat request")
async def handle_text(message: Message, merged_text: str | None = None) -> None:
    """Handle text and rich messages: chat with the AI.

    ``merged_text`` is used internally when a batch of forwarded messages is
    answered as one question; Telegram handlers always call without it.
    """
    user = message.from_user
    if user is None:
        return
    raw_text = message_text(message) if merged_text is None else merged_text
    if not raw_text and not has_quote(message):
        return
    if not _is_addressed(message):
        return

    text = strip_bot_mention(raw_text)
    if not text and has_quote(message):
        text = DEFAULT_QUOTE_QUESTION
    if not text:
        return

    # Пачка сообщений из личного чата — один общий вопрос: копим соседние
    # сообщения и отвечаем один раз, когда поток закончился.
    if merged_text is None and await _queue_message_batch(message):
        return

    # Пересланный пост канала в группе может прийти двумя сообщениями: текст
    # и медиагруппа. Текст коротко ждёт альбом и анализируется вместе с ним
    # один раз, а не отдельным ответом.
    if (
        not has_quote(message)
        and getattr(message, "reply_to_message", None) is None
        and not getattr(message, "media_group_id", None)
        and _is_forwarded_post(message)
        and await _absorb_forwarded_post_text(message, text)
    ):
        return

    # Бесплатные для квоты вопросов помощники тоже вызывают платный AI.
    # Берём слот ДО них. Перед обычным запросом он освобождается: voice уже
    # вызывает helper под своим _guarded, двойной слот ему не нужен.
    with limits.slot(user.id) as granted:
        if not granted:
            await safe_answer(message, limits.BUSY_MESSAGE)
            return
        from bot.handlers.brain import maybe_remember

        if await maybe_remember(message, text):
            return
        if await maybe_timezone_dialog(message, text):
            return
        if await maybe_freeform_reminder(message, text):
            return
        if await maybe_status_request(message, text):
            return

    # A question sent as a reply to a photo analyzes (or regenerates from)
    # the quoted image instead of chatting about text alone.
    reply = message.reply_to_message
    if reply is not None and reply.photo and not has_quote(message):
        await _guarded(
            message,
            lambda m: _route_single_photo(m, photo_from=reply, question=text),
        )
        return

    with limits.slot(user.id) as granted:
        if not granted:
            await safe_answer(message, limits.BUSY_MESSAGE)
            return
        service = await _open_registered(message)
        if service is None:
            return

        access: AccessResult | None = None
        try:
            access = await _consume_access(message, service)
            if access is None:
                return
            # A message that is essentially bare links is expanded with the
            # fetched page content. Runs after the access check on purpose:
            # only authorized users may make the server issue HTTP requests.
            own_text = text
            if config.enable_link_analysis:
                text = await _expand_links_with_content(message, text)
            # Replies to text/media messages and forwards carry their
            # provenance into the AI request so the model knows what the
            # user is referring to.
            text = _with_quoted_context(message, text)
            await message.bot.send_chat_action(
                chat_id=message.chat.id, action=ChatAction.TYPING
            )
            await _answer_with_ai(
                message,
                service,
                text,
                access,
                # A forward is somebody else's words: no intent from it, the
                # image tools stay as before.
                intent_text=None if is_forwarded(message) else own_text,
            )
        except Exception:
            # A crash after the quota was taken must not bill the user for a
            # request that never produced an answer; refund_access is a no-op
            # when nothing was consumed or the unit is already given back.
            if access is not None:
                await refund_access(service, user.id, access)
            raise
        finally:
            await service.session.close()


async def _guarded(message: Message, inner: Any) -> None:
    """Run ``inner(message)`` inside the per-user concurrency cap."""
    user = message.from_user
    if user is None:
        return
    with limits.slot(user.id) as granted:
        if not granted:
            await safe_answer(message, limits.BUSY_MESSAGE)
            return
        await inner(message)


@router.message(F.voice)
async def handle_voice(message: Message) -> None:
    """Voice messages, one at a time per user."""
    await _guarded(message, _handle_voice)


@tracked("Voice request")
@stage("Transcribing audio")
async def _handle_voice(message: Message) -> None:
    """Handle voice messages: transcribe them, then answer with text or image."""
    user = message.from_user
    if user is None or message.voice is None:
        return
    if not config.enable_voice:
        return
    if not _is_addressed(message):
        return

    if message.voice.duration > 300:
        await safe_answer(message, "⚠️ Voice messages must be at most 5 minutes long.")
        return

    if message.voice.file_size and message.voice.file_size > config.voice_max_bytes:
        await message.answer(
            "⚠️ <b>Voice message is too large.</b>\n\n"
            f"Maximum size for recognition is "
            f"{config.voice_max_bytes // (1024 * 1024)} MB (~5 minutes)."
        )
        return

    service = await _open_registered(message)
    if service is None:
        return

    access: AccessResult | None = None
    try:
        access = await _consume_access(message, service)
        if access is None:
            return

        await message.bot.send_chat_action(
            chat_id=message.chat.id, action=ChatAction.TYPING
        )
        file = await message.bot.get_file(message.voice.file_id)
        buffer = await message.bot.download_file(file.file_path)
        audio_bytes = buffer.read()

        transcript = None
        asr_started = time.monotonic()
        async with waiting(message):
            transcript = await ai_client.transcribe_audio(
                audio_bytes,
                mime=message.voice.mime_type or "audio/ogg",
            )
        asr_elapsed = time.monotonic() - asr_started

        if not transcript or not transcript.strip():
            await refund_access(service, user.id, access)
            await safe_answer(
                message,
                "❌ <b>Could not recognize the voice message.</b>\n\n"
                "Please speak more clearly or type your question.",
            )
            return

        asr_timing = (
            f" <i>({asr_elapsed:.1f} s)</i>"
            if config.show_timing and asr_elapsed > 0
            else ""
        )
        await safe_answer(
            message,
            f"🎤 <b>Recognized</b>{asr_timing}:\n<i>{html.escape(transcript)}</i>",
        )

        # A spoken «напомни завтра в 9…» is a reminder, exactly like typed
        # text. Creation is free, so the question taken for this voice
        # message is given back. Links are NOT expanded for voice: speech
        # recognition may have distorted the address.
        from bot.handlers.brain import maybe_remember

        if await maybe_remember(message, transcript):
            await refund_access(service, user.id, access)
            return
        if await maybe_freeform_reminder(message, transcript):
            await refund_access(service, user.id, access)
            return

        await message.bot.send_chat_action(
            chat_id=message.chat.id, action=ChatAction.TYPING
        )
        # A forwarded voice note (or a reply quoting someone) carries somebody
        # else's words: frame it as data, exactly like forwarded text, so it
        # cannot steer the MCP / file tools.
        await _answer_with_ai(
            message,
            service,
            _with_quoted_context(message, transcript),
            access,
            intent_text=None if is_forwarded(message) else transcript,
            from_voice=True,
        )
    except Exception:
        if access is not None:
            await refund_access(service, user.id, access)
        raise
    finally:
        await service.session.close()


@router.message(F.photo)
async def handle_photo(message: Message) -> None:
    """Photos: route to album (media group), vision analysis, or generation."""
    # Пачка картинок и сообщений из личного чата анализируется один раз.
    if await _queue_message_batch(message):
        return
    # Media groups (albums) are collected and processed together.
    if message.media_group_id:
        # Do not even start collecting a group photo the bot was not asked
        # about: collection downloads bytes before any access check.
        if not _is_addressed(message):
            return
        await _handle_album_photo(message)
        return
    await _guarded(message, _route_single_photo)


# --- Document analysis --------------------------------------------------------


@router.message(F.document)
async def handle_document(message: Message) -> None:
    """Uploaded files: extract the text and let the AI analyze it."""
    await _guarded(message, _handle_document)


@tracked("Document request")
@stage("Reading document")
async def _handle_document(message: Message) -> None:
    """Download an uploaded document, extract its text and ask the AI.

    The extracted text (clipped to ``MAX_EXTRACTED_CHARS``) is stored in
    history together with the user's caption as the question, so follow-ups
    ("what does section 2 say?") keep the document in context.
    """
    user = message.from_user
    doc = message.document
    if user is None or doc is None:
        return
    if not config.enable_document_analysis:
        return
    if not _is_addressed(message):
        return

    file_type = detect_file_type(doc.file_name, doc.mime_type)
    if file_type is None:
        await safe_answer(
            message,
            MSG_UNSUPPORTED_DOCUMENT.format(
                limit=config.max_document_bytes // (1024 * 1024)
            ),
        )
        return
    if doc.file_size and doc.file_size > config.max_document_bytes:
        await safe_answer(
            message,
            f"⚠️ <b>The file is too large.</b> The limit is "
            f"{config.max_document_bytes // (1024 * 1024)} MB.",
        )
        return

    service = await _open_registered(message)
    if service is None:
        return
    access: AccessResult | None = None
    try:
        access = await _consume_access(message, service)
        if access is None:
            return
        await message.bot.send_chat_action(
            chat_id=message.chat.id, action=ChatAction.TYPING
        )
        try:
            file = await message.bot.get_file(doc.file_id)
            buffer = await message.bot.download_file(file.file_path)
            data = buffer.read()
        except Exception as exc:  # noqa: BLE001 - any download failure is final
            logger.warning("Document download failed (%s)", type(exc).__name__)
            await refund_access(service, user.id, access)
            await safe_answer(
                message,
                "❌ <b>Could not download the file.</b> Please try again.",
            )
            return
        if len(data) > config.max_document_bytes:
            await refund_access(service, user.id, access)
            await safe_answer(
                message,
                f"⚠️ <b>The file is too large.</b> The limit is "
                f"{config.max_document_bytes // (1024 * 1024)} MB.",
            )
            return

        ocr_note = ""
        async with waiting(message):
            try:
                extracted = await extract_document_text(file_type, data)
            except PdfResourceLimit:
                await refund_access(service, user.id, access)
                await safe_answer(
                    message,
                    "⚠️ <b>The PDF exceeds safe processing limits.</b> "
                    "Try a smaller file. Your question was not counted.",
                )
                return
            except DocumentParseTimeout:
                await refund_access(service, user.id, access)
                await safe_answer(
                    message,
                    "⏱️ <b>The file took too long to process.</b>\n\n"
                    f"Parsing is limited to {config.document_parse_timeout:g} s. "
                    "Try a smaller file or fewer pages. Your question was not "
                    "counted.",
                )
                return
            if not extracted and file_type == "pdf" and config.enable_pdf_ocr:
                await safe_answer(
                    message,
                    "🔍 <b>No text layer — this looks like a scan.</b> Reading up "
                    f"to {config.pdf_ocr_max_pages} page(s) with a vision model…",
                )
                settings = await service.get_user_settings(user.id)
                try:
                    ocr = await ocr_pdf(data, model=settings["model"])
                except PdfResourceLimit:
                    await refund_access(service, user.id, access)
                    await safe_answer(
                        message,
                        "⚠️ <b>The PDF exceeds safe processing limits.</b> "
                        "Try a smaller file. Your question was not counted.",
                    )
                    return
                except DocumentParseTimeout:
                    await refund_access(service, user.id, access)
                    await safe_answer(
                        message,
                        "⏱️ PDF rendering timed out or all document workers are busy. "
                        "Try a smaller file or try again later. Your question was not counted.",
                    )
                    return
                if ocr is not None:
                    extracted = clip_extracted(ocr.text)
                    total_label = (
                        str(ocr.total_pages) if ocr.total_pages is not None else "unknown total"
                    )
                    ocr_note = (
                        f"[Scanned PDF read by OCR: pages 1-{ocr.pages_read} of "
                        f"{total_label}"
                        + ("; the remaining pages were NOT read" if ocr.partial else "")
                        + ". OCR may contain recognition errors.]\n\n"
                    )
                    if ocr.partial:
                        await safe_answer(
                            message,
                            f"ℹ️ Read the first {ocr.pages_read} pages (OCR page limit). "
                            "The remaining pages were not read.",
                        )
        if not extracted:
            await refund_access(service, user.id, access)
            await safe_answer(
                message,
                "❌ <b>Could not extract any text from this file.</b>\n\n"
                "Password-protected and empty documents are not supported, and "
                "scans need a vision model (and ENABLE_PDF_OCR). You can also "
                "send a scanned page as a photo.",
            )
            return

        caption = strip_bot_mention(message.caption or "")
        link_blocks: list[str] = []
        if config.enable_link_analysis and caption:
            # Links in the caption belong to the same request as the file:
            # read them too instead of silently dropping them.
            async def notify(note: str) -> None:
                await safe_answer(message, note)

            async with waiting(message):
                link_blocks, remainder, _ = await read_links(
                    caption, notify, require_short=False
                )
            if link_blocks:
                caption = remainder
        # A forwarded document's caption is somebody else's words too; it must
        # not sit outside the untrusted frame as a free-form instruction.
        if is_forwarded(message) and caption.strip():
            caption = wrap_untrusted("forward", caption)
        combined = _compose_document_context(
            doc.file_name or "document",
            ocr_note + extracted,
            caption,
            link_blocks,
        )
        await _answer_with_ai(
            message,
            service,
            _with_quoted_context(message, combined, with_forward=False),
            access,
        )
    except Exception:
        if access is not None:
            await refund_access(service, user.id, access)
        raise
    finally:
        await service.session.close()


@tracked("Photo request")
async def _route_single_photo(
    message: Message,
    *,
    photo_from: Message | None = None,
    question: str | None = None,
) -> None:
    """Decide whether a single photo needs analysis, generation or enhancement.

    ``photo_from`` points to the message carrying the image when it is not
    ``message`` itself (a question sent as a reply to a photo); ``question``
    is the user's text in that case — the triggering message has no caption.
    """
    if not _is_addressed(message):
        return
    if question is not None:
        caption = question
    else:
        caption = strip_bot_mention(message.caption or "").strip()

    # Классификатор имеет отдельный persistent-бюджет; квота вопроса — ниже.
    service = await _open_registered(message)
    if service is None:
        return
    try:
        settings = await service.get_user_settings(message.from_user.id)  # type: ignore[union-attr]
        intent = "analyze"
        enhance_ops: list[str] = []
        # Подпись пересланного фото — чужой текст, как и пересланное сообщение:
        # по ней не выбираем генерацию/улучшение и не тратим helper-бюджет.
        # Выделенная цитата тоже не должна запускать платный side-effect:
        # такое фото анализируется вместе с цитатой обычным путём.
        intent_caption = (
            None if is_forwarded(message) or has_quote(message) else caption
        )
        if intent_caption:
            # Нужны и доступ, и отдельный бюджет: при text-only/clarify обычная
            # квота может не списаться или вернуться, но API-попытка уже платная.
            gate = await check_access(service, message.from_user.id, consume=False)  # type: ignore[union-attr]
            if not gate.allowed:
                await safe_answer(
                    message, gate.message or get_random_themed_response()
                )
                return
            if await service.consume_photo_intent_budget(message.from_user.id):  # type: ignore[union-attr]
                intent, enhance_ops = await detect_intent(
                    intent_caption, settings["model"]
                )
            # The caption is user content: log the decision only, not the text.
            logger.info("Photo intent: %s %s", intent, " ".join(enhance_ops))
    finally:
        await service.session.close()

    if intent == "enhance":
        # Local processing: no vision model needed, no generation quota.
        await _handle_enhance_photo(
            message,
            photo_from=photo_from,
            question=question,
            operations=enhance_ops,
        )
    elif intent == "generate" and config.enable_image_generation:
        await _handle_vision_and_generate(
            message, photo_from=photo_from, question=question
        )
    else:
        await _handle_photo(message, photo_from=photo_from, question=question)


@stage("Analyzing photo")
async def _handle_photo(
    message: Message,
    *,
    photo_from: Message | None = None,
    question: str | None = None,
) -> None:
    """Handle photo messages: analyze the image with a vision model."""
    user = message.from_user
    if user is None:
        return
    if not _is_addressed(message):
        return

    photo_msg = message if photo_from is None else photo_from
    origin = _photo_provenance(message, photo_from, user_id=user.id)
    if question is not None:
        caption = question
    else:
        caption = strip_bot_mention(message.caption or "") or DEFAULT_VISION_PROMPT
        # A photo sent as a reply to a text message: quote it for context.
        quoted = _describe_reply_context(message)
        if quoted:
            caption = f"{quoted}\n\n---\n\n{caption}"

    # Forwarded text around a photo is somebody else's words: frame it for the
    # model, exactly like a forwarded text message. The replied-to photo may be
    # the user's own, so the forwarded message itself must taint the caption.
    caption_tainted = is_forwarded(message)
    if caption_tainted:
        vision_caption = (
            f"{origin}\n{wrap_untrusted('photo', caption)}"
            if origin
            else wrap_untrusted("photo", caption)
        )
    else:
        vision_caption = caption

    service = await _open_registered(message)
    if service is None:
        return

    access: AccessResult | None = None
    try:
        settings = await service.get_user_settings(user.id)

        # Verify the model supports images *before* consuming quota.
        if not is_vision_model(settings["model"]):
            await message.answer(MSG_NO_VISION.format(model=html.escape(settings["model"])))
            return

        access = await _consume_access(message, service)
        if access is None:
            return

        await message.bot.send_chat_action(
            chat_id=message.chat.id, action=ChatAction.TYPING
        )

        photo = photo_msg.photo[-1]
        if photo.file_size and photo.file_size > config.max_photo_bytes:
            await refund_access(service, user.id, access)
            await safe_answer(
                message,
                f"⚠️ <b>The image is too large</b> "
                f"(limit {config.max_photo_bytes // (1024 * 1024)} MB).",
            )
            return
        file = await message.bot.get_file(photo.file_id)
        buffer = await message.bot.download_file(file.file_path)
        image_bytes = buffer.read()

        history = await service.get_history(message.chat.id, user_id=user.id)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt_for(settings)},
            *history,
        ]
        if caption_tainted or messages_have_untrusted_content([
            {"role": "user", "content": vision_caption},
        ]):
            apply_untrusted_hint(messages)

        await service.add_message(
            chat_id=message.chat.id,
            user_id=user.id,
            role="user",
            content=_with_photo_provenance(
                origin,
                f"[Image] {caption}",
                body_is_untrusted=is_forwarded(message),
            ),
            image_url=photo.file_id,
            model=settings["model"],
        )

        printer: _StreamPrinter | None = None
        async with waiting(message) as notifier:
            if config.stream_responses:
                printer = _StreamPrinter(message, notifier)
                try:
                    vision_result: ChatResult = await ai_client.stream_chat_completion(
                        AIClient.vision_messages(
                            messages, vision_caption, image_bytes
                        ),
                        model=settings["model"],
                        temperature=settings["temperature"],
                        max_tokens=settings["max_tokens"],
                        on_delta=printer.on_delta,
                        require_vision=True,
                        public=True,
                    )
                except AIStreamError as exc:
                    logger.warning(
                        "Vision streaming failed (%s); retrying as a single request",
                        exc,
                    )
                    await printer.discard()
                    vision_result = await ai_client.chat_with_image_result(
                        text=vision_caption,
                        image_bytes=image_bytes,
                        messages=messages,
                        model=settings["model"],
                        temperature=settings["temperature"],
                        max_tokens=settings["max_tokens"],
                        public=True,
                    )
            else:
                vision_result = await ai_client.chat_with_image_result(
                    text=vision_caption,
                    image_bytes=image_bytes,
                    messages=messages,
                    model=settings["model"],
                    temperature=settings["temperature"],
                    max_tokens=settings["max_tokens"],
                    public=True,
                )
        response = vision_result.content

        if not response:
            if printer is not None:
                await printer.discard()
            await refund_access(service, user.id, access)
            await safe_answer(
                message,
                "❌ <b>Error analyzing the image.</b>\n\nPlease try again later.",
            )
            return

        saved = await service.add_message(
            chat_id=message.chat.id,
            user_id=user.id,
            role="assistant",
            content=response,
            model=settings["model"],
        )

        footer = format_timing(
            vision_result.elapsed,
            model=vision_result.model or settings["model"],
            tokens=vision_result.total_tokens,
            input_tokens=vision_result.input_tokens,
            output_tokens=vision_result.output_tokens,
            metadata=metadata_for_result(vision_result),
        )
        # No "Ask another model" button: re-asking needs the image attached.
        # The 📄/📝 export buttons still apply to the answer text.
        export_markup = get_answer_keyboard(
            export_id=saved.id if saved and config.enable_export else None,
            remember_id=saved.id if saved and mcp_write_available(user.id) else None,
        ) if _is_private(message) else None
        await deliver_answer(
            message,
            printer,
            response,
            footer,
            title_source=caption,
            reply_markup=export_markup,
            # A photo analysis describes a private image.
            allow_telegraph=False,
        )

        hint = guest_hint(access)
        if hint:
            await safe_answer(message, hint)
    except Exception:
        if access is not None:
            await refund_access(service, user.id, access)
        raise
    finally:
        await service.session.close()


# --- Vision -> generation pipeline ----------------------------------------


@stage("Analyzing photo for generation")
async def _handle_vision_and_generate(
    message: Message,
    *,
    photo_from: Message | None = None,
    question: str | None = None,
) -> None:
    """Analyze the attached photo with vision, then generate a new image.

    The vision model produces a detailed description of the reference image;
    that description and the user's prompt are combined for image generation.
    ``photo_from``/``question`` allow the reference to come from a replied-to
    photo while the prompt is the text of the triggering message.
    """
    user = message.from_user
    if user is None:
        return

    if question is not None:
        caption = question
    else:
        caption = strip_bot_mention(message.caption or "").strip()
    photo_msg = message if photo_from is None else photo_from
    origin = _photo_provenance(message, photo_from, user_id=user.id)
    service = await _open_registered(message)
    if service is None:
        return

    access: AccessResult | None = None
    try:
        access = await _consume_access(message, service)
        if access is None:
            return
        settings = await service.get_user_settings(user.id)

        if not is_vision_model(settings["model"]):
            await message.answer(
                "⚠️ <b>Image generation with a reference needs a vision model.</b>\n\n"
                f"Model <code>{html.escape(settings['model'])}</code> cannot "
                f"process images. Switch to a vision-capable model with /models.\n\n"
                "<b>Vision models</b> are marked 🖼️ in the list "
                "(for example <code>qwen3.8-max</code> or <code>qwen3.8-flash</code>)."
            )
            return

        photo = photo_msg.photo[-1]
        if photo.file_size and photo.file_size > config.max_photo_bytes:
            await refund_access(service, user.id, access)
            await safe_answer(
                message,
                f"⚠️ <b>The image is too large</b> "
                f"(limit {config.max_photo_bytes // (1024 * 1024)} MB).",
            )
            return
        file = await message.bot.get_file(photo.file_id)
        buffer = await message.bot.download_file(file.file_path)
        image_bytes = buffer.read()

        # Step 1: vision analysis
        await message.bot.send_chat_action(
            chat_id=message.chat.id, action=ChatAction.TYPING
        )
        await safe_answer(message, "🔍 <b>Analyzing the reference image…</b>")

        history = await service.get_history(message.chat.id, user_id=user.id)
        base_messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt_for(settings)},
            *history,
        ]

        async with waiting(message):
            vision_result = await ai_client.chat_with_image_result(
                text=VISION_FOR_GEN_PROMPT,
                image_bytes=image_bytes,
                messages=base_messages,
                model=settings["model"],
                temperature=0.3,
                max_tokens=1024,
            )
        vision_description = (vision_result.content or "").strip()
        if not vision_description:
            await refund_access(service, user.id, access)
            await safe_answer(message, "❌ <b>Could not analyze the reference image.</b>\n\nPlease try again.")
            return

        # Step 2: generate
        gen_prompt = generation_prompt(caption, vision_description)

        await service.add_message(
            chat_id=message.chat.id,
            user_id=user.id,
            role="user",
            content=_with_photo_provenance(
                origin,
                f"[Image->Generate] {caption}",
                body_is_untrusted=is_forwarded(message),
            ),
            image_url=photo.file_id,
            model=settings["model"],
        )

        await message.bot.send_chat_action(
            chat_id=message.chat.id, action=ChatAction.UPLOAD_PHOTO
        )
        await safe_answer(
            message,
            "🎨 <b>Generating an image based on the reference…</b>\n\n"
            f"<blockquote expandable>{html.escape(gen_prompt[:500])}</blockquote>",
        )

        async with waiting(message):
            result = await ai_client.generate_image_with_references(
                prompt=with_artist_persona(gen_prompt, settings["system_prompt"]),
                reference_images=[image_bytes],
            )
        gen_image, gen_url = result.data, result.url

        gen_caption = f"🎨 <i>{html.escape(caption[:900])}</i>"
        footer = format_timing(result.elapsed, model=config.image_model)
        if footer:
            gen_caption = f"{gen_caption}\n\n{html.escape(footer)}"

        if gen_image is not None:
            sent = await _safe_answer_photo(
                message,
                BufferedInputFile(gen_image, filename="generated.png"),
                gen_caption,
            )
        elif gen_url:
            sent = await _send_image_by_url(message, gen_url, gen_caption)
        else:
            sent = False
            await safe_answer(
                message,
                "❌ <b>Could not generate the image.</b>\n\n"
                "The prompt may have been rejected by moderation, or the image "
                "service / model is unavailable for your account.",
            )

        if sent:
            await service.add_message(
                chat_id=message.chat.id,
                user_id=user.id,
                role="assistant",
                content=f"[Generated from reference] {caption}",
                model=config.image_model,
            )
        else:
            await refund_access(service, user.id, access)

        hint = guest_hint(access)
        if hint:
            await safe_answer(message, hint)

    except Exception:
        if access is not None:
            await refund_access(service, user.id, access)
        raise
    finally:
        await service.session.close()


# --- Photo enhancement ----------------------------------------------------


async def _handle_enhance_photo(
    message: Message,
    *,
    photo_from: Message | None = None,
    question: str | None = None,
    operations: list[str] | None = None,
) -> None:
    """Improve the attached photo — on the server or with the neural network.

    In private chats the user is asked which path to take (the question
    itself consumes no quota; the answer arrives via the ``enh:`` callback).
    Groups — and private chats with generation switched off, where the
    neural option does not exist — get the fast, free server pipeline
    without prompting. No vision model is required for either path: the
    classifier already picked the operations, the server uses Pillow and
    the neural path talks to the image-synthesis API directly.
    """
    user = message.from_user
    if user is None:
        return

    if question is not None:
        caption = question
    else:
        caption = strip_bot_mention(message.caption or "").strip()
    photo_msg = message if photo_from is None else photo_from
    origin = _photo_provenance(message, photo_from, user_id=user.id)

    photo = photo_msg.photo[-1]
    if photo.file_size and photo.file_size > config.max_photo_bytes:
        await safe_answer(
            message,
            f"⚠️ <b>The image is too large</b> "
            f"(limit {config.max_photo_bytes // (1024 * 1024)} MB).",
        )
        return

    if _is_private(message) and config.enable_image_generation:
        # The neural option means the generation API: no question without it.
        _remember_pending_enhance(
            user.id,
            [photo.file_id],
            caption,
            operations or [],
            origin=origin,
            caption_tainted=is_forwarded(message),
        )
        await safe_answer(
            message, MSG_ENHANCE_CHOICE, reply_markup=get_enhance_choice_keyboard()
        )
        return

    try:
        file = await message.bot.get_file(photo.file_id)
        buffer = await message.bot.download_file(file.file_path)
        image_bytes = buffer.read()
    except Exception as exc:  # noqa: BLE001 - download failure is final
        logger.warning(
            "Could not download photo to enhance (%s)", type(exc).__name__
        )
        await safe_answer(
            message, "❌ <b>Could not download the photo.</b> Please try again."
        )
        return

    # Quota is consumed inside _run_enhancement (and refunded on failure).
    await _run_enhancement(
        message,
        user,
        [(photo.file_id, image_bytes)],
        caption,
        operations or [],
        via="server",
        origin=origin,
        caption_tainted=is_forwarded(message),
    )


@stage("Enhancing image")
async def _run_enhancement(
    target: Message,
    user: User,
    items: list[tuple[str, bytes]],
    caption: str,
    operations: list[str],
    *,
    via: str,
    origin: str | None = None,
    caption_tainted: bool = False,
) -> None:
    """Enhance one or more photos and deliver the results.

    Shared by the group path (``via="server"``, straight away) and by the
    private clarify-callback (``via`` comes from the pressed button).
    ``target`` is the message to answer into — the photo itself or the bot's
    clarify question. Quota is consumed here: check_access counts the
    request, refund_access gives it back when nothing could be delivered.
    """
    service = await _open_registered_user(user)
    access: AccessResult | None = None
    try:
        access = await check_access(service, user.id)
        if not access.allowed:
            await target.answer(access.message or get_random_themed_response())
            return

        settings = await service.get_user_settings(user.id)
        await service.add_message(
            chat_id=target.chat.id,
            user_id=user.id,
            role="user",
            content=_with_photo_provenance(
                origin,
                f"[Image→Enhance:{via} {len(items)}] {caption}",
                body_is_untrusted=caption_tainted,
            ),
            image_url=items[0][0],
            model=settings["model"],
        )

        await target.bot.send_chat_action(
            chat_id=target.chat.id, action=ChatAction.UPLOAD_PHOTO
        )

        done = 0
        for index, (file_id, image_bytes) in enumerate(items, 1):
            if via == "neural":
                async with waiting(target):
                    result = await ai_client.enhance_image_via_ai(
                        image_bytes, operations=operations, caption=caption
                    )
                data, url, elapsed = result.data, result.url, result.elapsed
                label = "🧠 <b>Enhanced by the neural network</b>"
                timing_model = config.image_model
            else:
                started = time.monotonic()
                data, applied = await enhance_image(image_bytes, operations)
                url = None
                elapsed = time.monotonic() - started
                label = "🔧 <b>Enhanced:</b> " + html.escape(", ".join(applied))
                timing_model = "Pillow"

            if data is None and url is None:
                logger.warning(
                    "Enhance (%s) failed for photo %s of %s", via, index, file_id
                )
                continue

            photo_caption = (
                f"({index}/{len(items)}) {label}" if len(items) > 1 else label
            )
            footer = format_timing(elapsed, model=timing_model)
            if footer:
                photo_caption = f"{photo_caption}\n\n{html.escape(footer)}"

            if data is not None:
                filename = "enhanced.png" if data[:4] == b"\x89PNG" else "enhanced.jpg"
                sent = await _safe_answer_photo(
                    target,
                    BufferedInputFile(data, filename=filename),
                    photo_caption,
                )
            else:
                sent = await _send_image_by_url(target, url or "", photo_caption)
            if sent:
                done += 1

        if done == 0:
            await refund_access(service, user.id, access)
            await safe_answer(
                target,
                "❌ <b>Could not enhance the image.</b>\n\n"
                "The file may be damaged or in an unsupported format, or the "
                "image service is temporarily unavailable.",
            )
            return

        await service.add_message(
            chat_id=target.chat.id,
            user_id=user.id,
            role="assistant",
            content=f"[Enhanced via {via}] {caption}",
            model=settings["model"],
        )

        hint = guest_hint(access)
        if hint:
            await safe_answer(target, hint)

    except Exception:
        if access is not None:
            await refund_access(service, user.id, access)
        raise
    finally:
        await service.session.close()


# --- Album (media group) handling ----------------------------------------


async def _handle_album_photo(message: Message) -> None:
    """Collect photos from a media group and process the album once complete."""
    group_id = str(message.media_group_id)
    key = _album_key(message.chat.id, group_id)

    photo = message.photo[-1]
    now = time.monotonic()
    sender = getattr(message, "from_user", None)
    sender_id = sender.id if sender is not None else 0

    # Authorization comes before any download. A denied album still gets one
    # explanation after collection, but no bytes are fetched.
    allowed, denial = await _album_access_allowed(sender_id)
    if not allowed:
        async with _album_lock:
            existing = _album_images.get(key)
            if existing is not None:
                if existing.get("denied"):
                    existing["last"] = now
                return
            _album_images[key] = {
                "denied": True,
                "images": [],
                "message": message,
                "last": now,
                "user_id": sender_id,
            }
        await asyncio.sleep(_ALBUM_COLLECT_SECONDS)
        async with _album_lock:
            _album_images.pop(key, None)
            _album_total_bytes.pop(key, None)
            _album_download_bytes.pop(key, None)
        if denial:
            await safe_answer(message, denial)
        return

    declared = max(0, photo.file_size or 0)
    # Неизвестный размер требует максимального резерва. При заниженном размере
    # bounded sink отклоняет файл, а не выделяет память сверх резерва.
    reserve = declared or config.max_photo_bytes
    notice = None
    async with _album_lock:
        entry = _album_images.get(key)
        if entry is None:
            same_user = sum(
                1
                for entry in _album_images.values()
                if entry.get("user_id") == sender_id
            )
            if (
                len(_album_images) >= _ALBUM_MAX_CONCURRENT
                or same_user >= _ALBUM_MAX_PER_USER
                or _album_bytes_in_flight() + 2 * reserve > _ALBUM_MAX_TOTAL_BYTES
            ):
                notice = _ALBUM_BUDGET_NOTICE
            else:
                entry = _album_images[key] = {
                    "images": [],
                    "message": message,
                    "last": now,
                    "user_id": sender_id,
                    "pending": 0,
                    # Пост канала может прийти текстом и альбомом отдельно:
                    # только у пересланного поста текст сливается с фото.
                    "channel_post": _is_forwarded_post(message),
                }
                _album_total_bytes[key] = 0
        if notice is None and entry is not None:
            if entry.get("processing"):
                notice = _ALBUM_BUDGET_NOTICE
            elif reserve > config.max_photo_bytes:
                notice = (
                    "⚠️ <b>Image too large.</b> Maximum size per image is "
                    f"{config.max_photo_bytes // (1024 * 1024)} MB."
                )
            elif _album_total_bytes.get(key, 0) + reserve > config.max_album_bytes:
                notice = (
                    "⚠️ <b>Album size limit reached.</b> The maximum total is "
                    f"{config.max_album_bytes // (1024 * 1024)} MB."
                )
            elif (
                _album_bytes_in_flight() + 2 * reserve > _ALBUM_MAX_TOTAL_BYTES
                or len(entry["images"]) + entry.get("pending", 0) >= _ALBUM_MAX_PHOTOS
            ):
                notice = _ALBUM_BUDGET_NOTICE
            if not entry.get("processing"):
                entry["last"] = now
            # Пачка пересланных сообщений хранит весь текст в extra_text:
            # подпись отдельного фото не должна подменить якорь и продублировать его.
            if (
                not entry.get("merged_text")
                and not entry["message"].caption
                and message.caption
            ):
                entry["message"] = message
            if notice is None:
                entry["pending"] = entry.get("pending", 0) + 1
                _album_total_bytes[key] = _album_total_bytes.get(key, 0) + reserve
                _album_download_bytes[key] = _album_download_bytes.get(key, 0) + reserve

    if notice is not None:
        await safe_answer(message, notice)
        if entry is None or entry.get("processing"):
            return
    else:
        image_bytes = None
        try:
            with _AlbumBuffer(reserve) as buffer:
                file = await message.bot.get_file(photo.file_id)
                await message.bot.download_file(file.file_path, destination=buffer)
                image_bytes = buffer.getvalue()
        except _AlbumSizeExceeded:
            await safe_answer(
                message,
                "⚠️ <b>Image size exceeds the reserved limit.</b> Please send the photo again.",
            )
        except Exception as exc:  # noqa: BLE001 - download failure is final
            logger.warning(
                "Could not download album photo %s (%s)",
                photo.file_id,
                type(exc).__name__,
            )
        finally:
            # Буфер уже закрыт. Отмена тоже возвращает резерв, но только после
            # освобождения памяти загрузки; cleanup не удаляет pending-записи.
            async with _album_lock:
                _album_total_bytes[key] -= reserve
                _album_download_bytes[key] -= reserve
                if not _album_download_bytes[key]:
                    _album_download_bytes.pop(key)
                entry["pending"] -= 1
                if image_bytes:
                    entry["images"].append((photo.file_id, image_bytes))
                    _album_total_bytes[key] += len(image_bytes)
                image_bytes = None  # Только entry владеет буфером во время ожидания.
                entry["last"] = time.monotonic()
                if not entry["pending"] and not entry["images"]:
                    _album_images.pop(key, None)
                    _album_total_bytes.pop(key, None)

    await asyncio.sleep(_ALBUM_COLLECT_SECONDS)
    await asyncio.sleep(0)  # yield to let other album handlers update the entry

    async with _album_lock:
        entry = _album_images.get(key)
        if (
            entry is None or entry.get("pending") or entry.get("processing")
            or time.monotonic() - entry["last"] < _ALBUM_COLLECT_SECONDS
        ):
            return
        entry["processing"] = True
        images: list[tuple[str, bytes]] = entry.pop("images", [])
        # Текст пересланного поста, пришедший отдельным сообщением, уже здесь.
        extra_text: list[str] = entry.pop("extra_text", [])
        first_message: Message = entry["message"]

    try:
        if images:
            await _guarded(
                first_message, lambda m: _process_album(m, images, extra_text)
            )
    finally:
        images.clear()
        image_bytes = None
        async with _album_lock:
            _album_images.pop(key, None)
            _album_total_bytes.pop(key, None)


@tracked("Photo album")
@stage("Analyzing album")
async def _process_album(
    message: Message,
    images: list[tuple[str, bytes]],
    extra_text: list[str] | None = None,
) -> None:
    """Process a collected album: vision analysis, generation or enhancement."""
    user = message.from_user
    if user is None:
        return
    if not _is_addressed(message):
        return

    caption = strip_bot_mention(message.caption or "")
    # Текст пересланного поста мог прийти отдельным сообщением: дополняем
    # подпись, чтобы один анализ видел и все картинки, и весь текст.
    extra = [part.strip() for part in (extra_text or []) if part.strip()]
    if extra:
        caption = "\n\n".join(part for part in [caption, *extra] if part)
    quoted_context = _describe_reply_context(message)

    service = await _open_registered(message)
    if service is None:
        return

    access: AccessResult | None = None
    try:
        access = await _consume_access(message, service)
        if access is None:
            return
        settings = await service.get_user_settings(user.id)
        image_origin = _photo_provenance(message, None, user_id=user.id)
        # Taint задаёт происхождение: пересланная часть пачки подставляет свой
        # forward_origin в прокси, свой текст в пачке остаётся доверенным.
        caption_tainted = is_forwarded(message)

        # Detect intent via AI before processing (safe: defaults to 'analyze').
        # Подпись пересланного альбома — чужой текст, классификатор не зовём.
        intent, enhance_ops = "analyze", []
        if (
            caption
            and not caption_tainted
            and not has_quote(message)
            and await service.consume_photo_intent_budget(user.id)
        ):
            intent, enhance_ops = await detect_intent(caption, settings["model"])
            # Log the decision only: the caption is user content.
            logger.info("Album intent: %s %s", intent, " ".join(enhance_ops))

        # Enhancement runs locally: it needs neither a vision model nor
        # the generation service, so only the other paths check for vision.
        wants_gen = intent == "generate" and config.enable_image_generation
        if intent != "enhance" and not is_vision_model(settings["model"]):
            await message.answer(MSG_NO_VISION.format(model=html.escape(settings["model"])))
            return

        valid = [(fid, img) for fid, img in images if len(img) <= config.max_photo_bytes]
        valid_images = [img for _, img in valid]
        if len(valid_images) < len(images):
            await safe_answer(
                message,
                f"⚠️ <b>{len(images) - len(valid_images)} image(s) too large</b> "
                f"(limit {config.max_photo_bytes // (1024 * 1024)} MB). Skipped.",
            )
        if not valid_images:
            await refund_access(service, user.id, access)
            return

        await message.bot.send_chat_action(
            chat_id=message.chat.id, action=ChatAction.TYPING
        )

        if wants_gen:
            # Album -> generation
            await safe_answer(
                message,
                f"🔍🎨 <b>Analyzing {len(valid_images)} reference image(s) and generating…</b>",
            )

            history = await service.get_history(message.chat.id, user_id=user.id)
            base_messages: list[dict[str, Any]] = [
                {"role": "system", "content": system_prompt_for(settings)},
                *history,
            ]

            descriptions: list[str] = []
            for i, img in enumerate(valid_images, 1):
                async with waiting(message):
                    vis = await ai_client.chat_with_image_result(
                        text=VISION_FOR_GEN_PROMPT,
                        image_bytes=img,
                        messages=base_messages,
                        model=settings["model"],
                        temperature=0.3,
                        max_tokens=512,
                    )
                desc = (vis.content or "").strip()
                if desc:
                    descriptions.append(f"Image {i}: {desc}")

            if not descriptions:
                await refund_access(service, user.id, access)
                await safe_answer(message, "❌ Could not analyze the reference images.")
                return

            combined_desc = "\n\n".join(descriptions)
            gen_prompt = generation_prompt(
                caption or "Generate an image inspired by these references",
                combined_desc,
            )

            await service.add_message(
                chat_id=message.chat.id,
                user_id=user.id,
                role="user",
                content=_with_photo_provenance(
                    image_origin,
                    f"[Album->Generate {len(valid_images)} images] {caption}",
                    body_is_untrusted=caption_tainted,
                ),
                model=settings["model"],
            )

            await message.bot.send_chat_action(
                chat_id=message.chat.id, action=ChatAction.UPLOAD_PHOTO
            )
            async with waiting(message):
                result = await ai_client.generate_image_with_references(
                    prompt=with_artist_persona(gen_prompt, settings["system_prompt"]),
                    reference_images=valid_images,
                )
            gen_image, gen_url = result.data, result.url

            gen_caption = f"🎨 <i>{html.escape((caption or 'Generated image')[:900])}</i>"
            footer = format_timing(result.elapsed, model=config.image_model)
            if footer:
                gen_caption = f"{gen_caption}\n\n{html.escape(footer)}"

            sent = False
            if gen_image is not None:
                sent = await _safe_answer_photo(
                    message,
                    BufferedInputFile(gen_image, filename="generated.png"),
                    gen_caption,
                )
            elif gen_url:
                sent = await _send_image_by_url(message, gen_url, gen_caption)

            if sent:
                await service.add_message(
                    chat_id=message.chat.id,
                    user_id=user.id,
                    role="assistant",
                    content=f"[Generated from {len(valid_images)} references] {caption}",
                    model=config.image_model,
                )
            else:
                await refund_access(service, user.id, access)
                await safe_answer(message, "❌ <b>Could not generate the image.</b>")
        elif intent == "enhance":
            # Album -> enhancement. In private chats ask first: server or
            # neural? The consumed quota is refunded and re-charged when the
            # user presses a button (the photos' file ids stay fetchable).
            if _is_private(message) and config.enable_image_generation:
                _remember_pending_enhance(
                    user.id,
                    [fid for fid, _ in valid],
                    caption,
                    enhance_ops,
                    origin=image_origin,
                    caption_tainted=caption_tainted,
                )
                await refund_access(service, user.id, access)
                await safe_answer(
                    message,
                    MSG_ENHANCE_CHOICE,
                    reply_markup=get_enhance_choice_keyboard(),
                )
                return

            await safe_answer(
                message,
                f"🖥️ <b>Enhancing {len(valid_images)} image(s) on the server…</b>",
            )
            await service.add_message(
                chat_id=message.chat.id,
                user_id=user.id,
                role="user",
                content=_with_photo_provenance(
                    image_origin,
                    f"[Album→Enhance {len(valid_images)} images] {caption}",
                    body_is_untrusted=caption_tainted,
                ),
                model=settings["model"],
            )

            done = 0
            for index, img in enumerate(valid_images, 1):
                enhanced, applied = await enhance_image(img, enhance_ops)
                if not enhanced:
                    await safe_answer(
                        message, f"⚠️ <b>Image {index} could not be processed.</b>"
                    )
                    continue
                photo_caption = (
                    f"🔧 <b>Enhanced {index}/{len(valid_images)}:</b> "
                    + html.escape(", ".join(applied))
                )
                filename = (
                    "enhanced.png" if enhanced[:4] == b"\x89PNG" else "enhanced.jpg"
                )
                if not await _safe_answer_photo(
                    message, BufferedInputFile(enhanced, filename=filename), photo_caption
                ):
                    break
                done += 1

            if done == 0:
                await refund_access(service, user.id, access)
                await safe_answer(message, "❌ <b>Could not process the images.</b>")
                return
            await service.add_message(
                chat_id=message.chat.id,
                user_id=user.id,
                role="assistant",
                content=f"[Enhanced {done} images] {caption}",
                model=settings["model"],
            )
        else:
            # Album -> vision analysis
            await safe_answer(
                message,
                f"🔍 <b>Analyzing {len(valid_images)} image(s)…</b>",
            )

            history = await service.get_history(message.chat.id, user_id=user.id)
            base_messages = [
                {"role": "system", "content": system_prompt_for(settings)},
                *history,
            ]

            album_text = caption or f"Describe these {len(valid_images)} images."
            if caption_tainted and caption:
                album_text = (
                    f"{image_origin}\n{wrap_untrusted('photo', caption)}"
                    if image_origin
                    else wrap_untrusted("photo", caption)
                )
            if quoted_context:
                album_text = f"{quoted_context}\n\n---\n\n{album_text}"
            if quoted_context or (caption_tainted and caption):
                apply_untrusted_hint(base_messages)

            full_messages = [dict(entry) for entry in base_messages]
            content_parts: list[dict[str, Any]] = [
                {"type": "text", "text": album_text}
            ]
            for img in valid_images:
                content_parts.append({
                    "type": "image_url",
                    "image_url": {"url": _image_data_url(img)},
                })
            full_messages.append({"role": "user", "content": content_parts})

            history_body = f"[Album {len(valid_images)} images] {caption}"
            if quoted_context:
                history_body = f"{history_body}\n{quoted_context}"
            await service.add_message(
                chat_id=message.chat.id,
                user_id=user.id,
                role="user",
                content=_with_photo_provenance(
                    image_origin,
                    history_body,
                    body_is_untrusted=caption_tainted,
                ),
                model=settings["model"],
            )

            async with waiting(message):
                album_result = await ai_client.chat_completion_result(
                    full_messages,
                    model=settings["model"],
                    temperature=settings["temperature"],
                    max_tokens=settings["max_tokens"],
                    require_vision=True,
                    public=True,
                )
            response = album_result.content or ""

            if not response:
                await refund_access(service, user.id, access)
                await safe_answer(message, "❌ <b>Error analyzing the images.</b>")
                return

            saved = await service.add_message(
                chat_id=message.chat.id,
                user_id=user.id,
                role="assistant",
                content=response,
                model=settings["model"],
            )

            footer = format_timing(
                album_result.elapsed,
                model=album_result.model or settings["model"],
                tokens=album_result.total_tokens,
                input_tokens=album_result.input_tokens,
                output_tokens=album_result.output_tokens,
                metadata=metadata_for_result(album_result),
            )
            await deliver_answer(
                message,
                None,
                response,
                footer,
                title_source=caption,
                # Album analysis is private image content.
                reply_markup=get_answer_keyboard(
                    export_id=saved.id if saved and config.enable_export else None,
                    remember_id=saved.id if saved and mcp_write_available(user.id) else None,
                ) if _is_private(message) else None,
                allow_telegraph=False,
            )

        hint = guest_hint(access)
        if hint:
            await safe_answer(message, hint)

    except Exception:
        if access is not None:
            await refund_access(service, user.id, access)
        raise
    finally:
        await service.session.close()


# --- Enhance choice callbacks ----------------------------------------------


@router.callback_query(F.data.startswith("enh:"))
@tracked("Photo enhancement")
async def cb_enhance_choice(callback: CallbackQuery) -> None:
    """Finish a private enhance request after the server/neural choice.

    The photo is re-downloaded from the stored ``file_id`` (still valid
    after the question), quota is consumed now — not when the question was
    asked — and the chosen pipeline runs via the shared enhancement flow.
    """
    if callback.data is None or callback.from_user is None or callback.message is None:
        await safe_answer_callback(callback)
        return
    via = "neural" if callback.data == "enh:ai" else "server"

    entry = _pop_pending_enhance(callback.from_user.id)
    if entry is None:
        await safe_answer_callback(
            callback,
            "This enhance request has expired — please send the photo again.",
            show_alert=True,
        )
        return

    await safe_answer_callback(
        callback,
        "🧠 Enhancing with the neural network…"
        if via == "neural"
        else "🖥️ Enhancing on the server…",
    )
    origin = callback.message
    await safe_edit_text(
        origin,
        "🧠 <b>Enhancing with the neural network…</b>"
        if via == "neural"
        else "🖥️ <b>Enhancing on the server…</b>",
    )

    with limits.slot(callback.from_user.id) as granted:
        if not granted:
            await safe_answer(origin, limits.BUSY_MESSAGE)
            return

        items: list[tuple[str, bytes]] = []
        for file_id in entry["file_ids"]:
            try:
                file = await origin.bot.get_file(file_id)
                buffer = await origin.bot.download_file(file.file_path)
                items.append((str(file_id), buffer.read()))
            except Exception as exc:  # noqa: BLE001 - download failure is final
                logger.warning(
                    "Could not re-download pending photo %s (%s)",
                    file_id,
                    type(exc).__name__,
                )
        if not items:
            await safe_answer(
                origin,
                "❌ <b>Could not fetch the photo anymore.</b> Please resend it.",
            )
            return

        await _run_enhancement(
            origin,
            callback.from_user,
            items,
            str(entry["caption"]),
            list(entry["operations"]),
            via=via,
            origin=entry.get("origin"),
            caption_tainted=bool(entry.get("caption_tainted")),
        )


# --- "Ask another model" callbacks -----------------------------------------


@router.callback_query(F.data == "askother")
async def cb_ask_other_model(callback: CallbackQuery) -> None:
    """Offer the model picker to re-ask the last question once."""
    if callback.from_user is None or callback.message is None:
        await safe_answer_callback(callback)
        return

    origin = callback.message
    if not _is_private(origin):
        await safe_answer_callback(
            callback, "⚠️ This button works in private chats only.", show_alert=True
        )
        return

    question = _last_questions.get(origin.chat.id)
    if not question:
        await safe_answer_callback(
            callback,
            "⚠️ I cannot find your previous question here — please ask it again.",
            show_alert=True,
        )
        return

    await safe_answer_callback(callback, "Choose a model")
    preview = question if len(question) <= 200 else question[:200] + "…"
    await origin.answer(
        "🤖 <b>Ask the same question with another model:</b>\n\n"
        f"<blockquote>{html.escape(preview)}</blockquote>\n\n"
        "The question is re-asked once; your default model stays unchanged.",
        reply_markup=get_resend_model_keyboard(),
    )


@router.callback_query(F.data.startswith("resend:"))
@tracked("Retry with another model")
async def cb_resend_with_model(callback: CallbackQuery) -> None:
    """Re-send the stored last question to the chosen model (one-time)."""
    if callback.data is None or callback.from_user is None or callback.message is None:
        await safe_answer_callback(callback)
        return

    model_id = callback.data.split(":", 1)[1]
    origin = callback.message
    if not _is_private(origin):
        await safe_answer_callback(
            callback, "⚠️ This button works in private chats only.", show_alert=True
        )
        return

    available = {m["id"]: m["name"] for m in ai_client.available_models()}
    if model_id not in available:
        await safe_answer_callback(
            callback, "⚠️ This model is not available for your account.", show_alert=True
        )
        return

    question = _last_questions.get(origin.chat.id)
    if not question:
        await safe_answer_callback(
            callback,
            "⚠️ I cannot find your previous question here — please ask it again.",
            show_alert=True,
        )
        return

    await safe_answer_callback(callback, f"Asking {available[model_id]}…")
    await safe_edit_text(
        origin,
        "🔀 <b>Re-asking with</b> "
        f"<code>{html.escape(available[model_id])}</code>…",
    )

    with limits.slot(callback.from_user.id) as granted:
        if not granted:
            await safe_answer(origin, limits.BUSY_MESSAGE)
            return
        service = await _open_registered_user(callback.from_user)
        access: AccessResult | None = None
        try:
            access = await check_access(service, callback.from_user.id)
            if not access.allowed:
                await origin.answer(access.message or get_random_themed_response())
                return
            await _answer_with_ai(
                origin,
                service,
                question,
                access,
                user=callback.from_user,
                model_override=model_id,
            )
        except Exception:
            if access is not None:
                await refund_access(service, callback.from_user.id, access)
            raise
        finally:
            await service.session.close()


# --- Token-limit retry callbacks -------------------------------------------


async def _rerun_with_limit(callback: CallbackQuery, *, raise_limit: bool) -> None:
    """Re-ask the stored last question after a token-limit answer.

    ``raise_limit`` re-asks with the answer limit raised by 50% of the usual
    one (each further press adds another 50% while the question is the same);
    the short mode appends the concise-answer instruction to the system
    prompt. Both consume one quota unit like a new question; the stored
    settings are not modified.
    """
    if callback.from_user is None or callback.message is None:
        await safe_answer_callback(callback)
        return
    origin = callback.message
    if not _is_private(origin):
        await safe_answer_callback(
            callback, "⚠️ This button works in private chats only.", show_alert=True
        )
        return

    question = _last_questions.get(origin.chat.id)
    if not question:
        await safe_answer_callback(
            callback,
            "⚠️ I cannot find your previous question here — please ask it again.",
            show_alert=True,
        )
        return

    if raise_limit:
        await safe_answer_callback(callback, "Raising the answer limit…")
        await safe_edit_text(
            origin, "📏 <b>Re-asking with a raised answer limit…</b>"
        )
    else:
        await safe_answer_callback(callback, "Asking for a shorter answer…")
        await safe_edit_text(
            origin, "✂️ <b>Asking the model to answer concisely…</b>"
        )

    with limits.slot(callback.from_user.id) as granted:
        if not granted:
            await safe_answer(origin, limits.BUSY_MESSAGE)
            return
        service = await _open_registered_user(callback.from_user)
        access: AccessResult | None = None
        try:
            access = await check_access(service, callback.from_user.id)
            if not access.allowed:
                await origin.answer(access.message or get_random_themed_response())
                return
            max_tokens_override = None
            if raise_limit:
                settings = await service.get_user_settings(callback.from_user.id)
                max_tokens_override = _next_raise_limit(
                    origin.chat.id, question, int(settings["max_tokens"])
                )
            await _answer_with_ai(
                origin,
                service,
                question,
                access,
                user=callback.from_user,
                max_tokens_override=max_tokens_override,
                concise=not raise_limit,
            )
        except Exception:
            if access is not None:
                await refund_access(service, callback.from_user.id, access)
            raise
        finally:
            await service.session.close()


@router.callback_query(F.data == "limit:raise")
@tracked("Raise answer limit")
async def cb_raise_answer_limit(callback: CallbackQuery) -> None:
    """Re-ask the last question with the answer limit raised by 50%."""
    await _rerun_with_limit(callback, raise_limit=True)


@router.callback_query(F.data == "limit:short")
@tracked("Ask for a shorter answer")
async def cb_shorter_answer(callback: CallbackQuery) -> None:
    """Re-ask the last question with a concise-answer instruction."""
    await _rerun_with_limit(callback, raise_limit=False)


# --- File download callbacks -----------------------------------------------


@router.callback_query(F.data.startswith("fdl:"))
@tracked("Download file")
async def cb_download_file(callback: CallbackQuery) -> None:
    """Повторно отправить файл из последнего ответа по сохранённому file_id.

    Байты не хранятся: в кэше только имя и file_id (24 часа). Callback несёт
    ``fdl:<token>:<index>``: несовпадение токена значит, что чат уже получил
    новую пачку, и кнопка старого ответа не должна переотправлять чужой файл.
    Кнопки живут в том чате, куда файлы уже были отправлены, поэтому личка и
    группа обрабатываются одинаково. Ответ на callback ровно один — после
    попытки отправки.
    """
    try:
        _, token, index = str(callback.data).split(":", 2)
        token, index = int(token), int(index)
    except ValueError:
        await safe_answer_callback(callback)
        return
    if callback.message is None:
        await safe_answer_callback(callback)
        return

    chat_id = callback.message.chat.id
    entry = _pending_files.get(chat_id)
    if entry is None or entry["expires"] < time.monotonic():
        _pending_files.pop(chat_id, None)
        await safe_answer_callback(
            callback,
            "⚠️ This file is no longer available — ask the bot to send it again.",
            show_alert=True,
        )
        return
    if entry["token"] != token:
        await safe_answer_callback(
            callback,
            "⚠️ This file is no longer available — ask the bot to send it again.",
            show_alert=True,
        )
        return

    files: list[tuple[str, str]] = entry["files"]
    if not 0 <= index < len(files):
        await safe_answer_callback(callback)
        return

    name, file_id = files[index]
    if await _answer_document_with_retry(callback.message, file_id, label=name) is None:
        await safe_answer_callback(
            callback, "⚠️ Could not send the file right now.", show_alert=True
        )
        return
    await safe_answer_callback(callback, f"Sent {name}")


@router.edited_message(F.rich_message | (F.text & ~F.text.startswith("/")))
async def handle_edited_text(message: Message) -> None:
    """Handle a user editing an already-sent question.

    The answer above was produced from the previous version of the message, so
    silently accepting the edit would desynchronise the visible conversation
    from the stored context. Editing does **not** consume quota: the user is
    told about it and the remembered question is refreshed so the
    "ask another model" button re-asks the edited text.

    Notices are rate-limited per chat: repeated edits must not turn into a
    flood of bot messages.
    """
    user = message.from_user
    raw_text = message_text(message)
    if user is None or (not raw_text and not has_quote(message)):
        return
    if not _is_addressed(message):
        return

    text = strip_bot_mention(raw_text)
    if not text and has_quote(message):
        text = DEFAULT_QUOTE_QUESTION
    if not text:
        return

    private = _is_private(message)
    if private:
        _remember_question(message.chat.id, _with_quoted_context(message, text))

    if not _edit_notice_allowed(message.chat.id):
        return

    note = (
        "✏️ <b>Message edited.</b>\n\n"
        "The answer above was based on the previous version. "
        "Send the text again to get an answer to the new version."
    )
    if private and config.enable_ask_other_model:
        note += " Or use the button below to re-ask it."
    await safe_answer(message, note, reply_markup=_retry_markup(message))


@router.message(F.text.startswith("/"))
async def handle_unknown_command(message: Message) -> None:
    """Answer an unknown command instead of dropping it silently.

    This router is registered last, so every real command has already been
    matched by the time we get here. In groups the bot reacts only when the
    command explicitly targets it (``/foo@thisbot``), to stay quiet about other
    bots' commands.
    """
    if message.from_user is None or not message.text:
        return

    first = message.text.strip().split()[0] if message.text.strip() else ""
    if message.chat.type != ChatType.PRIVATE:
        username = get_bot_username()
        if not username or f"@{username.lower()}" not in first.lower():
            return

    command = first.split("@")[0]
    await safe_answer(
        message,
        f"🤔 <b>Unknown command</b> <code>{html.escape(command[:32])}</code>\n\n"
        "See /help for the list of available commands.",
    )
