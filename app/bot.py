"""Telegram bot using aiogram 3.x – single polling instance."""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    WebAppInfo,
)

from app.config import get_settings
from app.services.premium_emoji import pe
from app.db import get_db_context
from app.models import UserStatus
from app.services import force_join_service, qr_service, settings_service, user_service
from app.services import message_templates as msg_tpl
from app.services.notification_service import set_bot
from app.services.wallet_service import get_transactions
from app.services.withdrawal_service import create_withdrawal

logger = logging.getLogger(__name__)
settings = get_settings()

# User bot (claim / wallet / menu) — PRIVATE chats only
router = Router(name="user_bot")
router.message.filter(F.chat.type == ChatType.PRIVATE)
# Allow callbacks even if message is missing chat type edge-cases
# No global callback type filter — individual handlers check chat when needed.

# Group: ignore user menu; optional soft redirect for /start
group_guard = Router(name="group_guard")
group_guard.message.filter(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))

_bot: Optional[Bot] = None
_dp: Optional[Dispatcher] = None
_polling_task: Optional[asyncio.Task] = None


def cents_to_usd(cents: int) -> str:
    return f"${cents / 100:.2f}"


async def text_animation_enabled(session=None) -> bool:
    """Global toggle for Processing… text animations on claim/withdraw/submit."""
    try:
        if session is not None:
            from app.services.settings_service import get_setting
            v = await get_setting(session, "text_animation_enabled")
            if v is not None:
                return str(v).lower() in ("1", "true", "yes", "on")
        from app.db import get_db_context
        from app.services.settings_service import get_setting
        async with get_db_context() as s:
            v = await get_setting(s, "text_animation_enabled")
            if v is None:
                return True
            return str(v).lower() in ("1", "true", "yes", "on")
    except Exception:
        return True


async def sending_status(bot: Bot, chat_id: int):
    """Smooth Processing animation; finish() deletes the status message.
    Honours text_animation_enabled setting (claim / withdraw / submit flows).
    """
    class _Noop:
        async def finish(self):
            return

    try:
        enabled = await text_animation_enabled()
    except Exception:
        enabled = True
    if not enabled:
        return _Noop()

    stop = asyncio.Event()
    status = None
    task = None
    frames = [
        "<b>Processing</b>  ·",
        "<b>Processing</b>  ··",
        "<b>Processing</b>  ···",
        "<b>Please wait</b>  ·",
        "<b>Please wait</b>  ··",
        "<b>Please wait</b>  ···",
    ]
    try:
        await bot.send_chat_action(chat_id, "typing")
    except Exception:
        pass

    async def _run():
        nonlocal status
        idx = 0
        try:
            status = await bot.send_message(chat_id, frames[0], parse_mode=ParseMode.HTML)
            while not stop.is_set():
                await asyncio.sleep(0.45)
                if stop.is_set():
                    break
                idx = (idx + 1) % len(frames)
                try:
                    await bot.edit_message_text(
                        frames[idx],
                        chat_id=chat_id,
                        message_id=status.message_id,
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass
        except Exception:
            pass

    task = asyncio.create_task(_run())

    class _Handle:
        async def finish(self):
            stop.set()
            if task:
                try:
                    await asyncio.wait_for(task, timeout=1.5)
                except Exception:
                    task.cancel()
            if status:
                try:
                    await bot.delete_message(chat_id, status.message_id)
                except Exception:
                    pass

    return _Handle()


async def answer_with_menu(target, text: str, *, parse_mode=ParseMode.HTML, extra_kb=None):
    """Send text + always refresh the reply keyboard from current button config."""
    cfg = await load_btn_cfg()
    kwargs = {"text": text, "reply_markup": main_menu_kb(cfg)}
    if parse_mode:
        kwargs["parse_mode"] = parse_mode
    try:
        if hasattr(target, "answer"):
            await target.answer(**kwargs)
        else:
            await target.bot.send_message(target.chat.id, **kwargs)
    except Exception:
        kwargs.pop("parse_mode", None)
        if hasattr(target, "answer"):
            await target.answer(text, reply_markup=main_menu_kb(cfg))
    if extra_kb is not None:
        try:
            if hasattr(target, "answer"):
                await target.answer("Quick actions:", reply_markup=extra_kb)
        except Exception:
            pass


_BTN_CFG_CACHE: dict | None = None


async def load_btn_cfg() -> dict:
    """Load button labels/icons from DB and cache for sync keyboard builders."""
    global _BTN_CFG_CACHE
    from app.services import button_config as btn_cfg

    try:
        async with get_db_context() as session:
            _BTN_CFG_CACHE = await btn_cfg.get_all_buttons(session)
    except Exception:
        from app.services import button_config as btn_cfg
        _BTN_CFG_CACHE = dict(btn_cfg.DEFAULT_BUTTONS)
    return _BTN_CFG_CACHE or dict(btn_cfg.DEFAULT_BUTTONS)


def _cfg(cfg: dict | None = None) -> dict:
    from app.services import button_config as btn_cfg
    return cfg or _BTN_CFG_CACHE or btn_cfg.DEFAULT_BUTTONS





def _kb_btn(cfg: dict, key: str) -> KeyboardButton:
    """Reply keyboard button from config (text + optional style/icon)."""
    from app.services import button_config as btn_cfg

    meta = (cfg or {}).get(key) or btn_cfg.DEFAULT_BUTTONS.get(key) or {
        "text": key,
        "style": "primary",
        "icon": None,
    }
    text = str(meta.get("text") or key)[:64]
    style = meta.get("style") or "primary"
    icon = meta.get("icon")
    icon_s = str(icon).strip() if icon else ""

    attempts = []
    if icon_s:
        attempts.append({"text": text, "style": style, "icon_custom_emoji_id": icon_s})
        attempts.append({"text": text, "icon_custom_emoji_id": icon_s})
    attempts.append({"text": text, "style": style})
    attempts.append({"text": text})
    for kw in attempts:
        try:
            return KeyboardButton(**kw)
        except (TypeError, ValueError):
            continue
    return KeyboardButton(text=text)

def _ik_btn(cfg: dict, key: str, **extra) -> InlineKeyboardButton:
    """Inline button from config; supports style + premium emoji id with fallbacks."""
    from app.services import button_config as btn_cfg

    meta = (cfg or {}).get(key) or btn_cfg.DEFAULT_BUTTONS.get(key) or {
        "text": key,
        "style": "primary",
        "icon": None,
    }
    text = str(meta.get("text") or key)[:64]
    style = (meta.get("style") or "primary")
    icon = meta.get("icon")
    icon_s = str(icon).strip() if icon else ""

    # Try full (style + premium emoji), then subsets, then plain
    attempts = []
    if icon_s and style:
        attempts.append({"text": text, "style": style, "icon_custom_emoji_id": icon_s, **extra})
    if icon_s:
        attempts.append({"text": text, "icon_custom_emoji_id": icon_s, **extra})
    if style:
        attempts.append({"text": text, "style": style, **extra})
    attempts.append({"text": text, **extra})

    last_err = None
    for kw in attempts:
        try:
            return InlineKeyboardButton(**kw)
        except (TypeError, ValueError) as e:
            last_err = e
            continue
    return InlineKeyboardButton(text=text, **{k: v for k, v in extra.items() if k in ("callback_data", "url", "web_app")})


def main_menu_kb(cfg: dict | None = None) -> ReplyKeyboardMarkup:
    """Clear 2-column menu: money actions first, then info."""
    from app.services import button_config as btn_cfg

    c = _cfg(cfg)
    return ReplyKeyboardMarkup(
        keyboard=[
            [_kb_btn(c, "balance"), _kb_btn(c, "withdraw")],
            [_kb_btn(c, "my_claims"), _kb_btn(c, "history")],
            [_kb_btn(c, "how_to_claim"), _kb_btn(c, "help")],
            [_kb_btn(c, "support")],
        ],
        resize_keyboard=True,
        input_field_placeholder="Menu · Balance · Withdraw · Claims…",
    )


def nav_kb(cfg: dict | None = None) -> InlineKeyboardMarkup:
    """Inline hub — always shown after actions so user knows next step."""
    from app.services import button_config as btn_cfg

    c = _cfg(cfg)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _ik_btn(c, "balance", callback_data="menu:balance"),
                _ik_btn(c, "withdraw", callback_data="menu:withdraw"),
            ],
            [
                _ik_btn(c, "my_claims", callback_data="menu:claims"),
                _ik_btn(c, "history", callback_data="menu:history"),
            ],
            [
                _ik_btn(c, "help", callback_data="menu:help"),
                _ik_btn(c, "home", callback_data="menu:home"),
            ],
        ]
    )


def home_text(name: str) -> str:
    return (
        f"<b>Hi, {name}!</b>\n\n"
        f"What do you want to do?\n\n"
        f"<b>1.</b> Wait for a QR reward in private chat\n"
        f"<b>2.</b> Tap <b>CLAIM QR</b> → scan → <b>Submit Claim</b>\n"
        f"<b>3.</b> After approval, open <b>Balance</b> / <b>Withdraw</b>\n\n"
        f"Use the menu below anytime."
    )


def force_join_kb(channels, cfg: dict | None = None) -> InlineKeyboardMarkup:
    from app.services import button_config as btn_cfg

    c = _cfg(cfg)
    buttons = []
    for ch in channels:
        url = ch.invite_url
        if not url and ch.username:
            url = f"https://t.me/{ch.username.lstrip('@')}"
        if url:
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"📢 Join · {ch.title}",
                        url=url,
                        style="primary",
                    )
                ]
            )
    buttons.append(
        [_ik_btn(c, "check_join", callback_data="check_membership")]
    )
    return InlineKeyboardMarkup(inline_keyboard=buttons)



def claim_flow_kb(code: str, payment_link: str | None = None, cfg: dict | None = None) -> InlineKeyboardMarkup:
    """Submit + Cancel, plus optional Open Link button."""
    from app.services import button_config as btn_cfg
    c = _cfg(cfg)
    rows = []
    if payment_link:
        rows.append([_ik_btn(c, "open_link", url=payment_link)])
    rows.append([
        _ik_btn(c, "submit_claim", callback_data=f"submit_claim:{code}"),
    ])
    rows.append([
        _ik_btn(c, "cancel", callback_data="cancel_claim"),
        _ik_btn(c, "home", callback_data="menu:home"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def notify_claim_kb(code: str, payment_link: str | None = None, cfg: dict | None = None) -> InlineKeyboardMarkup:
    """Public notify: only CLAIM — no link/QR until user wins the claim race."""
    from app.services import button_config as btn_cfg
    c = _cfg(cfg)
    rows = [[_ik_btn(c, "claim_qr", callback_data=f"claim:{code}")]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def claim_button(code: str, cfg: dict | None = None) -> InlineKeyboardMarkup:
    from app.services import button_config as btn_cfg

    c = _cfg(cfg)
    return InlineKeyboardMarkup(
        inline_keyboard=[[_ik_btn(c, "claim_qr", callback_data=f"claim:{code}")]]
    )


def submit_claim_button(code: str, cfg: dict | None = None) -> InlineKeyboardMarkup:
    from app.services import button_config as btn_cfg

    c = _cfg(cfg)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_ik_btn(c, "submit_claim", callback_data=f"submit_claim:{code}")],
            [_ik_btn(c, "cancel", callback_data="cancel_claim")],
        ]
    )


def withdraw_cancel_kb() -> InlineKeyboardMarkup:
    """Shown under withdraw prompts so user can exit anytime."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _ik_btn(c, "cancel", callback_data="payout:cancel")
            ]
        ]
    )


def payout_method_kb(cfg: dict | None = None) -> InlineKeyboardMarkup:
    from app.services import button_config as btn_cfg
    c = _cfg(cfg)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_ik_btn(c, "upi", callback_data="payout:upi")],
            [_ik_btn(c, "binance", callback_data="payout:binance")],
            [_ik_btn(c, "cancel", callback_data="payout:cancel")],
        ]
    )


def after_claim_kb(cfg: dict | None = None) -> InlineKeyboardMarkup:
    from app.services import button_config as btn_cfg
    c = _cfg(cfg)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _ik_btn(c, "view_balance", callback_data="menu:balance"),
                _ik_btn(c, "withdraw", callback_data="menu:withdraw"),
            ],
            [_ik_btn(c, "my_claims", callback_data="menu:claims")],
        ]
    )


# ---------------------------------------------------------------------------
# FSM
# ---------------------------------------------------------------------------

class WithdrawStates(StatesGroup):
    waiting_amount = State()
    waiting_payout_details = State()


class SupportStates(StatesGroup):
    waiting_message = State()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def typing(bot: Bot, chat_id: int, seconds: float = 0) -> None:
    """No-op — typing bubbles removed for maximum response speed."""
    return


async def uploading_photo(bot: Bot, chat_id: int, seconds: float = 0) -> None:
    """No-op — upload bubbles removed for maximum response speed."""
    return


async def uploading_video(bot: Bot, chat_id: int, seconds: float = 0) -> None:
    """No-op — upload bubbles removed for maximum response speed."""
    return


async def _send_already_claimed(
    target,
    bot: Bot,
    code: str,
    *,
    session=None,
    qr=None,
) -> None:
    """Already-claimed message with clickable claimer name + profile button."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload
    from app.models import QRClaim, QRCode as QRModel, User

    claimer = None
    code_u = code.upper().strip()

    async def _load_claimer(sess) -> Optional[User]:
        # 1) QR.claimed_by relationship
        row = (
            await sess.execute(
                select(QRModel)
                .options(selectinload(QRModel.claimed_by))
                .where(QRModel.code == code_u)
            )
        ).scalar_one_or_none()
        if row and row.claimed_by is not None:
            return row.claimed_by
        # 2) Direct user id on QR
        if row and row.claimed_by_user_id:
            u = (
                await sess.execute(
                    select(User).where(User.id == row.claimed_by_user_id)
                )
            ).scalar_one_or_none()
            if u:
                return u
        # 3) Latest claim row for this QR
        qr_id = row.id if row else None
        if qr_id is None and qr is not None:
            qr_id = getattr(qr, "id", None)
        if qr_id is not None:
            claim = (
                await sess.execute(
                    select(QRClaim)
                    .options(selectinload(QRClaim.user))
                    .where(QRClaim.qr_code_id == qr_id)
                    .order_by(QRClaim.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if claim is not None:
                if getattr(claim, "user", None) is not None:
                    return claim.user
                u = (
                    await sess.execute(
                        select(User).where(User.id == claim.user_id)
                    )
                ).scalar_one_or_none()
                if u:
                    return u
        return None

    try:
        if session is not None:
            claimer = await _load_claimer(session)
        if claimer is None:
            async with get_db_context() as sess:
                claimer = await _load_claimer(sess)
    except Exception:
        logger.exception("Failed to resolve claimer for %s", code)
        claimer = None

    claimer_line = "another user"
    buttons = []

    if claimer is not None:
        first = (claimer.first_name or "").strip()
        last = (claimer.last_name or "").strip()
        uname = (claimer.username or "").strip()
        display = " ".join(x for x in (first, last) if x).strip()
        if not display:
            display = f"@{uname}" if uname else f"User {claimer.telegram_id}"
        safe = (
            display.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        if uname:
            claimer_line = f'<a href="https://t.me/{uname}">{safe}</a>'
            if not display.startswith("@"):
                claimer_line += f" (<a href=\"https://t.me/{uname}\">@{uname}</a>)"
            buttons.append(
                [
                    _ik_btn(
                        _cfg(None),
                        "open_claimer_profile",
                        url=f"https://t.me/{uname}",
                    )
                ]
            )
        else:
            # text_mention style link by telegram id
            claimer_line = (
                f'<a href="tg://user?id={claimer.telegram_id}">{safe}</a>'
            )

    buttons.append(
        [
            _ik_btn(_cfg(None), "balance", callback_data="menu:balance"),
            _ik_btn(_cfg(None), "help", callback_data="menu:help"),
        ]
    )
    claimer_kb = InlineKeyboardMarkup(inline_keyboard=buttons)

    # Prefer admin-editable template; never attach QR image
    try:
        if session is not None:
            text = await msg_tpl.get_rendered(
                session,
                "msg_already_claimed",
                code=code_u,
                claimer=claimer_line,
            )
        else:
            async with get_db_context() as sess:
                text = await msg_tpl.get_rendered(
                    sess,
                    "msg_already_claimed",
                    code=code_u,
                    claimer=claimer_line,
                )
    except Exception:
        text = (
            f"<b>Already claimed</b>\n\n"
            f"Claimed by: {claimer_line}\n"
            f"Code: <code>{code_u}</code>\n\n"
            f"Only one user can claim each QR."
        )
    try:
        if hasattr(target, "answer"):
            await target.answer(
                text, parse_mode=ParseMode.HTML, reply_markup=claimer_kb
            )
        else:
            await bot.send_message(
                chat_id=target.chat.id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=claimer_kb,
            )
    except Exception:
        plain = (
            f"Already claimed\n\n"
            f"Claimed by: {getattr(claimer, 'username', None) and '@' + claimer.username or (claimer.first_name if claimer else 'another user')}\n"
            f"Code: {code_u}\n"
            f"Each QR can only be claimed once."
        )
        try:
            if hasattr(target, "answer"):
                await target.answer(plain, reply_markup=claimer_kb)
            else:
                await bot.send_message(
                    chat_id=target.chat.id, text=plain, reply_markup=claimer_kb
                )
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Groups: do not run user bot here
# ---------------------------------------------------------------------------

@group_guard.message(CommandStart())
@group_guard.message(Command("start"))
async def group_start_redirect(message: Message):
    """In groups: no menu keyboard — point users to private chat."""
    try:
        async with get_db_context() as session:
            gtxt = await msg_tpl.get_template(session, "msg_group_private_only")
        await message.reply(
            gtxt,
            parse_mode=ParseMode.HTML,
            reply_markup=ReplyKeyboardRemove(),
        )
    except Exception:
        pass


@group_guard.message(
    F.text.in_(
        {
            "How to Claim",
            "Balance",
            "Wallet",
            "My Claims",
            "Withdraw",
            "History",
            "Transaction History",
            "Support",
            "Help",
        }
    )
)
async def group_ignore_menu(message: Message):
    """Strip reply-keyboard spam in groups if a user still has the private menu open."""
    try:
        await message.reply(
            "Menu works only in private chat with the bot.",
            reply_markup=ReplyKeyboardRemove(),
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# /start
# ---------------------------------------------------------------------------

@router.message(CommandStart())
@router.message(Command("start"))
async def cmd_start(message: Message, bot: Bot):
    """Welcome + menu. Always answers in private chat."""
    if not message.from_user:
        return
    chat_id = message.chat.id
    name = message.from_user.first_name or "there"
    cfg = None
    try:
        cfg = await load_btn_cfg()
    except Exception:
        cfg = None

    try:
        async with get_db_context() as session:
            await user_service.get_or_create_user(
                session,
                telegram_id=message.from_user.id,
                username=message.from_user.username,
                first_name=message.from_user.first_name,
                last_name=message.from_user.last_name,
            )
            # Force-join (timeout so /start never hangs)
            try:
                force_enabled = await force_join_service.is_force_join_enabled(session)
                if force_enabled:
                    channels = await force_join_service.get_active_required_channels(session)
                    if channels:
                        try:
                            all_ok, missing = await asyncio.wait_for(
                                force_join_service.check_membership(
                                    bot, message.from_user.id, channels
                                ),
                                timeout=6.0,
                            )
                        except asyncio.TimeoutError:
                            all_ok, missing = True, []
                        if not all_ok and missing:
                            fj = await msg_tpl.get_template(session, "msg_force_join")
                            try:
                                await message.answer(
                                    fj,
                                    parse_mode=ParseMode.HTML,
                                    reply_markup=force_join_kb(missing, cfg),
                                )
                            except Exception:
                                await message.answer(
                                    f"{pe('lock')} Please join the required channels first.",
                                    reply_markup=force_join_kb(missing, cfg),
                                )
                            return
            except Exception:
                logger.exception("force join check failed on /start")

            try:
                from app.services.activity_log import log_user
                await log_user(
                    "USER_START",
                    telegram_id=message.from_user.id,
                    username=message.from_user.username,
                    name=message.from_user.first_name,
                    bot=bot,
                )
            except Exception:
                pass

            # Always use Bot Messages templates (admin panel edits apply here)
            body = await msg_tpl.get_template(session, "msg_welcome_body")
            text = await msg_tpl.get_rendered(
                session, "msg_welcome", name=name, welcome_body=body
            )
    except Exception:
        logger.exception("/start db failed for %s", message.from_user.id)
        text = (
            f"<b>Welcome, {name}!</b>\n\n"
            "Use the menu below to claim rewards, check balance, and withdraw."
        )

    # Deep-link claim
    parts = (message.text or "").split(maxsplit=1)
    payload = parts[1].strip() if len(parts) > 1 else ""
    if payload.startswith("claim_"):
        code = payload[len("claim_") :].strip().upper()
        if code:
            try:
                await message.answer(
                    f"{pe('wave')} Welcome!",
                    reply_markup=main_menu_kb(cfg),
                )
            except Exception:
                pass
            await _send_claim_preview(message, bot, code)
            return

    # Force new reply keyboard (Telegram caches old labels otherwise)
    try:
        await message.answer("\u200b", reply_markup=ReplyKeyboardRemove())
    except Exception:
        pass
    try:
        await message.answer(
            text,
            reply_markup=main_menu_kb(cfg),
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        logger.warning("Welcome HTML failed: %s", e)
        try:
            await message.answer(
                home_text(name),
                reply_markup=main_menu_kb(cfg),
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            await message.answer(f"Welcome, {name}!", reply_markup=main_menu_kb(cfg))

    try:
        await message.answer(
            "<b>Quick menu</b> — tap a button:",
            reply_markup=nav_kb(cfg),
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Menu handlers (text + callback)
# ---------------------------------------------------------------------------


@router.message(F.chat.type == ChatType.PRIVATE, F.text)
async def menu_label_dispatcher(message: Message, state: FSMContext, bot: Bot):
    """Match customized reply-keyboard labels (private only)."""
    if await state.get_state():
        raise SkipHandler()
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        raise SkipHandler()
    from app.services import button_config as btn_cfg
    try:
        cfg = await load_btn_cfg()
    except Exception:
        cfg = btn_cfg.DEFAULT_BUTTONS
    key = None
    norm = btn_cfg.strip_button_emoji(text).strip().lower()
    for k in (
        "how_to_claim",
        "balance",
        "my_claims",
        "withdraw",
        "history",
        "support",
        "help",
    ):
        raw = ((cfg.get(k) or {}).get("text") or (btn_cfg.DEFAULT_BUTTONS.get(k) or {}).get("text") or "")
        label = btn_cfg.strip_button_emoji(str(raw)).strip()
        if not label:
            continue
        if text == label or norm == label.lower() or norm == label.lower().replace("  ", " "):
            key = k
            break
        if norm.replace(" ", "") == label.lower().replace(" ", ""):
            key = k
            break
    if not key:
        mapping = {
            "how to claim": "how_to_claim",
            "balance": "balance",
            "wallet": "balance",
            "my claims": "my_claims",
            "withdraw": "withdraw",
            "history": "history",
            "transaction history": "history",
            "support": "support",
            "help": "help",
        }
        key = mapping.get(norm)
    if not key:
        raise SkipHandler()
    if key == "how_to_claim":
        await how_to_claim(message, bot)
    elif key == "balance":
        await balance_cmd(message, bot)
    elif key == "my_claims":
        await my_claims(message, bot)
    elif key == "withdraw":
        await withdraw_start(message, state, bot)
    elif key == "history":
        await tx_history(message, bot)
    elif key == "support":
        await support_start(message, state, bot)
    elif key == "help":
        await help_cmd(message, bot)



@router.callback_query(F.data == "menu:home")
async def menu_home_cb(callback: CallbackQuery, bot: Bot):
    await callback.answer()
    name = callback.from_user.first_name if callback.from_user else "there"
    cfg = await load_btn_cfg()
    try:
        await callback.message.answer(
            home_text(name),
            reply_markup=main_menu_kb(cfg),
            parse_mode=ParseMode.HTML,
        )
        await callback.message.answer(
            "<b>Quick menu</b> — tap a button:",
            reply_markup=nav_kb(cfg),
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        pass


@router.message(F.chat.type == ChatType.PRIVATE, F.text.in_({"How to Claim", "📖 How to Claim"}))
@router.callback_query(F.data == "menu:help")
async def how_to_claim(event: Message | CallbackQuery, bot: Bot):
    cfg = await load_btn_cfg()
    async with get_db_context() as _s:
        text = await msg_tpl.get_template(_s, "msg_how_to_claim")
    if isinstance(event, CallbackQuery):
        await event.answer()
        await event.message.answer(text, parse_mode=ParseMode.HTML, reply_markup=nav_kb(cfg))
    else:
        await event.answer(text, parse_mode=ParseMode.HTML, reply_markup=nav_kb(cfg))


@router.message(F.chat.type == ChatType.PRIVATE, F.text.in_({"Balance", "Wallet", "💼 Balance"}))
@router.callback_query(F.data == "menu:balance")
async def balance_cmd(event: Message | CallbackQuery, bot: Bot):
    user_obj = event.from_user
    if user_obj is None:
        return
    if isinstance(event, CallbackQuery):
        try:
            await event.answer()
        except Exception:
            pass
    c = await load_btn_cfg()
    try:
        async with get_db_context() as session:
            user = await user_service.get_or_create_user(
                session,
                telegram_id=user_obj.id,
                username=user_obj.username,
                first_name=user_obj.first_name,
                last_name=user_obj.last_name,
            )
            text = await msg_tpl.get_rendered(
                session,
                "msg_balance",
                balance=cents_to_usd(user.balance_cents),
                pending=cents_to_usd(int(user.pending_cents or 0)),
                total_earned=cents_to_usd(user.total_earned_cents),
            )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    _ik_btn(c, "withdraw", callback_data="menu:withdraw"),
                    _ik_btn(c, "history", callback_data="menu:history"),
                ]
            ]
        )
        if isinstance(event, CallbackQuery) and event.message:
            await event.message.answer(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif isinstance(event, Message):
            await event.answer(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception:
        logger.exception("balance_cmd failed")
        try:
            chat_id = event.message.chat.id if isinstance(event, CallbackQuery) else event.chat.id
            await bot.send_message(chat_id, "Could not load balance. Please try again.")
        except Exception:
            pass


@router.message(F.chat.type == ChatType.PRIVATE, F.text.in_({"History", "Transaction History", "📜 History"}))
@router.callback_query(F.data == "menu:history")
async def tx_history(event: Message | CallbackQuery, bot: Bot):
    user_obj = event.from_user
    chat_id = event.message.chat.id if isinstance(event, CallbackQuery) else event.chat.id
    if isinstance(event, CallbackQuery):
        await event.answer()
    async with get_db_context() as session:
        user = await user_service.get_or_create_user(
            session,
            telegram_id=user_obj.id,
            username=user_obj.username,
            first_name=user_obj.first_name,
            last_name=user_obj.last_name,
        )
        txs, total = await get_transactions(session, user.id, offset=0, limit=10)
    lines = [f"<b>Recent transactions</b> ({len(txs)} of {total})\n"]
    if not txs:
        lines.append("No transactions yet. Claim a reward to get started.")
    for t in txs:
        sign = "+" if t.amount_cents > 0 else ""
        lines.append(
            f"• <b>{t.type.value}</b>: {sign}{cents_to_usd(t.amount_cents)} "
            f"→ balance {cents_to_usd(t.balance_after_cents)}"
        )
    text = "\n".join(lines)
    if isinstance(event, CallbackQuery):
        await event.message.answer(text, parse_mode=ParseMode.HTML, reply_markup=nav_kb())
    else:
        await event.answer(text, parse_mode=ParseMode.HTML, reply_markup=nav_kb())


@router.message(F.chat.type == ChatType.PRIVATE, F.text.in_({"My Claims", "📋 My Claims"}))
@router.callback_query(F.data == "menu:claims")
async def my_claims(event: Message | CallbackQuery, bot: Bot):
    from sqlalchemy import select
    from app.models import QRClaim

    user_obj = event.from_user
    chat_id = event.message.chat.id if isinstance(event, CallbackQuery) else event.chat.id
    if isinstance(event, CallbackQuery):
        await event.answer()
    async with get_db_context() as session:
        user = await user_service.get_or_create_user(
            session,
            telegram_id=user_obj.id,
            username=user_obj.username,
            first_name=user_obj.first_name,
            last_name=user_obj.last_name,
        )
        result = await session.execute(
            select(QRClaim)
            .where(QRClaim.user_id == user.id)
            .order_by(QRClaim.created_at.desc())
            .limit(15)
        )
        claims = result.scalars().all()
    lines = ["<b>Your claims</b>\n"]
    if not claims:
        lines.append("No claims yet. Watch for reward notifications in this chat.")
    for c in claims:
        lines.append(
            f"#{c.id} — {cents_to_usd(c.reward_cents)} — <b>{c.status.value}</b>"
        )
    text = "\n".join(lines)
    if isinstance(event, CallbackQuery):
        await event.message.answer(text, parse_mode=ParseMode.HTML, reply_markup=nav_kb())
    else:
        await event.answer(text, parse_mode=ParseMode.HTML, reply_markup=nav_kb())


@router.message(F.chat.type == ChatType.PRIVATE, F.text.in_({"Help", "❓ Help"}))
async def help_cmd(message: Message, bot: Bot):
    cfg = await load_btn_cfg()
    async with get_db_context() as session:
        text = await msg_tpl.get_template(session, "msg_help")
    try:
        await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=nav_kb(cfg))
    except Exception:
        await message.answer(text, reply_markup=nav_kb(cfg))



@router.message(F.chat.type == ChatType.PRIVATE, F.text.in_({"Withdraw", "💸 Withdraw", "withdraw", "WITHDRAW", "💰 Withdraw"}))
@router.callback_query(F.data == "menu:withdraw")
async def withdraw_start(event: Message | CallbackQuery, state: FSMContext, bot: Bot):
    user_obj = event.from_user
    chat_id = event.message.chat.id if isinstance(event, CallbackQuery) else event.chat.id
    if isinstance(event, CallbackQuery):
        await event.answer()

    async def _reply(text: str, kb=None) -> None:
        if isinstance(event, CallbackQuery):
            await event.message.answer(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        else:
            await event.answer(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    async with get_db_context() as session:
        wd_on = await settings_service.get_setting_bool(
            session, "withdrawals_enabled", True
        )
        if not wd_on:
            await _reply("<b>Withdrawals disabled</b>\nPlease try again later.")
            return
        user = await user_service.get_or_create_user(
            session,
            telegram_id=user_obj.id,
            username=user_obj.username,
            first_name=user_obj.first_name,
            last_name=user_obj.last_name,
        )
        min_c = await settings_service.get_setting_int(
            session, "min_withdrawal_cents", 0
        )
        max_c = await settings_service.get_setting_int(
            session, "max_withdrawal_cents", settings.max_withdrawal_cents
        )
        bal = int(user.balance_cents or 0)
        # Block zero / below-minimum balance — do not enter withdraw FSM
        if bal <= 0:
            cfg = await load_btn_cfg()
            await _reply(
                f"<b>Insufficient balance</b>\n\n"
                f"Your balance is <b>{cents_to_usd(0)}</b>.\n"
                f"Claim and get rewards approved before withdrawing.",
                nav_kb(cfg),
            )
            return
        if bal < min_c:
            cfg = await load_btn_cfg()
            await _reply(
                f"<b>Balance too low</b>\n\n"
                f"Balance: <b>{cents_to_usd(bal)}</b>\n"
                f"Minimum withdrawal: <b>{cents_to_usd(min_c)}</b>\n\n"
                f"Earn more rewards before requesting a payout.",
                nav_kb(cfg),
            )
            return
        text = await msg_tpl.get_rendered(
            session,
            "msg_withdraw_start",
            balance=cents_to_usd(bal),
            min_amount=cents_to_usd(min_c),
            max_amount=cents_to_usd(max_c),
        )
        text = (
            text
            + "\n\nSend the amount in USD (example: <code>5.00</code>)."
            + "\nOr tap <b>Cancel</b> below to exit."
        )
        await _reply(text, withdraw_cancel_kb())
        await state.set_state(WithdrawStates.waiting_amount)


@router.message(WithdrawStates.waiting_amount)
async def withdraw_amount(message: Message, state: FSMContext, bot: Bot):
    raw = (message.text or "").strip().replace("$", "")
    try:
        amount = float(raw)
        if amount <= 0:
            raise ValueError
    except ValueError:
        await message.answer(
            "Invalid amount. Send a number like <code>5.00</code>.",
            parse_mode=ParseMode.HTML,
        )
        return
    amount_cents = int(round(amount * 100))
    async with get_db_context() as session:
        user = await user_service.get_or_create_user(
            session,
            telegram_id=message.from_user.id,
            username=message.from_user.username,
            first_name=message.from_user.first_name,
            last_name=message.from_user.last_name,
        )
        min_c = await settings_service.get_setting_int(
            session, "min_withdrawal_cents", 0
        )
        max_c = await settings_service.get_setting_int(
            session, "max_withdrawal_cents", settings.max_withdrawal_cents
        )
        bal = int(user.balance_cents or 0)
        if amount_cents > bal:
            await message.answer(
                f"<b>Insufficient balance</b>\n\n"
                f"You asked for <b>{cents_to_usd(amount_cents)}</b> but have "
                f"<b>{cents_to_usd(bal)}</b>.",
                parse_mode=ParseMode.HTML,
                reply_markup=withdraw_cancel_kb(),
            )
            return
        if amount_cents < min_c:
            await message.answer(
                f"Minimum withdrawal is <b>{cents_to_usd(min_c)}</b>.",
                parse_mode=ParseMode.HTML,
                reply_markup=withdraw_cancel_kb(),
            )
            return
        if amount_cents > max_c:
            await message.answer(
                f"Maximum withdrawal is <b>{cents_to_usd(max_c)}</b>.",
                parse_mode=ParseMode.HTML,
                reply_markup=withdraw_cancel_kb(),
            )
            return
    await state.update_data(amount_cents=amount_cents)
    await message.answer(
        f"<b>Payout method</b>\n\n"
        f"Amount: <b>{cents_to_usd(amount_cents)}</b>\n\n"
        f"How would you like to receive payment?\n"
        f"An admin will pay you manually after review.",
        parse_mode=ParseMode.HTML,
        reply_markup=payout_method_kb(),
    )
    await state.set_state(WithdrawStates.waiting_payout_details)


@router.callback_query(F.data.startswith("payout:"))
async def payout_method_cb(callback: CallbackQuery, state: FSMContext, bot: Bot):
    action = callback.data.split(":", 1)[1]
    await callback.answer()
    if action == "cancel":
        await state.clear()
        await callback.message.answer(
            "Withdrawal cancelled.",
            reply_markup=main_menu_kb(await load_btn_cfg()),
        )
        return
    if action not in ("upi", "binance"):
        return
    data = await state.get_data()
    if not data.get("amount_cents"):
        await state.clear()
        await callback.message.answer("Session expired. Start again with Withdraw.")
        return
    await state.update_data(payout_method=action.upper())
    prompt = (
        "Send your <b>UPI ID</b> (example: <code>name@upi</code>)."
        if action == "upi"
        else "Send your <b>Binance ID</b> / email / UID used for receiving funds."
    )
    await callback.message.answer(
        prompt + "\n\nOr tap <b>Cancel</b> below to exit.",
        parse_mode=ParseMode.HTML,
        reply_markup=withdraw_cancel_kb(),
    )
    await state.set_state(WithdrawStates.waiting_payout_details)


@router.message(WithdrawStates.waiting_payout_details)
async def withdraw_payout_details(message: Message, state: FSMContext, bot: Bot):
    details = (message.text or "").strip()
    if len(details) < 3:
        await message.answer(f"{pe('warn')} Please send a valid UPI ID or Binance ID.")
        return
    data = await state.get_data()
    amount_cents = data.get("amount_cents")
    method = data.get("payout_method", "UPI")
    if not amount_cents:
        await state.clear()
        await message.answer(f"{pe('clock')} Session expired. Use Withdraw from the menu.")
        return
    async with get_db_context() as session:
        user = await user_service.get_or_create_user(
            session,
            telegram_id=message.from_user.id,
            username=message.from_user.username,
            first_name=message.from_user.first_name,
            last_name=message.from_user.last_name,
        )
        try:
            w = await create_withdrawal(
                session,
                user.id,
                amount_cents,
                payout_method=method,
                payout_details=details[:255],
            )

            try:
                from app.services.activity_log import log_withdraw
                await log_withdraw(
                    "WITHDRAW_REQUEST",
                    telegram_id=message.from_user.id,
                    username=message.from_user.username,
                    name=message.from_user.first_name,
                    amount=cents_to_usd(amount_cents),
                    method=str(method or ""),
                    details=str(details or ""),
                    withdrawal_id=getattr(w, "id", None),
                    bot=bot,
                )
            except Exception:
                pass
            await message.answer(
                f"<b>Withdrawal submitted</b>\n\n"
                f"Amount: <b>{cents_to_usd(w.amount_cents)}</b>\n"
                f"Method: <b>{method}</b>\n"
                f"Details: <code>{details[:80]}</code>\n"
                f"Status: <b>Pending</b>\n\n"
                f"An admin will process this manually and mark it paid when complete.",
                parse_mode=ParseMode.HTML,
                reply_markup=main_menu_kb(await load_btn_cfg()),
            )
            # Notify admin panel via push event store is handled on API poll; optional TG to owner
            try:
                if settings.owner_telegram_id:
                    await bot.send_message(
                        settings.owner_telegram_id,
                        f"New withdrawal #{w.id}\n"
                        f"User: {message.from_user.id}\n"
                        f"Amount: {cents_to_usd(w.amount_cents)}\n"
                        f"{method}: {details[:80]}",
                    )
            except Exception:
                pass
        except ValueError as e:
            err = str(e)
            if err.startswith("MINIMUM"):
                await message.answer(f"{pe('down')} Amount is below the minimum withdrawal.")
            elif err.startswith("MAXIMUM"):
                await message.answer(f"{pe('chart')} Amount exceeds the maximum withdrawal.")
            elif err == "INSUFFICIENT_BALANCE":
                await message.answer(f"{pe('money')} Insufficient balance.")
            else:
                await message.answer(f"{pe('warn')} Could not create withdrawal. Please try again.")
            await message.answer(f"{pe('home')} Use the menu to continue.", reply_markup=main_menu_kb(await load_btn_cfg()))
    await state.clear()


# ---------------------------------------------------------------------------
# Support
# ---------------------------------------------------------------------------

@router.message(F.chat.type == ChatType.PRIVATE, F.text.in_({"Support", "🆘 Support"}))
@router.message(Command("support"))
async def support_start(event: Message | CallbackQuery, state: FSMContext, bot: Bot):
    """Open support prompt (reply keyboard or callback)."""
    user_obj = event.from_user
    if user_obj is None:
        return
    if isinstance(event, CallbackQuery):
        try:
            await event.answer()
        except Exception:
            pass
    c = await load_btn_cfg()
    try:
        await state.set_state(SupportStates.waiting_message)
        async with get_db_context() as session:
            text = await msg_tpl.get_template(session, "msg_support_start")
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[_ik_btn(c, "cancel", callback_data="support:cancel")]]
        )
        if isinstance(event, CallbackQuery) and event.message:
            await event.message.answer(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif isinstance(event, Message):
            await event.answer(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception:
        logger.exception("support_start failed")
        try:
            chat_id = event.message.chat.id if isinstance(event, CallbackQuery) else event.chat.id
            await bot.send_message(chat_id, "Could not open support. Please try again.")
        except Exception:
            pass




@router.callback_query(F.data == "menu:support")
async def menu_support_cb(callback: CallbackQuery, state: FSMContext, bot: Bot):
    await support_start(callback, state, bot)

@router.callback_query(F.data == "support:cancel")
async def support_cancel(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer("Cancelled")
    async with get_db_context() as _s:
        _t = await msg_tpl.get_template(_s, "msg_support_cancelled")
    await callback.message.answer(_t, parse_mode=ParseMode.HTML, reply_markup=main_menu_kb(await load_btn_cfg()))


@router.message(SupportStates.waiting_message)
async def support_message(message: Message, state: FSMContext, bot: Bot):
    from app.models import SupportTicket, TicketStatus

    text = (message.text or "").strip()
    if not text or len(text) < 3:
        await message.answer("Please send a longer message.")
        return
    async with get_db_context() as session:
        user = await user_service.get_or_create_user(
            session,
            telegram_id=message.from_user.id,
            username=message.from_user.username,
            first_name=message.from_user.first_name,
            last_name=message.from_user.last_name,
        )
        ticket = SupportTicket(
            user_id=user.id,
            subject=text[:80],
            message=text[:4000],
            status=TicketStatus.OPEN,
        )
        session.add(ticket)
        await session.commit()
        tid = ticket.id
    await state.clear()
    await message.answer(
        f"<b>Ticket #{tid} created</b>\n\nWe will reply in this chat.",
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu_kb(await load_btn_cfg()),
    )


# ---------------------------------------------------------------------------
# Claim flow
# ---------------------------------------------------------------------------

async def _send_claim_preview(
    target, bot: Bot, code: str, *, reserved: bool = False
) -> None:
    """Send QR image only to the user who successfully reserved the claim."""
    from app.services.qr_image_service import claim_payload, generate_qr_png_bytes

    code = code.upper().strip()
    chat_id = target.chat.id if hasattr(target, "chat") else target.message.chat.id
    async with get_db_context() as session:
        qr = await qr_service.get_qr_by_code(session, code)
        if not qr:
            await target.answer(f"{pe('cross')} Invalid or unknown QR code.")
            return
        st = qr.status.value if hasattr(qr.status, "value") else str(qr.status)
        # reserved=True: this caller just won the lock — show QR even if PENDING
        if not reserved:
            if st in ("CLAIMED", "PENDING", "APPROVED", "REJECTED"):
                await _send_already_claimed(target, bot, code, session=session, qr=qr)
                return
            if st in ("DISABLED", "EXPIRED"):
                await target.answer(
                    f"{pe('pause')} <b>QR not available</b>\n"
                    f"Status: <code>{st}</code>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=nav_kb(),
                )
                return
        else:
            # Winner path after reserve
            if st in ("DISABLED", "EXPIRED"):
                await target.answer(
                    f"{pe('pause')} QR not available (<code>{st}</code>).",
                    parse_mode=ParseMode.HTML,
                    reply_markup=nav_kb(),
                )
                return
            if st == "REJECTED":
                await target.answer(
                    f"{pe('cross')} This claim was closed by admin.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=nav_kb(),
                )
                return

        reward = cents_to_usd(qr.reward_cents)
        app_label = (getattr(qr, "app_name", None) or "QR task").strip()
        exp_line = "No expiry"
        if qr.expires_at:
            exp_line = qr.expires_at.strftime("%H:%M:%S UTC")
        pay_link = (getattr(qr, "payment_link", None) or "").strip()
        # link_line only if URL present — admin template uses {link_line}
        if pay_link:
            link_line = f"Link: {pay_link}\n"
        else:
            link_line = ""
        # Use ONLY admin-saved template (no hardcoded pe() append — that overwrote custom emoji)
        caption = await msg_tpl.get_rendered(
            session,
            "msg_new_task_caption",
            id=qr.id,
            app=app_label,
            reward=reward,
            expires=exp_line,
            code=qr.code,
            link=pay_link,
            link_line=link_line,
        )
        if qr.image_png:
            png = qr.image_png
        else:
            payload = claim_payload(qr.code, settings.bot_username or None)
            png = generate_qr_png_bytes(payload)
        photo = BufferedInputFile(png, filename=f"{qr.code}.png")

        try:
            await bot.send_photo(
                chat_id=chat_id,
                photo=photo,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=claim_flow_kb(
                    qr.code, getattr(qr, "payment_link", None), await load_btn_cfg()
                ),
            )
        except Exception:
            logger.exception("send claim QR photo failed code=%s", qr.code)
            try:
                await bot.send_message(
                    chat_id,
                    caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=claim_flow_kb(
                        qr.code, getattr(qr, "payment_link", None), await load_btn_cfg()
                    ),
                )
            except Exception:
                logger.exception("send claim QR caption failed code=%s", qr.code)



@router.callback_query(F.data.startswith("claim:"))
async def claim_callback(callback: CallbackQuery, bot: Bot):
    if not callback.from_user or not callback.data:
        await callback.answer()
        return
    code = callback.data.split(":", 1)[1].strip().upper()
    user = callback.from_user
    try:
        await callback.answer()
    except Exception:
        pass
    chat_id = callback.message.chat.id if callback.message else user.id
    anim = await sending_status(bot, chat_id)
    try:
        async with get_db_context() as session:
            db_user = await user_service.get_or_create_user(
                session,
                telegram_id=user.id,
                username=user.username,
                first_name=user.first_name,
                last_name=user.last_name,
            )
            if db_user.status != UserStatus.ACTIVE:
                await anim.finish()
                await bot.send_message(chat_id, f"{pe('ban')} Your account is disabled.")
                return

            maint = await settings_service.get_setting_bool(
                session, "maintenance_mode", False
            )
            if maint:
                await anim.finish()
                await bot.send_message(
                    chat_id, f"{pe('gear')} The bot is under maintenance. Please try later."
                )
                return
            claims_on = await settings_service.get_setting_bool(
                session, "claims_enabled", True
            )
            if not claims_on:
                await anim.finish()
                await bot.send_message(chat_id, f"{pe('pause')} Claims are temporarily disabled.")
                return

            force_enabled = await force_join_service.is_force_join_enabled(session)
            if force_enabled:
                channels = await force_join_service.get_active_required_channels(session)
                if channels:
                    all_ok, missing = await force_join_service.check_membership(
                        bot, user.id, channels
                    )
                    if not all_ok:
                        await anim.finish()
                        fj = await msg_tpl.get_template(session, "msg_force_join")
                        await bot.send_message(
                            chat_id,
                            fj,
                            parse_mode=ParseMode.HTML,
                            reply_markup=force_join_kb(missing, await load_btn_cfg()),
                        )
                        return
            # Log claim attempt
            try:
                from app.services.activity_log import log_claim
                await log_claim(
                    "CLAIM_TRY",
                    telegram_id=user.id,
                    username=user.username,
                    code=code,
                    bot=bot,
                )
            except Exception:
                pass

            # Atomic reserve: first user locks QR; others get already-claimed (no image)
            try:
                qr_locked = await qr_service.reserve_qr_atomic(
                    session, code=code, user_id=db_user.id
                )
                await session.commit()
            except ValueError as e:
                err = str(e)
                await anim.finish()
                if err == "QR_ALREADY_CLAIMED":
                    try:
                        from app.services.activity_log import log_claim
                        await log_claim(
                            "CLAIM_ALREADY_TAKEN",
                            telegram_id=user.id,
                            username=user.username,
                            code=code,
                            bot=bot,
                        )
                    except Exception:
                        pass
                    target = callback.message or callback
                    await _send_already_claimed(target, bot, code, session=None, qr=None)
                    return
                if err == "QR_EXPIRED":
                    await bot.send_message(
                        chat_id,
                        f"{pe('clock')} This QR has expired.",
                        parse_mode=ParseMode.HTML,
                        reply_markup=nav_kb(),
                    )
                    return
                if err == "QR_NOT_FOUND":
                    await bot.send_message(
                        chat_id, f"{pe('cross')} Invalid or unknown QR code."
                    )
                    return
                await bot.send_message(
                    chat_id,
                    f"{pe('pause')} <b>QR not available</b>\n<code>{err}</code>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=nav_kb(),
                )
                return
            try:
                from app.services.activity_log import log_claim
                await log_claim(
                    "CLAIM_RESERVED",
                    telegram_id=user.id,
                    username=user.username,
                    code=code,
                    reward=f"${(qr_locked.reward_cents or 0)/100:.2f}",
                    bot=bot,
                )
            except Exception:
                pass
        await anim.finish()
        target = callback.message or callback
        await _send_claim_preview(target, bot, code, reserved=True)
    except Exception:
        logger.exception("claim_callback failed code=%s", code)
        try:
            await anim.finish()
        except Exception:
            pass
        try:
            await bot.send_message(
                chat_id, f"{pe('warn')} Could not load this QR. Please try again or contact Support."
            )
        except Exception:
            pass


@router.callback_query(F.data.startswith("submit_claim:"))
async def submit_claim_callback(callback: CallbackQuery, bot: Bot):
    if not callback.from_user or not callback.data:
        try:
            await callback.answer()
        except Exception:
            pass
        return
    code = callback.data.split(":", 1)[1].strip().upper()
    user = callback.from_user
    try:
        await callback.answer("Submitting…")
    except Exception:
        pass
    chat_id = callback.message.chat.id if callback.message else user.id
    anim = await sending_status(bot, chat_id)
    try:
        async with get_db_context() as session:
            db_user = await user_service.get_or_create_user(
                session,
                telegram_id=user.id,
                username=user.username,
                first_name=user.first_name,
                last_name=user.last_name,
            )
            if db_user.status != UserStatus.ACTIVE:
                await anim.finish()
                await bot.send_message(chat_id, f"{pe('ban')} Your account is disabled.")
                return

            force_enabled = await force_join_service.is_force_join_enabled(session)
            if force_enabled:
                channels = await force_join_service.get_active_required_channels(session)
                if channels:
                    all_ok, missing = await force_join_service.check_membership(
                        bot, user.id, channels
                    )
                    if not all_ok:
                        await anim.finish()
                        await bot.send_message(
                            chat_id,
                            f"{pe('lock')} Please join all required channels first.",
                            reply_markup=force_join_kb(missing, await load_btn_cfg()),
                        )
                        return

            try:
                claim, qr = await qr_service.claim_qr_atomic(
                    session, code=code, user_id=db_user.id
                )
                from app.services import claim_service as _claim_svc

                auto = await _claim_svc.try_auto_approve(session, claim.id)
                if auto:
                    claim = auto

                app_label = (getattr(qr, "app_name", None) or "").strip()
                title_line = f"Task #{qr.id}" + (f" · {app_label}" if app_label else "")
                if claim.status.value == "APPROVED":
                    text = await msg_tpl.get_rendered(
                        session,
                        "msg_claim_approved",
                        title=title_line,
                        reward=cents_to_usd(qr.reward_cents),
                    )
                else:
                    text = await msg_tpl.get_rendered(
                        session,
                        "msg_claim_submitted",
                        title=title_line,
                        reward=cents_to_usd(qr.reward_cents),
                    )
                
                try:
                    from app.services.activity_log import log_claim
                    await log_claim(
                        "CLAIM_SUBMITTED",
                        telegram_id=user.id,
                        username=user.username,
                        code=code,
                        reward=cents_to_usd(qr.reward_cents) if qr else "",
                        title=title_line if "title_line" in dir() else code,
                        bot=bot,
                    )
                except Exception:
                    pass
                await anim.finish()
                if callback.message:
                    try:
                        await callback.message.edit_caption(
                            caption=text,
                            parse_mode=ParseMode.HTML,
                            reply_markup=after_claim_kb(await load_btn_cfg()),
                        )
                    except Exception:
                        await callback.message.answer(
                            text,
                            parse_mode=ParseMode.HTML,
                            reply_markup=after_claim_kb(await load_btn_cfg()),
                        )
                else:
                    await bot.send_message(
                        chat_id,
                        text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=after_claim_kb(await load_btn_cfg()),
                    )
                try:
                    if settings.owner_telegram_id:
                        await bot.send_message(
                            settings.owner_telegram_id,
                            f"New claim #{claim.id}\n"
                            f"QR: {qr.code}\n"
                            f"User: {user.id} (@{user.username or '—'})\n"
                            f"Reward: {cents_to_usd(qr.reward_cents)}\n"
                            f"Status: {claim.status.value}",
                        )
                except Exception:
                    pass
            except ValueError as e:
                await anim.finish()
                err = str(e)
                if err == "QR_ALREADY_CLAIMED":
                    await _send_already_claimed(
                        callback.message or callback, bot, code
                    )
                elif err == "QR_NOT_FOUND":
                    await bot.send_message(chat_id, f"{pe('cross')} Invalid or unknown QR code.")
                elif err == "QR_EXPIRED":
                    async with get_db_context() as _s:
                        _t = await msg_tpl.get_template(_s, "msg_qr_expired")
                    await bot.send_message(chat_id, _t, parse_mode=ParseMode.HTML, reply_markup=nav_kb())
                elif err.startswith("QR_"):
                    await bot.send_message(
                        chat_id,
                        f"This QR is not available ({err.replace('QR_', '')}).",
                    )
                else:
                    logger.exception("Claim error: %s", e)
                    await bot.send_message(
                        chat_id, f"{pe('warn')} Something went wrong. Please try again later."
                    )
    except Exception:
        logger.exception("submit_claim failed code=%s", code)
        try:
            await anim.finish()
        except Exception:
            pass
        try:
            await bot.send_message(
                chat_id, f"{pe('warn')} Could not submit claim. Please try again."
            )
        except Exception:
            pass


@router.callback_query(F.data == "cancel_claim")
async def cancel_claim_callback(callback: CallbackQuery):
    await callback.answer("Cancelled")
    try:
        await callback.message.edit_caption(
            caption="Claim cancelled.",
            reply_markup=nav_kb(),
        )
    except Exception:
        cfg = await load_btn_cfg()
        await callback.message.answer(
            "<b>Claim cancelled</b>\nYou can claim another QR when available.",
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_kb(cfg),
        )
        await callback.message.answer(
            "<b>Quick menu</b>:",
            reply_markup=nav_kb(cfg),
            parse_mode=ParseMode.HTML,
        )


@router.callback_query(F.data == "check_membership")
async def check_membership_cb(callback: CallbackQuery, bot: Bot):
    await callback.answer()
    async with get_db_context() as session:
        channels = await force_join_service.get_active_required_channels(session)
        all_ok, missing = await force_join_service.check_membership(
            bot, callback.from_user.id, channels
        )
        name = callback.from_user.first_name or "there"
        if all_ok:
            body = await msg_tpl.get_template(session, "msg_welcome_body")
            verified = await msg_tpl.get_rendered(
                session, "msg_force_join_ok", name=name, welcome_body=body
            )
        else:
            verified = None
    if all_ok:
        cfg = await load_btn_cfg()
        try:
            await callback.message.edit_text(verified, parse_mode=ParseMode.HTML)
        except Exception:
            try:
                await callback.message.answer(verified, parse_mode=ParseMode.HTML)
            except Exception:
                pass
        try:
            await callback.message.answer(
                f"{pe('spark')} <b>Menu is ready</b> — choose an option:",
                reply_markup=main_menu_kb(cfg),
                parse_mode=ParseMode.HTML,
            )
            await callback.message.answer(
                f"{pe('home')} <b>Quick actions</b>",
                reply_markup=nav_kb(cfg),
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            logger.exception("post-verify menu failed")
        return
    await callback.message.answer(
        "<b>Still missing channels</b>\n\n"
        "Join all required channels, then tap check again.",
        parse_mode=ParseMode.HTML,
        reply_markup=force_join_kb(missing, await load_btn_cfg()),
    )



def get_bot() -> Optional[Bot]:
    return _bot


@router.message(Command("web"))
async def cmd_web_admin(message: Message):
    """Open web admin panel (owner / linked admins)."""
    from app.tg_admin import is_tg_admin

    if not message.from_user:
        return
    if not await is_tg_admin(message.from_user.id):
        await message.answer(f"{pe('lock')} Admin only.")
        return
    base = (getattr(settings, "public_base_url", None) or "").rstrip("/")
    if not base:
        await message.answer(
            "<b>Admin panel URL not set</b>\n\n"
            "Railway Variables add:\n"
            "<code>PUBLIC_BASE_URL=https://your-app.up.railway.app</code>\n\n"
            "Redeploy, then /web again.",
            parse_mode=ParseMode.HTML,
        )
        return
    path = getattr(settings, "admin_panel_path", None) or "/admin"
    if not path.startswith("/"):
        path = "/" + path
    admin_url = base + path
    login_url = base + "/"
    mini = []
    try:
        from aiogram.types import WebAppInfo

        mini = [
            [
                _ik_btn(_cfg(None), "open_mini_app", web_app=WebAppInfo(url=login_url))
            ]
        ]
    except Exception:
        pass
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _ik_btn(_cfg(None), "open_admin_panel", url=admin_url)
            ],
            *mini,
            [
                _ik_btn(_cfg(None), "login_page", url=login_url)
            ],
        ]
    )
    await message.answer(
        "<b>Web Admin Panel</b>\n\n"
        "Tap a button to open the dashboard.\n"
        f"<code>{login_url}</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


@router.message(Command("mychannels"))
@router.message(Command("botchannels"))
async def cmd_bot_channels(message: Message):
    """List configured force-join channels and known groups."""
    from sqlalchemy import select

    from app.models import ForceJoinChannel, GroupChatSettings
    from app.tg_admin import is_tg_admin

    if not message.from_user or not await is_tg_admin(message.from_user.id):
        await message.answer(f"{pe('lock')} Admin only.")
        return
    async with get_db_context() as session:
        fj = (await session.execute(select(ForceJoinChannel))).scalars().all()
        groups = (
            await session.execute(select(GroupChatSettings).limit(50))
        ).scalars().all()
    lines = [
        "<b>Bot channels / groups</b>",
        "",
        "<b>Force-join channels</b>",
    ]
    if not fj:
        lines.append("• None (add in Web Admin → Channels)")
    else:
        for ch in fj:
            title = getattr(ch, "title", None) or getattr(ch, "username", None) or "?"
            cid = getattr(ch, "chat_id", "")
            active = "ON" if getattr(ch, "is_active", True) else "OFF"
            lines.append(f"• {title} (<code>{cid}</code>) · {active}")
    lines.append("")
    lines.append("<b>Groups (group tools used)</b>")
    if not groups:
        lines.append("• None yet")
    else:
        for gr in groups:
            lines.append(f"• <code>{gr.chat_id}</code>")
    lines.append("")
    lines.append(
        "<i>Telegram cannot list every chat the bot joined. "
        "Use Web Admin → Channels for force-join.</i>"
    )
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)




@router.message(Command("scanner"))
async def cmd_scanner(message: Message):
    """Issue Scanner ID + link to web scanner."""
    from app.services import scanner_service

    if not message.from_user:
        return
    async with get_db_context() as session:
        user = await user_service.get_or_create_user(
            session,
            telegram_id=message.from_user.id,
            username=message.from_user.username,
            first_name=message.from_user.first_name,
            last_name=message.from_user.last_name,
        )
        sid = await scanner_service.ensure_scanner_id(session, user)
        attempts = int(user.scan_attempts or 0)
        successes = int(user.scan_successes or 0)
        rate = scanner_service.success_rate(attempts, successes)
        await session.commit()
    base = (getattr(settings, "public_base_url", None) or "").rstrip("/")
    url = f"{base}/scanner?sid={sid}" if base else f"(set PUBLIC_BASE_URL)/scanner?sid={sid}"
    kb = None
    if base:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    _ik_btn(_cfg(None), "open_scanner", url=url)
                ]
            ]
        )
    await message.answer(
        f"<b>Web QR Scanner</b>\n\n"
        f"Scanner ID: <code>{sid}</code>\n"
        f"Attempts: <b>{attempts}</b>\n"
        f"Success: <b>{successes}</b>\n"
        f"Success rate: <b>{rate}%</b>\n\n"
        f"Open: {url}\n\n"
        f"Scan task QR codes on the website. Stats update live.",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


async def start_bot() -> None:
    """Start Telegram long-polling (single instance) with auto-restart on crash."""
    global _bot, _dp, _polling_task
    if _polling_task is not None and not _polling_task.done():
        logger.warning("Bot polling already running")
        return

    token = (settings.bot_token or "").strip()
    if not token or ":" not in token:
        logger.error("BOT_TOKEN missing or invalid — bot will not start")
        return

    _bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    _dp = Dispatcher(storage=MemoryStorage())

    try:
        from app.tg_admin import router as tg_admin_router
        _dp.include_router(tg_admin_router)
        logger.info("Telegram admin panel router loaded (%s msg handlers)", len(list(tg_admin_router.message.handlers)))
    except Exception:
        logger.exception("CRITICAL: Telegram admin panel router FAILED to load — /admin will not work")

    _dp.include_router(group_guard)
    try:
        from app.group_mod import router as group_router
        _dp.include_router(group_router)
        logger.info("Group moderation router loaded")
    except Exception:
        logger.exception("Failed to load group moderation router")

    _dp.include_router(router)
    set_bot(_bot)

    # Auth check with retries (Railway cold start / network blips)
    me = None
    last_err = None
    for attempt in range(1, 4):
        try:
            me = await _bot.get_me()
            break
        except Exception as exc:
            last_err = exc
            logger.warning("get_me attempt %s failed: %s", attempt, exc)
            await asyncio.sleep(1.5 * attempt)
    if me is None:
        logger.error("BOT AUTH FAILED after retries: %s", last_err)
        try:
            await _bot.session.close()
        except Exception:
            pass
        _bot = None
        return

    logger.info("BOT AUTH OK: @%s (id=%s)", me.username, me.id)

    try:
        await _bot.delete_webhook(drop_pending_updates=True)
        logger.info("Webhook cleared — starting long polling")
    except Exception as exc:
        logger.warning("Webhook clear failed (continuing): %s", exc)

    async def _run():
        backoff = 2
        while True:
            try:
                logger.info("Polling loop start")
                await _dp.start_polling(
                    _bot,
                    handle_signals=False,
                    allowed_updates=[
                        "message",
                        "callback_query",
                        "chat_member",
                        "my_chat_member",
                    ],
                    close_bot_session=False,
                )
                logger.warning("start_polling returned — restarting in %ss", backoff)
            except asyncio.CancelledError:
                logger.info("Polling cancelled")
                raise
            except Exception:
                logger.exception("Polling crashed — restart in %ss", backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)

    _polling_task = asyncio.create_task(_run(), name="telegram-polling")


async def stop_bot() -> None:
    global _bot, _dp, _polling_task
    if _polling_task:
        _polling_task.cancel()
        try:
            await _polling_task
        except asyncio.CancelledError:
            pass
        _polling_task = None
    if _dp:
        await _dp.storage.close()
        _dp = None
    if _bot:
        await _bot.session.close()
        _bot = None
    logger.info("Bot stopped")