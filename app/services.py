"""Core business logic. Money is always integer cents.
Claim race safety: a single atomic UPDATE ... WHERE status='available'
decides the winner on PostgreSQL (and SQLite); a unique constraint on
claims.qr_id is the second line of defence. A rejected/held claim never
re-opens the QR — status stays 'claimed' forever.
"""
import re, secrets
from datetime import datetime, timedelta, timezone
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from .defaults import DEFAULT_BUTTONS, DEFAULT_SETTINGS, DEFAULT_TEMPLATES
from .models import (AdminUser, AuditLog, ButtonLabel, Claim, QRTask, Setting,
                     Template, Ticket, User, WalletTx, Withdrawal, now)
from .security import hash_password


def usd(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    c = abs(int(cents))
    return f"{sign}${c // 100}.{c % 100:02d}"


def parse_usd_to_cents(text: str) -> int:
    m = re.fullmatch(r"\s*\$?\s*(\d+)(?:\.(\d{1,2}))?\s*", str(text))
    if not m:
        raise ValueError("Enter an amount like 1.50")
    return int(m.group(1)) * 100 + int((m.group(2) or "0").ljust(2, "0"))


def render_template(text: str, **kw) -> str:
    # premium emoji markup: [[emoji:123456:🔥]] -> <tg-emoji emoji-id="123456">🔥</tg-emoji>
    text = re.sub(r"\[\[emoji:(\d+):([^\]]+)\]\]",
                  r'<tg-emoji emoji-id="\1">\2</tg-emoji>', text or "")
    for k, v in kw.items():
        text = text.replace("{" + k + "}", str(v))
    return text


async def seed_defaults(s: AsyncSession, admin_username="", admin_password=""):
    for k, v in DEFAULT_SETTINGS.items():
        if not await s.get(Setting, k):
            s.add(Setting(key=k, value=v))
    for k, (label, style) in DEFAULT_BUTTONS.items():
        if not await s.get(ButtonLabel, k):
            s.add(ButtonLabel(key=k, label=label, style=style))
    for k, v in DEFAULT_TEMPLATES.items():
        if not await s.get(Template, k):
            s.add(Template(key=k, text=v))
    if admin_username and admin_password:
        exists = await s.scalar(select(AdminUser).where(AdminUser.username == admin_username))
        if not exists:
            s.add(AdminUser(username=admin_username, password_hash=hash_password(admin_password),
                            role="owner"))
    await s.commit()


async def get_setting(s: AsyncSession, key: str, default="") -> str:
    row = await s.get(Setting, key)
    return row.value if row else DEFAULT_SETTINGS.get(key, default)


async def get_settings_map(s: AsyncSession) -> dict:
    rows = (await s.scalars(select(Setting))).all()
    out = dict(DEFAULT_SETTINGS)
    out.update({r.key: r.value for r in rows})
    return out


async def set_setting(s: AsyncSession, key: str, value: str):
    row = await s.get(Setting, key)
    if row:
        row.value = str(value)
    else:
        s.add(Setting(key=key, value=str(value)))
    await s.commit()


async def get_template(s: AsyncSession, key: str, **kw) -> str:
    row = await s.get(Template, key)
    return render_template(row.text if row else DEFAULT_TEMPLATES.get(key, key), **kw)


async def get_buttons(s: AsyncSession) -> dict:
    rows = (await s.scalars(select(ButtonLabel))).all()
    out = {k: {"label": v[0], "style": v[1], "premium_emoji_id": ""} for k, v in DEFAULT_BUTTONS.items()}
    for r in rows:
        out[r.key] = {"label": r.label, "style": r.style, "premium_emoji_id": r.premium_emoji_id}
    return out


async def audit(s: AsyncSession, actor: str, action: str, detail=""):
    s.add(AuditLog(actor=actor, action=action, detail=str(detail)[:2000]))
    await s.commit()


async def register_user(s: AsyncSession, telegram_id: int, username=None, first_name="") -> User:
    user = await s.scalar(select(User).where(User.telegram_id == telegram_id))
    if user:
        user.username = username or user.username
        user.first_name = first_name or user.first_name
        user.last_seen_at = now()
    else:
        user = User(telegram_id=telegram_id, username=username, first_name=first_name or "")
        s.add(user)
    await s.commit()
    await s.refresh(user)
    return user


async def create_qr(s: AsyncSession, *, app_name="", reward_cents, expiry_minutes=60,
                    payment_link="", campaign="", description="", image_file_id="",
                    image_path="", created_by="", scheduled_at=None, code=None) -> QRTask:
    if reward_cents <= 0:
        raise ValueError("Reward must be positive")
    expires = now() + timedelta(minutes=int(expiry_minutes)) if expiry_minutes else None
    if scheduled_at and expires:
        expires = scheduled_at + timedelta(minutes=int(expiry_minutes))
    qr = QRTask(code=code or ("QR" + secrets.token_hex(6).upper()), app_name=app_name,
                reward_cents=int(reward_cents), payment_link=payment_link, campaign=campaign,
                description=description, image_file_id=image_file_id, image_path=image_path,
                created_by=created_by, expires_at=expires, scheduled_at=scheduled_at,
                status="scheduled" if scheduled_at and scheduled_at > now() else "available")
    s.add(qr)
    await s.commit()
    await s.refresh(qr)
    return qr


class ClaimResult:
    def __init__(self, ok, reason="", claim=None, claimer=None, qr=None):
        self.ok, self.reason, self.claim, self.claimer, self.qr = ok, reason, claim, claimer, qr


async def claim_qr(s: AsyncSession, qr_id: int, user: User) -> ClaimResult:
    """Atomic one-winner claim. Safe under simultaneous taps."""
    user_id, user_status = user.id, user.status
    if user_status == "banned":
        return ClaimResult(False, "banned")
    ts = now()
    stmt = (update(QRTask).execution_options(synchronize_session=False)
            .where(QRTask.id == qr_id, QRTask.status == "available",
                   (QRTask.expires_at.is_(None)) | (QRTask.expires_at > ts))
            .values(status="claimed", claimed_by_id=user_id, claimed_at=ts)
            .returning(QRTask.id, QRTask.reward_cents))
    row = (await s.execute(stmt)).first()
    if row is None:
        qr = await s.get(QRTask, qr_id)
        if qr is None:
            return ClaimResult(False, "not_found")
        if qr.status == "available" and qr.expires_at and _aware(qr.expires_at) <= ts:
            qr.status = "expired"; await s.commit()
            return ClaimResult(False, "expired", qr=qr)
        claimer = await s.get(User, qr.claimed_by_id) if qr.claimed_by_id else None
        return ClaimResult(False, "already_claimed", claimer=claimer, qr=qr)
    claim = Claim(qr_id=qr_id, user_id=user_id, status="reserved", reward_cents=row[1])
    s.add(claim)
    await s.commit()
    await s.refresh(claim)
    qr = await s.get(QRTask, qr_id)
    return ClaimResult(True, "won", claim=claim, qr=qr)


def _aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def submit_proof(s: AsyncSession, claim_id: int, user_id: int, proof_text="", proof_file_id=""):
    claim = await s.get(Claim, claim_id)
    if not claim or claim.user_id != user_id:
        raise ValueError("Claim not found")
    if claim.status not in ("reserved", "hold", "rejected"):
        raise ValueError(f"Cannot submit proof while claim is {claim.status}")
    claim.status = "submitted"
    claim.proof_text, claim.proof_file_id = proof_text, proof_file_id
    claim.submitted_at = now()
    await s.commit()
    return claim


async def decide_claim(s: AsyncSession, claim_id: int, decision: str, note="") -> Claim:
    """approve credits wallet exactly once (status transition + unique wallet ref)."""
    if decision not in ("approved", "rejected", "hold"):
        raise ValueError("Bad decision")
    claim = await s.get(Claim, claim_id)
    if not claim:
        raise ValueError("Claim not found")
    if claim.status == "approved":
        return claim  # idempotent, never double-credit
    if decision == "approved":
        # atomic transition guards against two admins approving at once
        res = await s.execute(update(Claim).execution_options(synchronize_session=False).where(
            Claim.id == claim_id, Claim.status.in_(["submitted", "hold", "reserved"]))
            .values(status="approved", decided_at=now(), admin_note=note))
        if res.rowcount == 0:
            return await s.get(Claim, claim_id)
        await s.execute(update(User).execution_options(synchronize_session=False).where(User.id == claim.user_id)
                        .values(balance_cents=User.balance_cents + claim.reward_cents))
        s.add(WalletTx(user_id=claim.user_id, amount_cents=claim.reward_cents,
                       kind="claim_credit", ref_type="claim", ref_id=claim.id))
    else:
        claim.status = decision
        claim.admin_note = note
        claim.decided_at = now()
        # QR stays 'claimed' — rejected/hold never re-opens it to everyone.
    await s.commit()
    await s.refresh(claim)
    return claim


async def create_withdrawal(s: AsyncSession, user: User, amount_cents: int,
                            method: str, destination: str) -> Withdrawal:
    user_id = user.id
    settings = await get_settings_map(s)
    lo, hi = int(settings["min_withdraw_cents"]), int(settings["max_withdraw_cents"])
    if method not in ("upi", "binance"):
        raise ValueError("Choose UPI or Binance ID")
    if not destination.strip():
        raise ValueError("Destination is required")
    if amount_cents < lo:
        raise ValueError(f"Minimum withdrawal is {usd(lo)}")
    if amount_cents > hi:
        raise ValueError(f"Maximum withdrawal is {usd(hi)}")
    # atomic debit: only succeeds if balance is sufficient
    res = await s.execute(update(User).execution_options(synchronize_session=False).execution_options(synchronize_session=False).where(
        User.id == user_id, User.balance_cents >= amount_cents, User.status == "active")
        .values(balance_cents=User.balance_cents - amount_cents))
    if res.rowcount == 0:
        raise ValueError("Insufficient balance")
    w = Withdrawal(user_id=user_id, amount_cents=amount_cents, method=method,
                   destination=destination.strip())
    s.add(w)
    await s.flush()
    s.add(WalletTx(user_id=user_id, amount_cents=-amount_cents, kind="withdraw_hold",
                   ref_type="withdrawal", ref_id=w.id))
    await s.commit()
    await s.refresh(w)
    return w


async def decide_withdrawal(s: AsyncSession, wid: int, decision: str, note="") -> Withdrawal:
    if decision not in ("paid", "rejected"):
        raise ValueError("Bad decision")
    w = await s.get(Withdrawal, wid)
    if not w:
        raise ValueError("Withdrawal not found")
    if w.status != "pending":
        return w  # idempotent
    res = await s.execute(update(Withdrawal).execution_options(synchronize_session=False).where(
        Withdrawal.id == wid, Withdrawal.status == "pending")
        .values(status=decision, decided_at=now(), admin_note=note))
    if res.rowcount == 0:
        return await s.get(Withdrawal, wid)
    if decision == "rejected":
        await s.execute(update(User).execution_options(synchronize_session=False).where(User.id == w.user_id)
                        .values(balance_cents=User.balance_cents + w.amount_cents))
        s.add(WalletTx(user_id=w.user_id, amount_cents=w.amount_cents,
                       kind="withdraw_refund", ref_type="withdrawal", ref_id=w.id))
    await s.commit()
    await s.refresh(w)
    return w


async def expire_qrs(s: AsyncSession) -> int:
    res = await s.execute(update(QRTask).execution_options(synchronize_session=False).where(
        QRTask.status == "available", QRTask.expires_at.is_not(None),
        QRTask.expires_at <= now()).values(status="expired"))
    await s.commit()
    return res.rowcount or 0


async def due_scheduled(s: AsyncSession):
    rows = (await s.scalars(select(QRTask).where(
        QRTask.status == "scheduled", QRTask.scheduled_at <= now()))).all()
    for qr in rows:
        qr.status = "available"
    await s.commit()
    return rows


async def dashboard_stats(s: AsyncSession) -> dict:
    async def count(model, *where):
        return await s.scalar(select(func.count()).select_from(model).where(*where)) or 0
    today = now().replace(hour=0, minute=0, second=0, microsecond=0)
    return {
        "users": await count(User), "users_today": await count(User, User.created_at >= today),
        "qr_available": await count(QRTask, QRTask.status == "available"),
        "qr_total": await count(QRTask),
        "claims_pending": await count(Claim, Claim.status == "submitted"),
        "claims_total": await count(Claim),
        "withdrawals_pending": await count(Withdrawal, Withdrawal.status == "pending"),
        "tickets_open": await count(Ticket, Ticket.status == "open"),
        "paid_cents": await s.scalar(select(func.coalesce(func.sum(Withdrawal.amount_cents), 0))
                                     .where(Withdrawal.status == "paid")) or 0,
        "credited_cents": await s.scalar(select(func.coalesce(func.sum(Claim.reward_cents), 0))
                                         .where(Claim.status == "approved")) or 0,
        "wallet_cents": await s.scalar(select(func.coalesce(func.sum(User.balance_cents), 0))) or 0,
    }
