"""Configurable user-bot button labels + optional custom emoji icons."""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.settings_service import get_setting, set_setting

SETTING_KEY = "bot_button_config"

_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F9FF"
    "\U00002600-\U000027BF"
    "\U0001FA00-\U0001FAFF"
    "\U0000200D"
    "\U0000FE0F"
    "]+",
    flags=re.UNICODE,
)


def strip_button_emoji(text: str) -> str:
    if not text:
        return text or ""
    cleaned = _EMOJI_RE.sub("", text)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ·-|")
    return cleaned.strip() or text.strip()


DEFAULT_BUTTONS: dict[str, dict[str, Any]] = {
    # Reply keyboard (main menu)
    "how_to_claim": {"text": "How to Claim", "style": "primary", "icon": None},
    "balance": {"text": "Balance", "style": "primary", "icon": None},
    "my_claims": {"text": "My Claims", "style": "primary", "icon": None},
    "withdraw": {"text": "Withdraw", "style": "success", "icon": None},
    "history": {"text": "History", "style": "primary", "icon": None},
    "support": {"text": "Support", "style": "danger", "icon": None},
    "help": {"text": "Help", "style": "primary", "icon": None},
    # Inline — claim flow
    "claim_qr": {"text": "CLAIM QR", "style": "success", "icon": None},
    "submit_claim": {"text": "Submit Claim", "style": "success", "icon": None},
    "cancel": {"text": "Cancel", "style": "danger", "icon": None},
    "open_link": {"text": "Open Link", "style": "primary", "icon": None},
    "check_join": {"text": "I Joined – Check Again", "style": "success", "icon": None},
    # Inline — payout
    "upi": {"text": "UPI ID", "style": "success", "icon": None},
    "binance": {"text": "Binance ID", "style": "success", "icon": None},
    "view_balance": {"text": "View Balance", "style": "primary", "icon": None},
    # Inline — navigation
    "home": {"text": "Home", "style": "primary", "icon": None},
    "open_claimer_profile": {"text": "Open claimer profile", "style": "primary", "icon": None},
    # Tools
    "open_mini_app": {"text": "Open Mini App", "style": "primary", "icon": None},
    "open_admin_panel": {"text": "Open Admin Panel", "style": "primary", "icon": None},
    "login_page": {"text": "Login page", "style": "primary", "icon": None},
    "open_scanner": {"text": "Open Scanner", "style": "primary", "icon": None},
    # Group help related (labels for consistency)
    "group_help": {"text": "Group Help", "style": "primary", "icon": None},
    "unmute": {"text": "Unmute", "style": "success", "icon": None},
    "unban": {"text": "Unban", "style": "success", "icon": None},
    "unlock": {"text": "Unlock", "style": "success", "icon": None},
    "unwarn": {"text": "Remove Warn", "style": "success", "icon": None},
    "rules": {"text": "Rules", "style": "primary", "icon": None},
    "admins_list": {"text": "Admins", "style": "primary", "icon": None},# Group help menu (inline)
    "ghelp_welcome": {"text": "Welcome", "style": "success", "icon": None},
    "ghelp_rules": {"text": "Rules", "style": "primary", "icon": None},
    "ghelp_warns": {"text": "Warns", "style": "danger", "icon": None},
    "ghelp_mod": {"text": "Moderation", "style": "danger", "icon": None},
    "ghelp_pins": {"text": "Pins", "style": "primary", "icon": None},
    "ghelp_admin": {"text": "Admin", "style": "primary", "icon": None},
    "ghelp_automod": {"text": "Auto-mod", "style": "success", "icon": None},
    "ghelp_forcejoin": {"text": "Force-join", "style": "success", "icon": None},
    "ghelp_notes": {"text": "Notes", "style": "success", "icon": None},
    "ghelp_connect": {"text": "DM connect", "style": "primary", "icon": None},
    "ghelp_info": {"text": "Info", "style": "primary", "icon": None},
    "ghelp_close": {"text": "Close", "style": "danger", "icon": None},
    "ghelp_home": {"text": "Menu", "style": "primary", "icon": None},
}


BUTTON_CATEGORIES: dict[str, str] = {
    "how_to_claim": "Reply menu",
    "balance": "Reply menu",
    "my_claims": "Reply menu",
    "withdraw": "Reply menu",
    "history": "Reply menu",
    "support": "Reply menu",
    "help": "Reply menu",
    "claim_qr": "Inline · Claim",
    "submit_claim": "Inline · Claim",
    "cancel": "Inline · Claim",
    "open_link": "Inline · Claim",
    "check_join": "Inline · Force join",
    "upi": "Inline · Withdraw",
    "binance": "Inline · Withdraw",
    "view_balance": "Inline · Withdraw",
    "home": "Inline · Nav",
    "open_claimer_profile": "Inline · Nav",
    "open_mini_app": "Inline · Tools",
    "open_admin_panel": "Inline · Tools",
    "login_page": "Inline · Tools",
    "open_scanner": "Inline · Tools",
    "group_help": "Group",
    "unmute": "Group",
    "unban": "Group",
    "unlock": "Group",
    "unwarn": "Group",
    "rules": "Group",
    "admins_list": "Group",
    "ghelp_welcome": "Group help buttons",
    "ghelp_rules": "Group help buttons",
    "ghelp_warns": "Group help buttons",
    "ghelp_mod": "Group help buttons",
    "ghelp_pins": "Group help buttons",
    "ghelp_admin": "Group help buttons",
    "ghelp_automod": "Group help buttons",
    "ghelp_forcejoin": "Group help buttons",
    "ghelp_notes": "Group help buttons",
    "ghelp_connect": "Group help buttons",
    "ghelp_info": "Group help buttons",
    "ghelp_close": "Group help buttons",
    "ghelp_home": "Group help buttons",
}


BUTTON_LABELS_HUMAN: dict[str, str] = {
    "how_to_claim": "How to Claim (reply menu)",
    "balance": "Balance (reply + inline)",
    "my_claims": "My Claims (reply + inline)",
    "withdraw": "Withdraw (reply + inline)",
    "history": "History (reply + inline)",
    "support": "Support (reply menu)",
    "help": "Help (reply + inline)",
    "claim_qr": "CLAIM QR (inline)",
    "submit_claim": "Submit Claim (inline)",
    "cancel": "Cancel (inline)",
    "open_link": "Open Link (inline after claim)",
    "check_join": "I Joined – Check Again (inline)",
    "upi": "UPI ID (inline)",
    "binance": "Binance ID (inline)",
    "view_balance": "View Balance (inline)",
    "home": "Home (inline nav)",
    "open_claimer_profile": "Open claimer profile (inline)",
    "open_mini_app": "Open Mini App",
    "open_admin_panel": "Open Admin Panel",
    "login_page": "Login page",
    "open_scanner": "Open Scanner",
    "group_help": "Group Help",
    "unmute": "Unmute",
    "unban": "Unban",
    "unlock": "Unlock",
    "unwarn": "Remove Warn",
    "rules": "Rules",
    "admins_list": "Admins",
    "ghelp_welcome": "GroupHelp · Welcome",
    "ghelp_rules": "GroupHelp · Rules",
    "ghelp_warns": "GroupHelp · Warns",
    "ghelp_mod": "GroupHelp · Moderation",
    "ghelp_pins": "GroupHelp · Pins",
    "ghelp_admin": "GroupHelp · Admin",
    "ghelp_automod": "GroupHelp · Auto-mod",
    "ghelp_forcejoin": "GroupHelp · Force-join",
    "ghelp_notes": "GroupHelp · Notes",
    "ghelp_connect": "GroupHelp · DM connect",
    "ghelp_info": "GroupHelp · Info",
    "ghelp_close": "GroupHelp · Close",
    "ghelp_home": "GroupHelp · Menu",
}



async def get_all_buttons(session: AsyncSession) -> dict[str, dict[str, Any]]:
    data = await _raw_store(session)
    out: dict[str, dict[str, Any]] = {}
    for key, default in DEFAULT_BUTTONS.items():
        cur = data.get(key) if isinstance(data.get(key), dict) else {}
        text = strip_button_emoji(str(cur.get("text") or default["text"])[:64])
        style = cur.get("style") or default["style"]
        # Respect explicit null icon in store; only fall back if key missing
        if "icon" in cur:
            icon = cur.get("icon") or None
        else:
            icon = default.get("icon")
        out[key] = {"text": text, "style": style, "icon": icon}
    return out


async def get_button(session: AsyncSession, key: str) -> dict[str, Any]:
    all_b = await get_all_buttons(session)
    return all_b.get(key, DEFAULT_BUTTONS.get(key, {"text": key, "style": "primary", "icon": None}))


async def save_button(
    session: AsyncSession,
    key: str,
    *,
    text: str,
    icon: Optional[str] = None,
    style: Optional[str] = None,
    admin_id: Optional[int] = None,
) -> dict[str, Any]:
    if key not in DEFAULT_BUTTONS:
        raise ValueError("UNKNOWN_BUTTON")
    data = await _raw_store(session)
    entry = dict(data.get(key) or {})
    entry["text"] = strip_button_emoji((text or DEFAULT_BUTTONS[key]["text"])[:64])
    if style:
        entry["style"] = style
    # Always set icon key when provided (including empty → clear to default on read)
    if icon is not None:
        icon_clean = str(icon).strip()
        entry["icon"] = icon_clean if icon_clean else None
    data[key] = entry
    await set_setting(
        session,
        SETTING_KEY,
        json.dumps(data, ensure_ascii=False),
        admin_id=admin_id,
        description="User bot button labels and custom emoji icons",
    )
    # Return merged view
    return (await get_all_buttons(session))[key]


async def save_all_buttons(
    session: AsyncSession,
    items: list[dict[str, Any]],
    admin_id: Optional[int] = None,
) -> dict[str, dict[str, Any]]:
    data = await _raw_store(session)
    for it in items:
        key = it.get("key")
        if key not in DEFAULT_BUTTONS:
            continue
        entry = dict(data.get(key) or {})
        if "text" in it and it["text"] is not None:
            entry["text"] = strip_button_emoji(str(it["text"])[:64])
        if it.get("style"):
            entry["style"] = it["style"]
        if "icon" in it:
            ic = it.get("icon")
            entry["icon"] = str(ic).strip() if ic else None
        data[key] = entry
    await set_setting(
        session,
        SETTING_KEY,
        json.dumps(data, ensure_ascii=False),
        admin_id=admin_id,
        description="User bot button labels and custom emoji icons",
    )
    return await get_all_buttons(session)


async def reset_buttons(session: AsyncSession, admin_id: Optional[int] = None) -> None:
    await set_setting(session, SETTING_KEY, "{}", admin_id=admin_id)


def extract_custom_emoji_id(message) -> Optional[str]:
    entities = list(getattr(message, "entities", None) or []) + list(
        getattr(message, "caption_entities", None) or []
    )
    for ent in entities:
        if getattr(ent, "type", None) == "custom_emoji" or str(getattr(ent, "type", "")) == "custom_emoji":
            cid = getattr(ent, "custom_emoji_id", None)
            if cid:
                return str(cid)
    return None
