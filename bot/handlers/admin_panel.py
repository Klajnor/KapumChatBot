"""Inline-keyboard admin menu: access levels, per-user limits and settings.

Opened with ``/admin``. Every button is a callback ``adm:<action>[:<id>[:<arg>]]``
and is re-checked against the *live* admin list, so a forged callback or a
demoted admin's old menu cannot change anything.

Levels: guest < user (whitelisted) < admin < owner (``OWNER_IDS``). Admins manage
guests and users; only owners promote/demote admins. Owners and other admins
cannot be limited or blocked by an admin.

No destructive action happens on a single tap: per-user settings (limit, usage,
model) go through an Apply screen, while promoting/demoting admins, granting or
revoking access, blocking and removing a digest channel require the typed
``CONFIRM`` word.
"""

from __future__ import annotations

import asyncio
import html
import logging
from types import SimpleNamespace
from typing import Any

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.bot import bot, get_bot_id
from bot.config import config
from bot.handlers.admin import (
    _clean_display_name,
    _fetch_profile,
    _name_html,
    _resolve_target,
)
from bot.handlers.tasks import cb_tasks
from bot.services import db_stats, digest, thinking, updater
from bot.services.documents import decode_text_bytes, detect_file_type
from bot.services.personal_address import normalize_personal_address
from bot.services.rich import send_rich
from bot.services.telegram_utils import (
    safe_answer_callback,
    safe_delete,
    safe_edit_text,
)
from bot.services.usage_report import MAX_PANEL_ROWS, table_html, table_markdown
from bot.services.user_service import user_service

logger = logging.getLogger(__name__)

router = Router()

PER_PAGE = 8
MAX_LIMIT = 100_000

_LEVEL_ICON = {"owner": "👑", "admin": "🛡", "user": "✅", "guest": "👤", "blocked": "🚫"}
_LEVEL_TITLE = {
    "owner": "Owner",
    "admin": "Admin",
    "user": "User",
    "guest": "Guest",
    "blocked": "Blocked",
}
_FILTERS = {  # key -> (button label, levels shown; None = all)
    "a": ("All", None),
    "u": ("Users", {"user"}),
    "g": ("Guests", {"guest"}),
    "b": ("Blocked", {"blocked"}),
    "m": ("Admins", {"admin", "owner"}),
}

# Per-admin menu state (in memory: a restart just closes the menu context).
_view: dict[int, tuple[str, int]] = {}  # admin -> (list filter, page)
_awaiting: dict[int, tuple[str, int | None]] = {}  # admin -> (kind, target id)
# Digest test: admin -> messages collected so far and the status message to update.
_test_state: dict[int, dict[str, Any]] = {}

# Reset-to-default and security-critical buttons apply only after this word is typed
# back (case-sensitive): a single tap must never grant or revoke access.
CONFIRM_WORD = "CONFIRM"


# --- Helpers ---------------------------------------------------------------


def _is_admin_cb(callback: CallbackQuery) -> bool:
    return callback.from_user is not None and config.is_admin(callback.from_user.id)


def _is_private_cb(callback: CallbackQuery) -> bool:
    """Admin screens live in a DM; a callback from a group is refused."""
    message = callback.message
    chat = getattr(message, "chat", None)
    return getattr(chat, "type", None) == "private"


def _can_manage(actor_id: int, level: str) -> bool:
    """May ``actor_id`` change a user who currently has ``level``?"""
    if level == "owner":
        return False
    if level == "admin":
        return config.is_owner(actor_id)
    return True


def _label(row: dict[str, Any]) -> str:
    name = _name_html(row["first_name"], row["last_name"], row["username"], "")
    return name or "unknown"


def _plain_label(row: dict[str, Any]) -> str:
    name = " ".join(
        part
        for part in (
            _clean_display_name(row["first_name"], limit=24),
            _clean_display_name(row["last_name"], limit=24),
        )
        if part
    )
    username = _clean_display_name(row["username"], limit=24)
    if username:
        name = f"{name} @{username}".strip()
    return (name or "unknown")[:24]


async def _show(
    callback: CallbackQuery, text: str, markup: InlineKeyboardMarkup
) -> None:
    await safe_edit_text(callback.message, text, reply_markup=markup)


async def _find(service: Any, telegram_id: int) -> dict[str, Any]:
    for row in await service.list_known_users():
        if row["telegram_id"] == telegram_id:
            return row
    return {
        "telegram_id": telegram_id,
        "level": await service.get_level(telegram_id),
        "username": None,
        "first_name": None,
        "last_name": None,
    }


# --- Screens ---------------------------------------------------------------


def _home_markup(actor_id: int | None = None) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="👥 Users", callback_data="adm:list:a:0")
    b.button(text="📊 Statistics", callback_data="adm:stats")
    b.button(text="➕ Add user", callback_data="adm:add")
    b.button(text="📰 Digest", callback_data="adm:dg")
    owner = actor_id is not None and config.is_owner(actor_id)
    if owner:
        b.button(text="🧠 Thinking", callback_data="adm:th")
        b.button(text="🗄 Database", callback_data="adm:db")
        b.button(text="🔄 Updates", callback_data="adm:upd")
    b.button(text="🔄 Tasks", callback_data="adm:tasks")
    b.button(text="✖ Close", callback_data="adm:close")
    if owner:
        b.adjust(2, 2, 2, 1, 1, 1)
    else:
        b.adjust(2, 2, 1, 1)
    return b.as_markup()


async def _home_text() -> str:
    async with user_service() as service:
        rows = await service.list_known_users()
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["level"]] = counts.get(row["level"], 0) + 1
    return (
        "🛠 <b>Admin menu</b>\n\n"
        f"👑 Owners: <b>{counts.get('owner', 0)}</b>  "
        f"🛡 Admins: <b>{counts.get('admin', 0)}</b>\n"
        f"✅ Users: <b>{counts.get('user', 0)}</b>  "
        f"👤 Guests: <b>{counts.get('guest', 0)}</b>  "
        f"🚫 Blocked: <b>{counts.get('blocked', 0)}</b>\n\n"
        f"📊 Default daily limit: <b>{config.daily_limit}</b> "
        "(<code>DAILY_LIMIT</code>); each user can get a personal one.\n"
        "Pick <b>Users</b> to open a card and manage limits, access and model."
    )


async def _render_list(admin_id: int, flt: str, page: int) -> tuple[str, InlineKeyboardMarkup]:
    flt = flt if flt in _FILTERS else "a"
    levels = _FILTERS[flt][1]
    async with user_service() as service:
        rows = await service.list_known_users()
    order = {"owner": 0, "admin": 1, "user": 2, "blocked": 3, "guest": 4}
    rows = [r for r in rows if levels is None or r["level"] in levels]
    rows.sort(key=lambda r: order[r["level"]])

    pages = max(1, (len(rows) + PER_PAGE - 1) // PER_PAGE)
    page = max(0, min(page, pages - 1))
    _view[admin_id] = (flt, page)

    b = InlineKeyboardBuilder()
    for key, (title, _) in _FILTERS.items():
        mark = "• " if key == flt else ""
        b.button(text=f"{mark}{title}", callback_data=f"adm:list:{key}:0")
    b.adjust(len(_FILTERS))

    for row in rows[page * PER_PAGE : (page + 1) * PER_PAGE]:
        b.row(
            _button(
                f"{_LEVEL_ICON[row['level']]} {_plain_label(row)} · {row['telegram_id']}",
                f"adm:u:{row['telegram_id']}",
            )
        )

    nav = InlineKeyboardBuilder()
    if page > 0:
        nav.button(text="◀", callback_data=f"adm:list:{flt}:{page - 1}")
    nav.button(text=f"{page + 1}/{pages}", callback_data="adm:noop")
    if page < pages - 1:
        nav.button(text="▶", callback_data=f"adm:list:{flt}:{page + 1}")
    b.attach(nav)
    b.row(_button("🏠 Menu", "adm:home"), _button("➕ Add user", "adm:add"))

    text = f"👥 <b>{_FILTERS[flt][0]}</b> — {len(rows)} total"
    if not rows:
        text += "\n\n<i>Nobody here yet.</i>"
    return text, b.as_markup()


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


async def _render_card(
    actor_id: int, telegram_id: int, notice: str = ""
) -> tuple[str, InlineKeyboardMarkup]:
    async with user_service() as service:
        row = await _find(service, telegram_id)
        level = row["level"]
        settings = await service.get_user_settings(telegram_id)
        limit = await service.get_daily_limit(telegram_id)
        used = await service.get_daily_usage_used(telegram_id)
        guest_left = await service.get_guest_messages_remaining(telegram_id)
        personal = (await service.user_repo.get_daily_limit_override(telegram_id)) is not None
        address = settings["address"]

    lines = [
        f"{_LEVEL_ICON[level]} <b>{_LEVEL_TITLE[level]}</b>  <code>{telegram_id}</code>",
        f"🏷 {_label(row)}",
        f"🤖 Model: <code>{html.escape(settings['model'])}</code>",
    ]
    if address and config.is_owner(actor_id):
        lines.append(f"🗣 Name: <code>{html.escape(address)}</code>")
    if level in ("owner", "admin"):
        lines.append("📊 Requests: <b>unlimited</b>")
    elif level == "user":
        kind = "personal" if personal else "default"
        lines.append(f"📊 Today: <b>{used}/{limit}</b> ({kind} limit)")
    elif level == "guest":
        lines.append(
            f"🎁 Free trial left: <b>{guest_left}/{config.guest_message_limit}</b>"
        )
    else:
        lines.append("⛔ Access is blocked")
    if notice:
        lines.append(f"\n{notice}")

    b = InlineKeyboardBuilder()
    if _can_manage(actor_id, level):
        if level == "user":
            for delta in (-5, -1, 1, 5):
                b.button(
                    text=f"{delta:+d}", callback_data=f"adm:lim:{telegram_id}:{delta}"
                )
            b.adjust(4)
            b.row(
                _button("✏️ Set limit", f"adm:lim:{telegram_id}:i"),
                _button("♻️ Default", f"adm:lim:{telegram_id}:d"),
            )
        b.row(
            _button("🔄 Reset today", f"adm:rst:{telegram_id}"),
            _button("🤖 Model", f"adm:mdl:{telegram_id}"),
        )
        b.row(_button("🧹 Reset prompt", f"adm:rsp:{telegram_id}"))
        if level == "guest":
            b.row(_button("✅ Grant access", f"adm:grant:{telegram_id}"))
        elif level == "user":
            b.row(_button("⬇️ Revoke access", f"adm:revoke:{telegram_id}"))
        if level == "blocked":
            b.row(_button("🔓 Unblock", f"adm:blk:{telegram_id}"))
        elif level != "admin":
            b.row(_button("🚫 Block", f"adm:blk:{telegram_id}"))
        if config.is_owner(actor_id):
            if level == "admin":
                b.row(_button("⬇️ Remove admin", f"adm:adm:{telegram_id}"))
            else:
                b.row(_button("🛡 Make admin", f"adm:adm:{telegram_id}"))
    else:
        lines.append("\n<i>You cannot change this account.</i>")
    # How the bot addresses this person is an owner-only setting and works for
    # every level, including other owners whose card has no manage buttons.
    if config.is_owner(actor_id):
        b.row(_button("🗣 Name", f"adm:nm:{telegram_id}"))
        if address:
            b.row(_button("♻️ Reset name", f"adm:nmr:{telegram_id}"))
    flt, page = _view.get(actor_id, ("a", 0))
    b.row(
        _button("◀ List", f"adm:list:{flt}:{page}"), _button("🏠 Menu", "adm:home")
    )
    return "\n".join(lines), b.as_markup()


async def _refresh_card(callback: CallbackQuery, telegram_id: int, notice: str = "") -> None:
    text, markup = await _render_card(callback.from_user.id, telegram_id, notice)
    await _show(callback, text, markup)


# --- Entry points ------------------------------------------------------------


@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    user = message.from_user
    if user is None or not config.is_admin(user.id):
        await message.answer("⛔ <b>Access denied.</b> This command is for admins only.")
        return
    if message.chat.type != "private":
        await message.answer("ℹ️ Open the admin menu in a private chat with the bot.")
        return
    _awaiting.pop(user.id, None)
    await message.answer(await _home_text(), reply_markup=_home_markup(user.id))


@router.callback_query(F.data == "adm:noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await safe_answer_callback(callback)


@router.callback_query(F.data.startswith("adm:"))
async def cb_admin(callback: CallbackQuery) -> None:
    """Single dispatcher for the whole menu."""
    if not _is_admin_cb(callback):
        await safe_answer_callback(callback, "Admins only", show_alert=True)
        return
    if not _is_private_cb(callback):
        await safe_answer_callback(
            callback, "Open the admin menu in a private chat.", show_alert=True
        )
        return

    actor = callback.from_user.id
    parts = (callback.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    # Leaving an input prompt by pressing any other button cancels it.
    _awaiting.pop(actor, None)
    if action != "dgqr":
        _test_state.pop(actor, None)

    try:
        target = (
            int(parts[2])
            if len(parts) > 2 and action not in ("list", "ths", "ok")
            else None
        )
    except ValueError:
        await safe_answer_callback(callback)
        return

    if action == "home":
        await _show(callback, await _home_text(), _home_markup(actor))
    elif action == "close":
        if callback.message is not None and hasattr(callback.message, "delete"):
            try:
                await callback.message.delete()
            except Exception:  # noqa: BLE001, S110 - an old message may be undeletable
                pass
    elif action == "list":
        flt = parts[2] if len(parts) > 2 else "a"
        try:
            page = int(parts[3]) if len(parts) > 3 else 0
        except ValueError:
            page = 0
        text, markup = await _render_list(actor, flt, page)
        await _show(callback, text, markup)
    elif action == "stats":
        await _show_stats(callback)
    elif action == "db":
        await _show_database(callback)
        return
    elif action == "tasks":
        await cb_tasks(callback)
        return
    elif action == "add":
        _awaiting[actor] = ("add", None)
        await _show(
            callback,
            "➕ <b>Add user</b>\n\nSend a numeric Telegram ID or <code>@username</code> "
            "(the user must have written to the bot once).",
            _cancel_markup(),
        )
    elif action.startswith("th"):
        await _thinking_action(callback, actor, action, parts)
        return
    elif action.startswith("upd"):
        await _updates_action(callback, actor, action)
        return
    elif action.startswith("dg"):
        await _digest_action(callback, actor, action, parts)
        return
    elif action == "ok":
        await _confirmed_user_action(callback, actor, parts)
        return
    elif target is not None:
        await _user_action(callback, actor, action, target, parts)
        return
    await safe_answer_callback(callback)


def _cancel_markup(back: str = "adm:home") -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✖ Cancel", callback_data=back)
    return b.as_markup()


async def _ask_confirm(
    callback: CallbackQuery,
    actor: int,
    action: str,
    target: int | None,
    question: str,
    back: str,
) -> None:
    """Ask for ``CONFIRM`` before a security-critical change.

    A typed word cannot be produced by a stray tap, so granting access, blocking
    an account or promoting an admin never happens from one accidental click.
    """
    _awaiting[actor] = (f"confirm:{action}", target)
    await _show(
        callback,
        f"{question}\n\n"
        f"Type <code>{CONFIRM_WORD}</code> (case-sensitive) to proceed. "
        "Anything else cancels.",
        _cancel_markup(back),
    )


async def _ask_apply(
    callback: CallbackQuery, question: str, apply_data: str, back: str
) -> None:
    """Inline two-step confirmation for reversible per-user settings."""
    b = InlineKeyboardBuilder()
    b.row(_button("✅ Apply", apply_data), _button("✖ Cancel", back))
    await _show(
        callback,
        f"{question}\n\n<i>Nothing changes until you press Apply.</i>",
        b.as_markup(),
    )


async def _ask_reset(
    callback: CallbackQuery, actor: int, key: str, target: int | None, what: str, back: str
) -> None:
    """Ask for ``CONFIRM`` before resetting ``what``; the reply goes to on_admin_input."""
    _awaiting[actor] = (f"reset:{key}", target)
    await _show(
        callback,
        f"♻️ <b>Reset {what} to the default?</b>\n\n"
        f"Type <code>{CONFIRM_WORD}</code> (case-sensitive) to proceed. "
        "Anything else cancels.",
        _cancel_markup(back),
    )


async def _show_stats(callback: CallbackQuery) -> None:
    async with user_service() as service:
        rows = await service.get_usage_report()

    b = InlineKeyboardBuilder()
    b.button(text="🏠 Menu", callback_data="adm:home")
    markup = b.as_markup()

    if not rows:
        await _show(
            callback,
            "📊 <b>Statistics</b>\n\n<i>No usage data in the last 14 days.</i>",
            markup,
        )
        return

    today_total = sum(row["today"] for row in rows)
    total = sum(row["total"] for row in rows)
    if config.rich_messages and await send_rich(
        callback.message,
        "### 📊 Statistics\n\n"
        f"Today: **{today_total}** queries\n"
        f"14 days: **{total}** queries, **{len(rows)}** active users\n\n"
        f"{table_markdown(rows, limit=MAX_PANEL_ROWS)}",
        reply_markup=markup,
    ):
        # Rich-сообщение не редактируется через edit_text: заменяем экран.
        await safe_delete(callback.message)
        return

    lines = [
        "📊 <b>Statistics</b>\n",
        f"Today: <b>{today_total}</b> queries",
        f"14 days: <b>{total}</b> queries, <b>{len(rows)}</b> active users\n",
        table_html(rows, limit=MAX_PANEL_ROWS),
    ]
    await _show(callback, "\n".join(lines), markup)


# --- Per-user actions --------------------------------------------------------


async def _show_database(callback: CallbackQuery) -> None:
    """Owner-only card: size and row counts of the SQLite database.

    Read-only: the module opens its own connection and never writes. Rich
    rendering replaces the screen like the Statistics card; without rich the
    panel message is edited in place.
    """
    actor = callback.from_user.id if callback.from_user else 0
    if not config.is_owner(actor):
        await safe_answer_callback(callback, "Owners only", show_alert=True)
        return

    stats = await db_stats.collect()

    b = InlineKeyboardBuilder()
    b.button(text="♻ Refresh", callback_data="adm:db")
    b.button(text="🏠 Menu", callback_data="adm:home")
    b.adjust(2)
    markup = b.as_markup()

    if config.rich_messages and await send_rich(
        callback.message,
        "### 🗄 Database\n\n" + db_stats.markdown_report(stats),
        reply_markup=markup,
    ):
        # Rich-сообщение не редактируется через edit_text: заменяем экран.
        await safe_delete(callback.message)
        return

    await _show(
        callback,
        "🗄 <b>Database</b>\n\n" + db_stats.html_report(stats),
        markup,
    )


async def _user_action(
    callback: CallbackQuery, actor: int, action: str, target: int, parts: list[str]
) -> None:
    async with user_service() as service:
        level = await service.get_level(target)

    if action == "u":
        await _refresh_card(callback, target)
        await safe_answer_callback(callback)
        return

    if action in ("nm", "nmr"):
        if not config.is_owner(actor):
            await safe_answer_callback(callback, "Owners only", show_alert=True)
            return
        if action == "nm":
            _awaiting[actor] = ("address", target)
            await _show(
                callback,
                f"🗣 <b>Personal name for</b> <code>{target}</code>\n\n"
                "Send a name, or several variants separated by "
                "<code>;</code> (for example <code>Alexander; Sasha</code>). "
                "Send <code>-</code> to remove it.\n\n"
                "<i>The bot will occasionally address the user by this name.</i>",
                _cancel_markup(f"adm:u:{target}"),
            )
        else:
            await _ask_reset(
                callback, actor, "nm", target, "the personal name",
                f"adm:u:{target}",
            )
        await safe_answer_callback(callback)
        return

    if not _can_manage(actor, level):
        await safe_answer_callback(callback, "You cannot change this account", show_alert=True)
        return

    arg = parts[3] if len(parts) > 3 else ""

    if action == "lim":
        if level != "user":
            await safe_answer_callback(callback, "Only for users with access", show_alert=True)
            return
        if arg == "i":
            _awaiting[actor] = ("limit", target)
            await _show(
                callback,
                f"✏️ <b>Daily limit for</b> <code>{target}</code>\n\n"
                "Send a number from 0 to "
                f"{MAX_LIMIT} (0 = no questions allowed).",
                _cancel_markup(),
            )
            await safe_answer_callback(callback)
            return
        if arg == "d":
            await _ask_reset(
                callback, actor, "lim", target, "the daily limit", f"adm:u:{target}"
            )
            await safe_answer_callback(callback)
            return
        try:
            delta = int(arg)
        except ValueError:
            await safe_answer_callback(callback)
            return
        async with user_service() as service:
            current = await service.get_daily_limit(target)
        new = max(0, min(MAX_LIMIT, current + delta))
        await _ask_apply(
            callback,
            f"📊 <b>Change the daily limit for</b> <code>{target}</code>?\n\n"
            f"{current} → <b>{new}</b>",
            f"adm:ok:limv:{target}:{new}",
            f"adm:u:{target}",
        )
        await safe_answer_callback(callback)
        return
    elif action == "rst":
        await _ask_apply(
            callback,
            f"🔄 <b>Reset today's usage for</b> <code>{target}</code>?\n\n"
            "The user gets the full daily limit again.",
            f"adm:ok:rst:{target}",
            f"adm:u:{target}",
        )
        await safe_answer_callback(callback)
        return
    elif action == "rsp":
        await _ask_reset(
            callback, actor, "rsp", target, "the system prompt", f"adm:u:{target}"
        )
        await safe_answer_callback(callback)
        return
    elif action == "grant":
        await _ask_confirm(
            callback,
            actor,
            "grant",
            target,
            f"✅ <b>Grant access to</b> <code>{target}</code>?\n\n"
            f"<i>The user gets {config.daily_limit} questions per day.</i>",
            f"adm:u:{target}",
        )
        await safe_answer_callback(callback)
        return
    elif action == "revoke":
        await _ask_confirm(
            callback,
            actor,
            "revoke",
            target,
            f"⬇️ <b>Revoke access from</b> <code>{target}</code>?",
            f"adm:u:{target}",
        )
        await safe_answer_callback(callback)
        return
    elif action == "blk":
        blocking = level != "blocked"
        await _ask_confirm(
            callback,
            actor,
            "block_on" if blocking else "block_off",
            target,
            (
                f"🚫 <b>Block</b> <code>{target}</code>?\n\n"
                "<i>The account loses access until it is unblocked.</i>"
                if blocking
                else f"🔓 <b>Unblock</b> <code>{target}</code>?"
            ),
            f"adm:u:{target}",
        )
        await safe_answer_callback(callback)
        return
    elif action == "adm":
        if not config.is_owner(actor):
            await safe_answer_callback(callback, "Owners only", show_alert=True)
            return
        promoting = level != "admin"
        await _ask_confirm(
            callback,
            actor,
            "admin_on" if promoting else "admin_off",
            target,
            (
                f"🛡 <b>Promote</b> <code>{target}</code> <b>to admin</b>?\n\n"
                "<i>Admins can manage users, guests and the digest.</i>"
                if promoting
                else f"⬇️ <b>Remove admin rights from</b> <code>{target}</code>?"
            ),
            f"adm:u:{target}",
        )
        await safe_answer_callback(callback)
        return
    elif action == "mdl":
        await _show_models(callback, target)
        await safe_answer_callback(callback)
        return
    elif action == "mset":
        try:
            model = config.ai_models[int(arg)]
        except (ValueError, IndexError):
            await safe_answer_callback(callback)
            return
        async with user_service() as service:
            current = (await service.get_user_settings(target))["model"]
        await _ask_apply(
            callback,
            f"🤖 <b>Change the model for</b> <code>{target}</code>?\n\n"
            f"<code>{html.escape(current)}</code> → "
            f"<code>{html.escape(model['id'])}</code>",
            f"adm:ok:mset:{target}:{arg}",
            f"adm:u:{target}",
        )
        await safe_answer_callback(callback)
        return
    await safe_answer_callback(callback)


async def _show_models(callback: CallbackQuery, target: int) -> None:
    async with user_service() as service:
        current = (await service.get_user_settings(target))["model"]
    b = InlineKeyboardBuilder()
    for index, model in enumerate(config.ai_models):
        mark = "✅ " if model["id"] == current else ""
        b.button(text=f"{mark}{model['name']}", callback_data=f"adm:mset:{target}:{index}")
    b.adjust(1)
    b.row(_button("◀ Back", f"adm:u:{target}"))
    await _show(
        callback,
        f"🤖 <b>Model for</b> <code>{target}</code>",
        b.as_markup(),
    )


async def _confirmed_user_action(
    callback: CallbackQuery, actor: int, parts: list[str]
) -> None:
    """Apply a per-user setting after the inline Apply button was pressed.

    Rights are re-checked here: the target may have been promoted or blocked
    while the confirmation screen was open.
    """
    sub = parts[2] if len(parts) > 2 else ""
    try:
        target = int(parts[3])
    except (IndexError, ValueError):
        await safe_answer_callback(callback)
        return
    async with user_service() as service:
        level = await service.get_level(target)
    if not _can_manage(actor, level):
        await safe_answer_callback(
            callback, "You cannot change this account", show_alert=True
        )
        return

    if sub == "limv":
        if level != "user":
            await safe_answer_callback(
                callback, "Only for users with access", show_alert=True
            )
            return
        try:
            value = int(parts[4])
            if not 0 <= value <= MAX_LIMIT:
                raise ValueError
        except (IndexError, ValueError):
            await safe_answer_callback(callback)
            return
        async with user_service() as service:
            await service.set_daily_limit(target, value)
        notice = f"📊 Limit is now {value}."
    elif sub == "rst":
        async with user_service() as service:
            done = await service.reset_daily_usage(target)
        notice = "🔄 Today's usage reset." if done else "ℹ️ No usage today."
    elif sub == "mset":
        try:
            model = config.ai_models[int(parts[4])]["id"]
        except (IndexError, ValueError):
            await safe_answer_callback(callback)
            return
        async with user_service() as service:
            await service.set_model(target, model)
        notice = f"🤖 Model set: <code>{html.escape(model)}</code>"
    else:
        await safe_answer_callback(callback)
        return

    await _refresh_card(callback, target, notice)
    await safe_answer_callback(callback)


# --- Typed input (add user / custom limit / personal address) -----------------


def _expecting_input(message: Message) -> bool:
    user = message.from_user
    return (
        user is not None
        and user.id in _awaiting
        and message.chat.type == "private"
        and bool(message.text)
        and not message.text.startswith("/")
        and config.is_admin(user.id)
    )


@router.message(_expecting_input)
async def on_admin_input(message: Message) -> None:
    actor = message.from_user.id
    kind, target = _awaiting.pop(actor)
    text = (message.text or "").strip()

    if kind.startswith("reset:"):
        await _confirm_reset(message, actor, kind.removeprefix("reset:"), target, text)
        return

    if kind.startswith("confirm:"):
        await _confirm_action(
            message, actor, kind.removeprefix("confirm:"), target, text
        )
        return

    if kind == "thbudget":
        await _thinking_input(message, actor, text)
        return

    if kind in ("dgadd", "dgprompt", "dgtime", "dgmod", "dgtemp"):
        await _digest_input(message, actor, kind, text)
        return

    if kind == "address" and target is not None:
        await _address_input(message, actor, target, text)
        return

    if kind == "add":
        found, error = await _resolve_target(text)
        if found is None:
            _awaiting[actor] = ("add", None)
            await message.answer(
                error or "❌ Send a numeric ID or @username.", reply_markup=_cancel_markup()
            )
            return
        async with user_service() as service:
            level = await service.get_level(found)
        if level in ("owner", "admin"):
            await message.answer("⚠️ Admins already have full access.")
            return
        profile = await _fetch_profile(found)
        async with user_service() as service:
            await service.add_allowed_user(found, added_by=actor, **profile)
        target, notice = found, "✅ Added to the allowed list."
    elif kind == "limit" and target is not None:
        try:
            value = int(text)
            if not 0 <= value <= MAX_LIMIT:
                raise ValueError
        except ValueError:
            _awaiting[actor] = ("limit", target)
            await message.answer(
                f"❌ Send a whole number from 0 to {MAX_LIMIT}.",
                reply_markup=_cancel_markup(),
            )
            return
        async with user_service() as service:
            level = await service.get_level(target)
            if not _can_manage(actor, level) or level != "user":
                await message.answer("⚠️ This account cannot be limited.")
                return
            await service.set_daily_limit(target, value)
        notice = f"📊 Limit is now {value}."
    else:
        return

    card, markup = await _render_card(actor, target, notice)
    await message.answer(card, reply_markup=markup)


async def _address_input(
    message: Message, actor: int, target: int, text: str
) -> None:
    """Save or clear the personal name typed by the owner.

    ``-`` clears it; otherwise the value is split into ``;``-separated variants
    and stored in a canonical form.
    """
    if not config.is_owner(actor):
        await message.answer("⚠️ Only the owner can set a personal name.")
        return
    raw = text.strip()
    clearing = raw in {"-", "—"}
    address = None if clearing else normalize_personal_address(raw)
    if not clearing and address is None:
        _awaiting[actor] = ("address", target)
        await message.answer(
            "❌ Send at least one name, or - to remove the name.",
            reply_markup=_cancel_markup(f"adm:u:{target}"),
        )
        return
    async with user_service() as service:
        await service.set_personal_address(target, address)
    notice = (
        f"🗣 Name saved: <code>{html.escape(address)}</code>"
        if address
        else "🗣 Name removed."
    )
    card, markup = await _render_card(actor, target, notice)
    await message.answer(card, reply_markup=markup)


async def _confirm_reset(
    message: Message, actor: int, key: str, target: int | None, text: str
) -> None:
    """Apply a reset asked by _ask_reset if ``text`` is exactly CONFIRM_WORD."""
    confirmed = text == CONFIRM_WORD
    cancelled = "✖ Not confirmed — nothing changed."

    if key == "thr":
        if confirmed:
            try:
                await thinking.reset()
            except Exception:
                logger.exception("Could not reset thinking settings")
                screen, markup = await _thinking_screen("❌ Could not reset the setting.")
                await message.answer(screen, reply_markup=markup)
                return
        screen, markup = await _thinking_screen(
            "♻️ Thinking settings reset to the .env defaults."
            if confirmed
            else cancelled
        )
        await message.answer(screen, reply_markup=markup)
        return

    if key in _DIGEST_RESETS:
        setting, _what, _back, done = _DIGEST_RESETS[key]
        if confirmed:
            await digest.set_setting(setting, None)
        screen, markup = await _digest_screen(done if confirmed else cancelled)
        await message.answer(screen, reply_markup=markup)
        return
    if key not in ("lim", "rsp", "nm") or target is None:
        return

    notice = cancelled
    if confirmed:
        # Rights are re-checked: the target's level may have changed meanwhile.
        async with user_service() as service:
            level = await service.get_level(target)
            if key == "nm":
                if not config.is_owner(actor):
                    notice = "⚠️ Only the owner can change this."
                else:
                    await service.set_personal_address(target, None)
                    notice = "🗣 Personal name removed."
            elif not _can_manage(actor, level) or (key == "lim" and level != "user"):
                notice = "⚠️ This account cannot be changed."
            elif key == "lim":
                await service.set_daily_limit(target, None)
                notice = "♻️ Limit reset to the default."
            else:
                await service.set_system_prompt(target, config.default_system_prompt)
                notice = "🧹 System prompt reset to the default."
    card, markup = await _render_card(actor, target, notice)
    await message.answer(card, reply_markup=markup)


async def _confirm_action(
    message: Message, actor: int, action: str, target: int | None, text: str
) -> None:
    """Apply a security-critical change only after the exact ``CONFIRM`` word.

    The current level is read again: the account may have been promoted,
    blocked or removed while the confirmation was on screen.
    """
    confirmed = text == CONFIRM_WORD
    cancelled = "✖ Not confirmed — nothing changed."

    if action == "dgx":
        chat_id = target
        if confirmed and chat_id is not None:
            removed = await digest.remove_channel(chat_id)
            notice = "🗑 Channel removed." if removed else "ℹ️ Not found."
        else:
            notice = cancelled
        screen, markup = await _digest_screen(notice)
        await message.answer(screen, reply_markup=markup)
        return

    if target is None:
        return

    notice = cancelled
    if confirmed:
        async with user_service() as service:
            level = await service.get_level(target)
        if not _can_manage(actor, level):
            notice = "⚠️ This account cannot be changed."
        elif action in ("admin_on", "admin_off"):
            if not config.is_owner(actor):
                notice = "⚠️ Owners only."
            elif level == "owner":
                notice = "⚠️ Owners cannot be changed."
            else:
                async with user_service() as service:
                    await service.set_admin(target, action == "admin_on")
                notice = (
                    "🛡 Promoted to admin."
                    if action == "admin_on"
                    else "⬇️ Admin rights removed."
                )
        elif action in ("block_on", "block_off"):
            if level in ("owner", "admin"):
                notice = "⚠️ Admins cannot be blocked."
            else:
                async with user_service() as service:
                    await service.set_blocked(target, action == "block_on")
                notice = "🚫 Blocked." if action == "block_on" else "🔓 Unblocked."
        elif action == "grant":
            if level != "guest":
                notice = "ℹ️ This account already has access."
            else:
                profile = await _fetch_profile(target)
                async with user_service() as service:
                    await service.add_allowed_user(target, added_by=actor, **profile)
                notice = f"✅ Access granted ({config.daily_limit}/day by default)."
        elif action == "revoke":
            if level != "user":
                notice = "ℹ️ This account has no user access."
            else:
                async with user_service() as service:
                    await service.remove_allowed_user(target)
                notice = "⬇️ Access revoked."
        else:
            return

    card, markup = await _render_card(actor, target, notice)
    await message.answer(card, reply_markup=markup)


# --- Thinking (owner only) ---------------------------------------------------------

_THINKING_LABELS = {
    "off": "Off",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "max": "Max",
}
_THINKING_HINTS = {
    "off": "no thinking",
    "low": "light reasoning",
    "medium": "balanced",
    "high": "deep reasoning",
    "max": "maximum effort",
}


async def _thinking_screen(notice: str = "") -> tuple[str, InlineKeyboardMarkup]:
    settings = thinking.current()
    level_source = "custom" if settings.level_custom else ".env"
    budget_source = "custom" if settings.budget_custom else ".env"
    if settings.budget:
        budget = f"{settings.budget:,}".replace(",", " ")
        budget_text = f"{budget} tokens"
    else:
        budget_text = "0 (use the level)"
    lines = [
        "🧠 <b>Thinking — user-visible answers</b>",
        "",
        (
            f"Level: <b>{_THINKING_LABELS[settings.level]}</b> "
            f"({_THINKING_HINTS[settings.level]}; {level_source})"
        ),
        f"Budget: <b>{budget_text}</b> ({budget_source})",
        "",
        (
            "<i>Applies to chat, photos, guest answers, AI reminders and the "
            "digest. Internal intent/OCR calls keep the provider defaults.</i>"
        ),
    ]
    if settings.level == "off" and settings.budget:
        lines.append("⚠️ The budget is ignored while the level is Off.")
    if notice:
        lines.append(f"\n{notice}")

    b = InlineKeyboardBuilder()
    b.row(
        _button(f"🧠 Level: {_THINKING_LABELS[settings.level]}", "adm:thl"),
        _button(f"🔢 Budget: {settings.budget or 'level'}", "adm:thb"),
    )
    if settings.level_custom or settings.budget_custom:
        b.row(_button("♻️ Reset to .env defaults", "adm:thr"))
    b.row(_button("🏠 Menu", "adm:home"))
    return "\n".join(lines), b.as_markup()


async def _thinking_show(callback: CallbackQuery, notice: str = "") -> None:
    text, markup = await _thinking_screen(notice)
    await _show(callback, text, markup)


async def _thinking_action(
    callback: CallbackQuery, actor: int, action: str, parts: list[str]
) -> None:
    if not config.is_owner(actor):
        await safe_answer_callback(callback, "Owners only", show_alert=True)
        return

    if action == "th":
        await _thinking_show(callback)
    elif action == "thl":
        current = thinking.current().level
        b = InlineKeyboardBuilder()
        for level in thinking.THINKING_LEVELS:
            mark = "✅ " if level == current else ""
            b.button(
                text=f"{mark}{_THINKING_LABELS[level]} — {_THINKING_HINTS[level]}",
                callback_data=f"adm:ths:{level}",
            )
        b.adjust(1)
        b.row(_button("◀ Back", "adm:th"))
        await _show(
            callback,
            "🧠 <b>Thinking level</b>\n\n"
            "The provider maps the level to its own effort scale; a custom "
            "budget overrides it.",
            b.as_markup(),
        )
    elif action == "ths":
        level = parts[2] if len(parts) > 2 else ""
        try:
            await thinking.set_level(level)
        except ValueError:
            await _thinking_show(callback, "❌ Unknown thinking level.")
            return
        except Exception:
            logger.exception("Could not save thinking level")
            await _thinking_show(callback, "❌ Could not save the setting.")
            return
        await _thinking_show(callback, f"✅ Level set to {_THINKING_LABELS[level]}.")
    elif action == "thb":
        settings = thinking.current()
        _awaiting[actor] = ("thbudget", None)
        await _show(
            callback,
            "🔢 <b>Thinking budget</b>\n\n"
            f"Current: <b>{settings.budget}</b> tokens.\n"
            f"Send a whole number from 0 to {thinking.MAX_THINKING_BUDGET}: "
            "0 = use the level, a positive value caps the thinking tokens. "
            "Qwen 3.8 does not accept the budget together with the level, "
            "so the budget overrides it.",
            _cancel_markup("adm:th"),
        )
    elif action == "thr":
        await _ask_reset(
            callback,
            actor,
            "thr",
            None,
            "the thinking settings",
            "adm:th",
        )
    else:
        await _thinking_show(callback)


async def _thinking_input(message: Message, actor: int, text: str) -> None:
    if not config.is_owner(actor):
        return
    value = thinking.parse_budget(text)
    if value is None:
        _awaiting[actor] = ("thbudget", None)
        await message.answer(
            f"❌ Send a whole number from 0 to {thinking.MAX_THINKING_BUDGET}.",
            reply_markup=_cancel_markup("adm:th"),
        )
        return
    try:
        await thinking.set_budget(value)
    except Exception:
        logger.exception("Could not save thinking budget")
        screen, markup = await _thinking_screen("❌ Could not save the setting.")
        await message.answer(screen, reply_markup=markup)
        return
    notice = (
        "✅ Budget set: use the level."
        if value == 0
        else f"✅ Budget set to {value} tokens."
    )
    screen, markup = await _thinking_screen(notice)
    await message.answer(screen, reply_markup=markup)


# --- Updates (owner only) ----------------------------------------------------------

UPDATE_POLL_STEP = 1.0
UPDATE_POLL_TIMEOUT = 20.0
_NO_UPDATER = "Updater is not available on this server (see README)."
_NO_ANSWER = "The updater did not answer (not installed, busy or failed)."
_UPDATE_STARTED = (
    "Update requested. The bot will restart and the result will arrive in "
    "Telegram. If the updater is busy, it starts at its next check "
    "(within ~10 minutes)."
)
# Лимит Telegram — 4096 символов; запас на экранирование и future-строки.
MAX_UPDATES_SCREEN_CHARS = 3500
_UPDATE_ICONS = {
    "not-installed": "⚠️",
    "blocked": "⛔",
    "up-to-date": "✅",
    "update-available": "⬆️",
    "updated": "✅",
    "failed": "❌",
}


def _update_line(name: str, item: Any) -> str:
    """Одна строка bot/brain: иконка, результат, head → remote и detail."""
    if not isinstance(item, dict):
        return f"❔ <b>{name}</b>: <i>no data</i>"
    result = str(item.get("result") or "unknown")
    icon = _UPDATE_ICONS.get(result, "❔")
    jobs = " → ".join(
        html.escape(str(item[key])) for key in ("head", "remote") if item.get(key)
    )
    line = f"{icon} <b>{name}</b>: {html.escape(result.replace('-', ' '))}"
    if jobs:
        line += f"  <code>{jobs}</code>"
    detail = item.get("detail")
    if detail:
        line += f"\n<i>{html.escape(str(detail))}</i>"
    return line


def _updates_screen(
    status: dict, notice: str = ""
) -> tuple[str, InlineKeyboardMarkup]:
    lines = ["🔄 <b>Updates</b>", ""]
    if not status:
        lines.append("<i>No data yet — press Check for updates.</i>")
    else:
        checked = html.escape(str(status.get("checked_at") or "unknown"))
        mode = html.escape(str(status.get("mode") or "unknown"))
        lines.append(f"🕒 Last check: <b>{checked}</b> (mode: {mode})")
        for name in ("bot", "brain"):
            lines.append(_update_line(name, status.get(name)))
    if notice:
        lines.append(f"\n{notice}")

    b = InlineKeyboardBuilder()
    b.row(
        _button("🔍 Check for updates", "adm:updc"),
        _button("⬆ Update", "adm:updu"),
    )
    b.row(_button("✖ Back", "adm:home"))
    text = "\n".join(lines)
    if len(text) > MAX_UPDATES_SCREEN_CHARS:
        # Режем по границе строки: так HTML-теги остаются закрытыми.
        cut = text.rfind("\n", 0, MAX_UPDATES_SCREEN_CHARS)
        text = text[:cut] + "\n…" if cut > 0 else text[:MAX_UPDATES_SCREEN_CHARS]
    return text, b.as_markup()


async def _updates_show(callback: CallbackQuery, notice: str = "") -> None:
    text, markup = _updates_screen(updater.read_status(), notice)
    await _show(callback, text, markup)


async def _request_update(callback: CallbackQuery, action: str) -> bool:
    """Записать заявку; при OSError показать мягкое уведомление."""
    try:
        updater.request(action)
    except OSError:
        logger.warning("Update request is not writable: %s", updater.REQUEST_PATH)
        await safe_answer_callback(callback, _NO_UPDATER, show_alert=True)
        await _updates_show(callback, f"⚠️ {_NO_UPDATER}")
        return False
    return True


async def _wait_for_status(previous: dict) -> dict:
    """Опрос статуса после заявки: не дольше UPDATE_POLL_TIMEOUT секунд."""
    before = (previous.get("checked_at"), previous.get("mode"))
    attempts = max(1, int(UPDATE_POLL_TIMEOUT / UPDATE_POLL_STEP))
    for _ in range(attempts):
        await asyncio.sleep(UPDATE_POLL_STEP)
        status = updater.read_status()
        if (status.get("checked_at"), status.get("mode")) != before:
            return status
    return updater.read_status()


async def _updates_check(callback: CallbackQuery) -> None:
    before = updater.read_status()
    if not await _request_update(callback, "check"):
        return
    await safe_answer_callback(callback, "Checking…")
    status = await _wait_for_status(before)
    answered = (status.get("checked_at"), status.get("mode")) != (
        before.get("checked_at"),
        before.get("mode"),
    )
    await _show(callback, *_updates_screen(status, "" if answered else _NO_ANSWER))


async def _updates_update(callback: CallbackQuery) -> None:
    if not await _request_update(callback, "update"):
        return
    await safe_answer_callback(callback)
    await _updates_show(callback, f"⬆ {_UPDATE_STARTED}")


async def _updates_action(
    callback: CallbackQuery, actor: int, action: str
) -> None:
    if not config.is_owner(actor):
        await safe_answer_callback(callback, "Owners only", show_alert=True)
        return
    if action == "updc":
        await _updates_check(callback)
    elif action == "updu":
        await _updates_update(callback)
    else:
        await _updates_show(callback)
        await safe_answer_callback(callback)


# --- Channel digest ----------------------------------------------------------------

# A prompt of up to MAX_PROMPT_CHARS does not fit an HTML screen together with
# the other lines (4096 characters, escaping included): the digest screen shows
# a clipped preview, and the edit screens send the whole prompt separately
# through the rich → HTML → plain chain (digest.show_prompt). Telegram caps one
# text message at 4096 characters, so a longer prompt may be attached as a
# plain-text file (on_prompt_file).
_TEMPERATURES = (0.0, 0.3, 0.5, 0.7, 1.0, 1.2, 1.5, 2.0)
MAX_PROMPT_CHARS = 32768
# UTF-8 spends at most 4 bytes per character (plus a possible BOM): a larger
# file is over the limit whatever it decodes to, so it is never downloaded.
_MAX_PROMPT_FILE_BYTES = MAX_PROMPT_CHARS * 4 + 8
_SHOWN_PROMPT_CHARS = 1500
_CHANNEL_TYPES = ("channel", "supergroup", "group")
_DIGEST_RESETS = {  # action -> (setting, what is reset, cancel callback, notice)
    "dgd": (
        digest.SETTING_PROMPT, "the digest prompt", "adm:dg",
        "♻️ Prompt reset to the default.",
    ),
    "dgmd": (
        digest.SETTING_MODIFIER, "the modifier prompt", "adm:dg",
        "♻️ Modifier prompt reset to the default.",
    ),
    "dgkd": (
        digest.SETTING_TEMPERATURE, "the temperature", "adm:dgk",
        "♻️ Temperature reset to the default.",
    ),
    "dgtd": (
        digest.SETTING_TIME, "the run time", "adm:dgt",
        "♻️ Run time reset to the default.",
    ),
}


def _run_notice(result: digest.DigestResult) -> str:
    """One line per channel: what the manual run did."""
    if result.skipped:
        return "⏳ A digest run is already in progress."
    if not result.reports:
        return "ℹ️ No channels yet — add one first."
    lines = ["<b>Run finished:</b>"]
    for r in result.reports:
        name = html.escape(r.title or str(r.chat_id))
        if r.posted:
            quiet = " (no new, latest)" if r.recent_only else ""
            lines.append(
                f"✅ {name}: {r.messages} msg{quiet}, ↑ {digest.format_tokens(r.input_tokens)} "
                f"↓ {digest.format_tokens(r.output_tokens)} tok"
            )
        elif r.error == digest.NO_MESSAGES:
            lines.append(
                f"➖ {name}: nothing stored for this chat yet "
                "(is the bot an admin there?)"
            )
        else:
            lines.append(f"⚠️ {name}: {html.escape(r.error or 'not posted')}")
    return "\n".join(lines)


async def _show_time(callback: CallbackQuery) -> None:
    current = await digest.get_time()
    b = InlineKeyboardBuilder()
    for hour in range(24):
        mark = "✅ " if (current.hour, current.minute) == (hour, 0) else ""
        b.button(text=f"{mark}{hour:02d}:00", callback_data=f"adm:dgh:{hour}")
    b.adjust(6)
    b.row(_button("✏️ Custom HH:MM", "adm:dgti"))
    if await digest.get_setting(digest.SETTING_TIME) is not None:
        b.row(_button("♻️ Default", "adm:dgtd"))
    b.row(_button("◀ Digest", "adm:dg"))
    await _show(
        callback,
        f"🕒 <b>Daily run time</b> ({html.escape(config.reminder_timezone or 'UTC')})\n\n"
        f"Now: <b>{current:%H:%M}</b>. Pick an hour or enter an exact time.",
        b.as_markup(),
    )


def _clip_prompt(prompt: str) -> str:
    if len(prompt) <= _SHOWN_PROMPT_CHARS:
        return prompt
    return prompt[:_SHOWN_PROMPT_CHARS] + "…"


async def _send_prompt(callback: CallbackQuery, title: str, prompt: str) -> None:
    """The whole prompt as a separate message below the panel."""
    chat = getattr(callback.message, "chat", None)
    chat_id = chat.id if chat is not None else callback.from_user.id
    if not await digest.show_prompt(chat_id, title, prompt):
        logger.warning("Could not show the digest prompt to %s", chat_id)


async def _digest_screen(notice: str = "") -> tuple[str, InlineKeyboardMarkup]:
    channels = await digest.list_channels()
    model_id = await digest.get_model()
    model = config.resolve_model(model_id)
    prompt = await digest.get_prompt()
    custom = prompt != digest.DEFAULT_DIGEST_PROMPT
    preview = html.escape(_clip_prompt(prompt))
    state = "on" if config.enable_digest else "off (ENABLE_DIGEST=false)"
    vary = await digest.get_vary()
    temperature = await digest.get_temperature()
    modifier_custom = await digest.get_modifier() != digest.DEFAULT_MODIFIER_PROMPT
    run_at = await digest.get_time()
    time_custom = await digest.get_setting(digest.SETTING_TIME) is not None
    lines = [
        "📰 <b>Channel digest</b>",
        (
            f"🕒 Daily at <b>{run_at:%H:%M}</b>{' (custom)' if time_custom else ''} "
            f"({html.escape(config.reminder_timezone or 'UTC')}) — {state}"
        ),
        f"🤖 Model: <code>{html.escape(model['name'])}</code>",
        (
            f"🎲 Prompt variation: <b>{'on' if vary else 'off'}</b>"
            f"{' (custom modifier)' if modifier_custom else ''} · "
            f"🌡 Temperature: <b>{temperature:g}</b>"
        ),
        f"📝 Prompt{' (custom)' if custom else ' (default)'}:\n<blockquote>{preview}</blockquote>",
        f"📡 Channels: <b>{len(channels)}</b>",
        (
            "<i>The bot must be an admin of the channel to read posts and publish "
            f"the summary. Under {config.digest_min_messages} messages up to "
            f"{config.digest_context_messages} earlier ones are added as context.</i>"
        ),
    ]
    if notice:
        lines.append(f"\n{notice}")

    b = InlineKeyboardBuilder()
    for chat_id, title in channels:
        label = (title or str(chat_id))[:30]
        b.row(_button(f"📡 {label}", f"adm:dgc:{chat_id}"))
    b.row(_button("➕ Add channel", "adm:dga"), _button("▶️ Run now", "adm:dgrun"))
    b.row(_button("🤖 Model", "adm:dgm"), _button("✏️ Prompt", "adm:dgp"))
    b.row(_button("🕒 Time", "adm:dgt"), _button("🧪 Test", "adm:dgq"))
    b.row(
        _button(f"🎲 Variation: {'on' if vary else 'off'}", "adm:dgv"),
        _button(f"🌡 Temp {temperature:g}", "adm:dgk"),
    )
    b.row(_button("🎲 Modifier prompt", "adm:dgmp"))
    if custom:
        b.row(_button("♻️ Default prompt", "adm:dgd"))
    if modifier_custom:
        b.row(_button("♻️ Default modifier", "adm:dgmd"))
    b.row(_button("🏠 Menu", "adm:home"))
    return "\n".join(lines), b.as_markup()


async def _digest_show(callback: CallbackQuery, notice: str = "") -> None:
    text, markup = await _digest_screen(notice)
    await _show(callback, text, markup)


def _digest_cancel() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✖ Cancel", callback_data="adm:dg")
    return b.as_markup()


async def _digest_action(
    callback: CallbackQuery, actor: int, action: str, parts: list[str]
) -> None:
    arg = parts[2] if len(parts) > 2 else ""
    if action == "dg":
        await _digest_show(callback)
    elif action == "dga":
        _awaiting[actor] = ("dgadd", None)
        await _show(
            callback,
            "➕ <b>Add channel</b>\n\nForward any post from the channel, or send its "
            "numeric ID (<code>-100…</code>) or <code>@username</code>.\n"
            "Add the bot to the channel as an admin first.",
            _digest_cancel(),
        )
    elif action == "dgc":
        try:
            chat_id = int(arg)
        except ValueError:
            await safe_answer_callback(callback)
            return
        title = dict(await digest.list_channels()).get(chat_id)
        if title is None:
            await _digest_show(callback, "ℹ️ Channel not found.")
        else:
            b = InlineKeyboardBuilder()
            b.row(_button("🧪 Test", f"adm:dgct:{chat_id}"))
            b.row(_button("🗑 Remove", f"adm:dgx:{chat_id}"), _button("◀ Digest", "adm:dg"))
            await _show(
                callback,
                f"📡 <b>{html.escape(title or str(chat_id))}</b>\n<code>{chat_id}</code>\n\n"
                "<b>Test</b> sends this channel's summary to you in a private message "
                "(nothing is posted to the channel).\n"
                "Removing the channel also deletes the stored messages.",
                b.as_markup(),
            )
    elif action == "dgct":
        try:
            chat_id = int(arg)
        except ValueError:
            await safe_answer_callback(callback)
            return
        title = dict(await digest.list_channels()).get(chat_id)
        if title is None:
            await _digest_show(callback, "ℹ️ Channel not found.")
            return
        await safe_answer_callback(callback, "Summarizing…")
        await _show(
            callback,
            f"⏳ <b>Summarizing {html.escape(title or str(chat_id))}…</b>",
            InlineKeyboardMarkup(inline_keyboard=[]),
        )
        try:
            report = await digest.run_channel_test(chat_id, title, actor)
            if report.posted:
                notice = "🧪 Test sent to your private chat."
            elif report.error == digest.NO_MESSAGES:
                notice = "➖ Nothing stored for this channel yet (is the bot an admin there?)"
            else:
                notice = f"⚠️ Test failed: {html.escape(report.error or 'unknown error')}"
        except Exception:
            logger.exception("Channel digest test failed")
            notice = "❌ The test failed, see the log."
        await _digest_show(callback, notice)
        return
    elif action == "dgx":
        try:
            chat_id = int(arg)
        except ValueError:
            await safe_answer_callback(callback)
            return
        title = dict(await digest.list_channels()).get(chat_id)
        if title is None:
            await _digest_show(callback, "ℹ️ Channel not found.")
        else:
            await _ask_confirm(
                callback,
                actor,
                "dgx",
                chat_id,
                f"🗑 <b>Remove</b> <code>{html.escape(title or str(chat_id))}</code>?\n\n"
                "<i>Its stored messages will also be deleted.</i>",
                f"adm:dgc:{chat_id}",
            )
    elif action == "dgm":
        current = await digest.get_model()
        b = InlineKeyboardBuilder()
        for index, model in enumerate(config.ai_models):
            mark = "✅ " if model["id"] == current else ""
            b.button(text=f"{mark}{model['name']}", callback_data=f"adm:dgs:{index}")
        b.adjust(1)
        b.row(_button("◀ Digest", "adm:dg"))
        await _show(callback, "🤖 <b>Model for the digest</b>", b.as_markup())
    elif action == "dgs":
        try:
            model = config.ai_models[int(arg)]
        except (ValueError, IndexError):
            await safe_answer_callback(callback)
            return
        await digest.set_setting(digest.SETTING_MODEL, model["id"])
        await _digest_show(callback, f"🤖 Model set: <code>{html.escape(model['name'])}</code>")
    elif action == "dgp":
        _awaiting[actor] = ("dgprompt", None)
        await _show(
            callback,
            "✏️ <b>Digest prompt</b>\n\nThe current prompt is in the next message.\n"
            f"Send the new system prompt (up to {MAX_PROMPT_CHARS} characters), "
            "or attach a .txt/.md file.",
            _digest_cancel(),
        )
        await _send_prompt(callback, "Current digest prompt", await digest.get_prompt())
    elif action in _DIGEST_RESETS:
        _setting, what, back, _done = _DIGEST_RESETS[action]
        await _ask_reset(callback, actor, action, None, what, back)
    elif action == "dgv":
        enabled = not await digest.get_vary()
        await digest.set_setting(digest.SETTING_VARY, "1" if enabled else "0")
        await _digest_show(
            callback, "🎲 Prompt variation is " + ("on." if enabled else "off.")
        )
    elif action == "dgmp":
        _awaiting[actor] = ("dgmod", None)
        await _show(
            callback,
            "🎲 <b>Modifier prompt</b>\n\n"
            "Before every run the digest prompt is sent to the model together with "
            "this instruction, and the reworded prompt is used for the summary.\n\n"
            "The current modifier is in the next message.\n"
            f"Send the new modifier prompt (up to {MAX_PROMPT_CHARS} characters), "
            "or attach a .txt/.md file.",
            _digest_cancel(),
        )
        await _send_prompt(callback, "Current modifier prompt", await digest.get_modifier())
    elif action == "dgk":
        current = await digest.get_temperature()
        b = InlineKeyboardBuilder()
        for index, value in enumerate(_TEMPERATURES):
            mark = "✅ " if abs(value - current) < 1e-9 else ""
            b.button(text=f"{mark}{value:g}", callback_data=f"adm:dgkv:{index}")
        b.adjust(4)
        b.row(_button("✏️ Custom", "adm:dgki"), _button("♻️ Default", "adm:dgkd"))
        b.row(_button("◀ Digest", "adm:dg"))
        await _show(
            callback,
            f"🌡 <b>Temperature</b>: {current:g}\n\n"
            "Used by both requests (the prompt rewrite and the summary). Lower is "
            "steadier, higher is more varied. Range 0–2.",
            b.as_markup(),
        )
    elif action == "dgkv":
        try:
            value = _TEMPERATURES[int(arg)]
        except (ValueError, IndexError):
            await safe_answer_callback(callback)
            return
        await digest.set_setting(digest.SETTING_TEMPERATURE, f"{value:g}")
        await _digest_show(callback, f"🌡 Temperature set to {value:g}.")
    elif action == "dgki":
        _awaiting[actor] = ("dgtemp", None)
        await _show(
            callback,
            "🌡 <b>Temperature</b>\n\nSend a number from 0 to 2, e.g. <code>0.8</code>.",
            _digest_cancel(),
        )
    elif action in ("dgq", "dgqr"):
        await _digest_test_action(callback, actor, action)
        return
    elif action == "dgt":
        await _show_time(callback)
    elif action == "dgh":
        if not (arg.isascii() and arg.isdigit()) or not 0 <= int(arg) <= 23:
            await safe_answer_callback(callback)
            return
        await digest.set_setting(digest.SETTING_TIME, f"{int(arg):02d}:00")
        await _digest_show(callback, f"🕒 Daily run set to {int(arg):02d}:00.")
    elif action == "dgti":
        _awaiting[actor] = ("dgtime", None)
        await _show(
            callback,
            "✏️ <b>Run time</b>\n\nSend the time as <code>HH:MM</code> "
            f"({html.escape(config.reminder_timezone or 'UTC')}), e.g. <code>08:30</code>.",
            _digest_cancel(),
        )
    elif action == "dgrun":
        await safe_answer_callback(callback, "Running…")
        await _show(callback, "⏳ <b>Digest is running…</b>", InlineKeyboardMarkup(inline_keyboard=[]))
        try:
            result = await digest.run_digest(notify=actor)
        except Exception:
            logger.exception("Manual digest run failed")
            await _digest_show(callback, "❌ The run failed, see the log.")
            return
        await _digest_show(callback, _run_notice(result))
        return
    await safe_answer_callback(callback)


async def _resolve_channel(message: Message, text: str) -> tuple[Any, str]:
    """Chat object from a forwarded post, a numeric ID or a @username."""
    origin = getattr(message, "forward_origin", None)
    chat = getattr(origin, "chat", None)
    ref: Any
    if chat is not None:
        ref = chat.id
    elif text.isascii() and text.lstrip("-").isdigit() and len(text) <= 20:
        ref = int(text)
    elif text.startswith("@") and len(text) > 1:
        ref = text.split()[0]
    else:
        return None, "❌ Forward a post from the channel, or send its ID / @username."
    try:
        found = await bot.get_chat(ref)
    except Exception:  # noqa: BLE001 - unknown chat, bot not a member, bad ID
        return None, "❌ Telegram does not know this chat, or the bot cannot see it."
    if found.type not in _CHANNEL_TYPES:
        return None, "❌ This is not a channel or group."
    return found, ""


async def _digest_input(message: Message, actor: int, kind: str, text: str) -> None:
    if kind == "dgtime":
        parsed = digest.parse_time(text)
        if parsed is None:
            _awaiting[actor] = ("dgtime", None)
            await message.answer(
                "❌ Send the time as HH:MM, e.g. 08:30.", reply_markup=_digest_cancel()
            )
            return
        await digest.set_setting(digest.SETTING_TIME, f"{parsed:%H:%M}")
        screen, markup = await _digest_screen(f"🕒 Daily run set to {parsed:%H:%M}.")
        await message.answer(screen, reply_markup=markup)
        return

    if kind in ("dgprompt", "dgmod"):
        if not text or len(text) > MAX_PROMPT_CHARS:
            _awaiting[actor] = (kind, None)
            await message.answer(
                f"❌ Send a prompt of 1–{MAX_PROMPT_CHARS} characters, "
                "or attach a .txt/.md file.",
                reply_markup=_digest_cancel(),
            )
            return
        await _save_prompt(message, actor, kind, text)
        return

    if kind == "dgtemp":
        value = digest.parse_temperature(text)
        if value is None:
            _awaiting[actor] = ("dgtemp", None)
            await message.answer(
                "❌ Send a number from 0 to 2, e.g. 0.8.", reply_markup=_digest_cancel()
            )
            return
        await digest.set_setting(digest.SETTING_TEMPERATURE, f"{value:g}")
        screen, markup = await _digest_screen(f"🌡 Temperature set to {value:g}.")
        await message.answer(screen, reply_markup=markup)
        return

    chat, error = await _resolve_channel(message, text)
    if chat is None:
        _awaiting[actor] = ("dgadd", None)
        await message.answer(error, reply_markup=_digest_cancel())
        return
    await digest.add_channel(chat.id, chat.title or chat.username or str(chat.id), actor)
    notice = f"✅ Added: <b>{html.escape(chat.title or str(chat.id))}</b>"
    try:
        member = await bot.get_chat_member(chat.id, get_bot_id())
        if member.status not in ("administrator", "creator"):
            raise ValueError
    except Exception:  # noqa: BLE001 - not a member / not an admin
        notice += "\n⚠️ The bot is not an admin there yet — it will not see posts."
    screen, markup = await _digest_screen(notice)
    await message.answer(screen, reply_markup=markup)


async def _save_prompt(message: Message, actor: int, kind: str, text: str) -> None:
    """Store the prompt typed by the admin or read from a file, then show the panel."""
    _awaiting.pop(actor, None)
    key = digest.SETTING_PROMPT if kind == "dgprompt" else digest.SETTING_MODIFIER
    await digest.set_setting(key, text)
    screen, markup = await _digest_screen("✅ Prompt saved.")
    await message.answer(screen, reply_markup=markup)


def _awaiting_prompt_file(message: Message) -> bool:
    """A document sent while the panel waits for the digest prompt or modifier."""
    user = message.from_user
    return (
        user is not None
        and message.document is not None
        and message.chat.type == "private"
        and config.is_admin(user.id)
        and _awaiting.get(user.id, ("", None))[0] in ("dgprompt", "dgmod")
    )


@router.message(_awaiting_prompt_file)
async def on_prompt_file(message: Message) -> None:
    """The prompt as a plain-text file: 32768 characters do not fit a message."""
    user, doc = message.from_user, message.document
    kind = _awaiting[user.id][0]
    if detect_file_type(doc.file_name, doc.mime_type) != "txt":
        await message.answer(
            "❌ Attach the prompt as a plain-text file (.txt/.md), or send it "
            f"as a message of up to {MAX_PROMPT_CHARS} characters.",
            reply_markup=_digest_cancel(),
        )
        return
    if doc.file_size and doc.file_size > _MAX_PROMPT_FILE_BYTES:
        await message.answer(
            "❌ The file is too large: the prompt is limited to "
            f"{MAX_PROMPT_CHARS} characters.",
            reply_markup=_digest_cancel(),
        )
        return
    try:
        file = await message.bot.get_file(doc.file_id)
        buffer = await message.bot.download_file(file.file_path)
        data = buffer.read()
    except Exception:  # noqa: BLE001 - any download failure is final
        logger.warning("Could not download a digest prompt file from %s", user.id)
        await message.answer(
            "❌ Could not download the file. Please try again.",
            reply_markup=_digest_cancel(),
        )
        return
    text = decode_text_bytes(data).strip()
    if not text or len(text) > MAX_PROMPT_CHARS:
        await message.answer(
            f"❌ Send a prompt of 1–{MAX_PROMPT_CHARS} characters.",
            reply_markup=_digest_cancel(),
        )
        return
    await _save_prompt(message, user.id, kind, text)


# --- Digest test: summarise messages sent to the bot ---------------------------------

MAX_TEST_MESSAGES = 200


def _test_markup(count: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(_button(f"▶️ Summarize ({count})", "adm:dgqr"))
    b.row(_button("✖ Cancel", "adm:dg"))
    return b.as_markup()


def _test_text(count: int) -> str:
    return (
        "🧪 <b>Digest test</b>\n\n"
        "Send or forward several messages from a conversation, then press "
        "<b>Summarize</b>. The result comes back here with the current model and "
        "prompt; nothing is stored or posted to a channel.\n\n"
        f"Collected: <b>{count}</b> (up to {MAX_TEST_MESSAGES})"
    )


def _sample_author(message: Message) -> str:
    origin = getattr(message, "forward_origin", None)
    if origin is not None:
        chat = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
        return (
            getattr(getattr(origin, "sender_user", None), "full_name", None)
            or getattr(origin, "sender_user_name", None)
            or getattr(chat, "title", None)
            or ""
        )
    return message.from_user.full_name if message.from_user else ""


def _collecting_test(message: Message) -> bool:
    user = message.from_user
    return (
        user is not None
        and user.id in _test_state
        and message.chat.type == "private"
        and config.is_admin(user.id)
        and not (message.text or "").startswith("/")
    )


@router.message(_collecting_test)
async def on_test_message(message: Message) -> None:
    state = _test_state.get(message.from_user.id)
    text = (message.text or message.caption or "").strip()
    if state is None or not text or len(state["samples"]) >= MAX_TEST_MESSAGES:
        return
    origin = getattr(message, "forward_origin", None)
    state["samples"].append(
        SimpleNamespace(
            author=_sample_author(message),
            created_at=getattr(origin, "date", None) or message.date,
            text=text,
        )
    )
    status = state["status"]
    try:
        await status.edit_text(
            _test_text(len(state["samples"])),
            reply_markup=_test_markup(len(state["samples"])),
        )
    except Exception as exc:  # noqa: BLE001 - a lost counter update is harmless
        logger.debug("Could not update the test counter: %s", exc)


async def _digest_test_action(callback: CallbackQuery, actor: int, action: str) -> None:
    message = callback.message
    if message is None or message.chat.type != "private":
        await safe_answer_callback(
            callback, "The test works only in a private chat with the bot", show_alert=True
        )
        return
    if action == "dgq":
        _test_state[actor] = {"samples": [], "status": message}
        await _show(callback, _test_text(0), _test_markup(0))
        await safe_answer_callback(callback)
        return

    state = _test_state.get(actor)
    if state is None or not state["samples"]:
        await safe_answer_callback(callback, "Nothing collected yet", show_alert=True)
        return
    await safe_answer_callback(callback, "Summarizing…")
    samples = state["samples"]
    await _show(
        callback,
        f"⏳ <b>Summarizing {len(samples)} message(s)…</b>",
        InlineKeyboardMarkup(inline_keyboard=[]),
    )
    _test_state.pop(actor, None)
    try:
        report = await digest.run_test(samples, actor)
        notice = (
            "🧪 Test done."
            if report.posted
            else f"⚠️ Test failed: {html.escape(report.error or 'unknown error')}"
        )
    except Exception:
        logger.exception("Digest test failed")
        notice = "❌ The test failed, see the log."
    await _digest_show(callback, notice)
