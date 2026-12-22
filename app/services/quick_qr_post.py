"""Create QR from admin photo and DM CLAIM to all active users."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User, UserStatus

logger = logging.getLogger(__name__)


async def create_and_notify_from_photo(
    session: AsyncSession,
    *,
    image_bytes: bytes,
    admin_id: int,
    app_name: str,
    reward_usd: float,
    expiry_minutes: Optional[int] = None,
    payment_link: Optional[str] = None,
    caption: Optional[str] = None,
    campaign_name: Optional[str] = None,
) -> dict[str, Any]:
    """Create one QR (with image), mark posted, DM all active users with CLAIM."""
    from app.services import qr_service
    from app.services import message_templates as msg_tpl
    from app.bot import get_bot, notify_claim_kb

    if not image_bytes:
        raise ValueError("QR image is required")
    if not app_name or not str(app_name).strip():
        raise ValueError("App name is not set. Set defaults in Admin Panel first.")
    if reward_usd is None or float(reward_usd) <= 0:
        raise ValueError("Reward must be > 0. Set defaults in Admin Panel first.")

    reward_cents = int(round(float(reward_usd) * 100))
    expires_at = None
    if expiry_minutes and int(expiry_minutes) > 0:
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=int(expiry_minutes))

    codes = await qr_service.create_qr_codes(
        session,
        reward_cents=reward_cents,
        quantity=1,
        expires_at=expires_at,
        campaign_name=(campaign_name or "").strip() or None,
        description="quick_qr_post",
        admin_id=admin_id,
        app_name=str(app_name).strip(),
        payment_link=(payment_link or "").strip() or None,
    )
    qr = codes[0]
    qr.image_png = image_bytes
    await session.flush()

    try:
        qr = await qr_service.mark_qr_posted(session, qr, admin_id)
    except ValueError as e:
        raise ValueError(str(e)) from e

    await session.commit()
    await session.refresh(qr)

    bot = get_bot()
    sent = 0
    failed = 0
    if not bot:
        return {
            "ok": True,
            "qr_id": qr.id,
            "code": qr.code,
            "sent": 0,
            "failed": 0,
            "warning": "Bot not ready; QR created but users not notified",
        }

    users = (
        await session.execute(select(User).where(User.status == UserStatus.ACTIVE))
    ).scalars().all()

    app_label = (qr.app_name or "QR task").strip()
    exp_line = "No expiry"
    if qr.expires_at:
        exp_line = qr.expires_at.strftime("%H:%M:%S UTC")
    reward_str = f"${qr.reward_cents / 100:.2f}"
    pay = (getattr(qr, "payment_link", None) or "").strip()
    link_line = f"Link: {pay}\n" if pay else ""

    custom = (caption or "").strip()
    if custom:
        msg = custom
    else:
        msg = await msg_tpl.get_rendered(
            session,
            "msg_new_task_caption",
            id=qr.id,
            app=app_label,
            reward=reward_str,
            expires=exp_line,
            code=qr.code,
            link=pay,
            link_line=link_line,
        )

    claim_kb = notify_claim_kb(qr.code, pay or None)
    sem = asyncio.Semaphore(40)

    async def _dm(u: User) -> None:
        nonlocal sent, failed
        async with sem:
            try:
                await bot.send_message(
                    u.telegram_id,
                    msg,
                    parse_mode="HTML",
                    reply_markup=claim_kb,
                    disable_web_page_preview=True,
                )
                sent += 1
            except Exception:
                failed += 1

    await asyncio.gather(*[_dm(u) for u in users], return_exceptions=True)

    return {
        "ok": True,
        "qr_id": qr.id,
        "code": qr.code,
        "reward_cents": qr.reward_cents,
        "app_name": qr.app_name,
        "sent": sent,
        "failed": failed,
        "message": f"QR #{qr.id} posted. Sent to {sent} users ({failed} failed).",
    }


async def load_quick_defaults(session: AsyncSession) -> dict[str, Any]:
    from app.services import settings_service as ss

    async def g(key: str, default: str = "") -> str:
        v = await ss.get_setting(session, key)
        return (v if v is not None else default) or default

    reward_raw = await g("qr_quick_reward_usd", "0.50")
    try:
        reward = float(reward_raw)
    except ValueError:
        reward = 0.50
    exp_raw = await g("qr_quick_expiry_minutes", "60")
    try:
        exp = int(exp_raw) if str(exp_raw).strip() else None
    except ValueError:
        exp = 60

    return {
        "app_name": await g("qr_quick_app_name", ""),
        "reward_usd": reward,
        "expiry_minutes": exp,
        "payment_link": await g("qr_quick_payment_link", ""),
        "caption": await g("qr_quick_caption", ""),
        "campaign_name": await g("qr_quick_campaign", ""),
    }
