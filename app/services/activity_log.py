"""Global activity logging → Telegram LOG_CHANNEL_ID (and optional per-group log)."""

from __future__ import annotations

import html
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from aiogram import Bot
from aiogram.enums import ParseMode

from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()


def _esc(v: Any) -> str:
    return html.escape(str(v if v is not None else "—"))


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _user_line(
    telegram_id: int | None = None,
    username: str | None = None,
    name: str | None = None,
) -> str:
    uname = f"@{username}" if username else "—"
    return (
        f"User: <b>{_esc(name or '—')}</b> ({_esc(uname)})\n"
        f"ID: <code>{telegram_id or '—'}</code>"
    )


async def log_event(
    bot: Optional[Bot],
    event_type: str,
    text: str,
    *,
    group_log_chat_id: Optional[int] = None,
) -> None:
    """Send a formatted log line to the global logs channel and optional group log."""
    if not bot:
        try:
            from app.bot import get_bot

            bot = get_bot()
        except Exception:
            bot = None
    if not bot:
        return

    body = (
        f"<b>LOG</b> · <code>{_esc(event_type)}</code>\n"
        f"<i>{_stamp()}</i>\n\n"
        f"{text}"
    )[:4000]

    targets: list[int] = []
    global_id = getattr(settings, "log_channel_id", None)
    if global_id:
        try:
            targets.append(int(global_id))
        except Exception:
            pass
    if group_log_chat_id:
        try:
            targets.append(int(group_log_chat_id))
        except Exception:
            pass

    for cid in dict.fromkeys(targets):
        try:
            await bot.send_message(cid, body, parse_mode=ParseMode.HTML)
        except Exception as exc:
            logger.warning("log_event failed chat=%s: %s", cid, exc)


async def log_user(
    event_type: str,
    *,
    telegram_id: int | None = None,
    username: str | None = None,
    name: str | None = None,
    detail: str = "",
    bot: Optional[Bot] = None,
) -> None:
    lines = [_user_line(telegram_id, username, name)]
    if detail:
        lines.append(detail)
    await log_event(bot, event_type, "\n".join(lines))


async def log_claim(
    event_type: str,
    *,
    telegram_id: int | None = None,
    username: str | None = None,
    name: str | None = None,
    code: str = "",
    reward: str = "",
    title: str = "",
    reason: str = "",
    claim_id: int | None = None,
    bot: Optional[Bot] = None,
) -> None:
    lines = [_user_line(telegram_id, username, name)]
    if claim_id is not None:
        lines.append(f"Claim ID: <code>{claim_id}</code>")
    lines.append(f"QR: <code>{_esc(code)}</code>")
    if title:
        lines.append(f"Title: {_esc(title)}")
    if reward:
        lines.append(f"Reward: <b>{_esc(reward)}</b>")
    if reason:
        lines.append(f"Reason: {_esc(reason)}")
    await log_event(bot, event_type, "\n".join(lines))


async def log_withdraw(
    event_type: str,
    *,
    telegram_id: int | None = None,
    username: str | None = None,
    name: str | None = None,
    amount: str = "",
    method: str = "",
    details: str = "",
    reason: str = "",
    withdrawal_id: int | None = None,
    admin: str = "",
    bot: Optional[Bot] = None,
) -> None:
    lines = [_user_line(telegram_id, username, name)]
    if withdrawal_id is not None:
        lines.append(f"Withdrawal ID: <code>{withdrawal_id}</code>")
    lines.append(f"Amount: <b>{_esc(amount)}</b>")
    lines.append(f"Method: {_esc(method or '—')}")
    if details:
        lines.append(f"Details: <code>{_esc(details)}</code>")
    if reason:
        lines.append(f"Reason: {_esc(reason)}")
    if admin:
        lines.append(f"Admin: {_esc(admin)}")
    await log_event(bot, event_type, "\n".join(lines))


async def log_admin(
    event_type: str,
    *,
    admin_id: int | None = None,
    admin_username: str | None = None,
    detail: str = "",
    target: str = "",
    bot: Optional[Bot] = None,
) -> None:
    lines = [
        f"Admin: <b>{_esc(admin_username or '—')}</b> (<code>{admin_id or '—'}</code>)",
    ]
    if target:
        lines.append(f"Target: {_esc(target)}")
    if detail:
        lines.append(detail)
    await log_event(bot, event_type, "\n".join(lines))


async def log_group(
    event_type: str,
    *,
    chat_id: int | None = None,
    chat_title: str | None = None,
    actor_id: int | None = None,
    actor_username: str | None = None,
    target_id: int | None = None,
    target_username: str | None = None,
    detail: str = "",
    bot: Optional[Bot] = None,
    also_group_log: bool = True,
) -> None:
    lines = [
        f"Group: <b>{_esc(chat_title or '—')}</b> (<code>{chat_id or '—'}</code>)",
        f"Actor: @{_esc(actor_username or '—')} (<code>{actor_id or '—'}</code>)",
    ]
    if target_id is not None or target_username:
        lines.append(
            f"Target: @{_esc(target_username or '—')} (<code>{target_id or '—'}</code>)"
        )
    if detail:
        lines.append(detail)
    await log_event(
        bot,
        event_type,
        "\n".join(lines),
        group_log_chat_id=chat_id if also_group_log else None,
    )


async def log_system(
    event_type: str,
    detail: str = "",
    bot: Optional[Bot] = None,
) -> None:
    await log_event(bot, event_type, detail or "—")
