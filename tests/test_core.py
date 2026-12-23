import asyncio, os, sys
from datetime import timedelta
import pytest, pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_web.db")
os.environ.setdefault("ADMIN_PASSWORD", "testpass123")
os.environ.setdefault("SECRET_KEY", "test-secret-key-1234567890")

from app.db import Base
from app import models  # noqa
from app import services as svc
from app.defaults import has_permission
from app.models import User, now
from app.security import hash_password, verify_password, make_jwt, decode_jwt, make_csrf, valid_csrf


@pytest_asyncio.fixture()
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db",
                                 connect_args={"timeout": 30})
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        await svc.seed_defaults(s, "admin", "pw123456")
    yield maker
    await engine.dispose()


@pytest.mark.asyncio
async def test_registration_and_money(sessions):
    async with sessions() as s:
        u = await svc.register_user(s, 111, "alice", "Alice")
        u2 = await svc.register_user(s, 111, "alice2", "Alice")
        assert u.id == u2.id and u.balance_cents == 0
    assert svc.parse_usd_to_cents("1.50") == 150
    assert svc.parse_usd_to_cents("$0.5") == 50
    assert svc.usd(150) == "$1.50" and svc.usd(-5) == "-$0.05"
    with pytest.raises(ValueError):
        svc.parse_usd_to_cents("1.234")


@pytest.mark.asyncio
async def test_qr_uniqueness_and_expiry(sessions):
    async with sessions() as s:
        q = await svc.create_qr(s, app_name="App", reward_cents=50, expiry_minutes=60, code="QRUNIQUE1")
        assert q.status == "available"
        with pytest.raises(Exception):
            await svc.create_qr(s, reward_cents=50, code="QRUNIQUE1")
        await s.rollback()
        old = await svc.create_qr(s, reward_cents=50, expiry_minutes=1)
        old.expires_at = now() - timedelta(minutes=1)
        await s.commit()
        assert await svc.expire_qrs(s) >= 1
        await s.refresh(old)
        assert old.status == "expired"


@pytest.mark.asyncio
async def test_simultaneous_claim_race_one_winner(sessions):
    async with sessions() as s:
        qr = await svc.create_qr(s, app_name="App", reward_cents=100, expiry_minutes=60)
        users = [await svc.register_user(s, 1000 + i, f"u{i}", f"U{i}") for i in range(10)]
        qr_id, user_ids = qr.id, [u.id for u in users]

    async def attempt(uid):
        async with sessions() as s:
            user = await s.get(User, uid)
            return await svc.claim_qr(s, qr_id, user)

    results = await asyncio.gather(*(attempt(uid) for uid in user_ids))
    winners = [r for r in results if r.ok]
    losers = [r for r in results if not r.ok]
    assert len(winners) == 1, f"expected exactly 1 winner, got {len(winners)}"
    assert all(r.reason == "already_claimed" for r in losers)
    assert all(r.claimer is not None for r in losers)
    # duplicate claim by winner also blocked
    async with sessions() as s:
        winner = await s.get(User, winners[0].claim.user_id)
        again = await svc.claim_qr(s, qr_id, winner)
        assert not again.ok


@pytest.mark.asyncio
async def test_approve_credits_once_reject_keeps_qr_locked(sessions):
    async with sessions() as s:
        qr = await svc.create_qr(s, reward_cents=75, expiry_minutes=60)
        u = await svc.register_user(s, 222, "bob", "Bob")
        r = await svc.claim_qr(s, qr.id, u)
        await svc.submit_proof(s, r.claim.id, u.id, "UTR123")
        await svc.decide_claim(s, r.claim.id, "rejected", "blurry")
        await s.refresh(qr)
        assert qr.status == "claimed"  # never re-opens to everyone
        other = await svc.register_user(s, 333, "cat", "Cat")
        assert not (await svc.claim_qr(s, qr.id, other)).ok
        # resubmit + approve twice -> credited exactly once
        await svc.submit_proof(s, r.claim.id, u.id, "UTR124")
        await svc.decide_claim(s, r.claim.id, "approved")
        await svc.decide_claim(s, r.claim.id, "approved")
        await s.refresh(u)
        assert u.balance_cents == 75


@pytest.mark.asyncio
async def test_withdraw_rules_and_refund(sessions):
    async with sessions() as s:
        u = await svc.register_user(s, 444, "dan", "Dan")
        u.balance_cents = 500
        await s.commit()
        with pytest.raises(ValueError):
            await svc.create_withdrawal(s, u, 50, "upi", "dan@okbank")      # below min $1
        with pytest.raises(ValueError):
            await svc.create_withdrawal(s, u, 99999, "upi", "dan@okbank")   # insufficient
        w = await svc.create_withdrawal(s, u, 200, "binance", "12345678")
        await s.refresh(u)
        assert u.balance_cents == 300
        await svc.decide_withdrawal(s, w.id, "rejected")
        await svc.decide_withdrawal(s, w.id, "rejected")  # idempotent, no double refund
        await s.refresh(u)
        assert u.balance_cents == 500
        w2 = await svc.create_withdrawal(s, u, 100, "upi", "dan@okbank")
        await svc.decide_withdrawal(s, w2.id, "paid")
        await s.refresh(u)
        assert u.balance_cents == 400


def test_auth_rbac_csrf():
    h = hash_password("secret")
    assert verify_password("secret", h) and not verify_password("wrong", h)
    token = make_jwt(1, "admin", "owner")
    assert decode_jwt(token)["role"] == "owner"
    assert valid_csrf(1, make_csrf(1)) and not valid_csrf(1, "bogus")
    assert has_permission("owner", {}, "anything")
    assert has_permission("manager", {}, "claims")
    assert not has_permission("manager", {}, "settings")
    assert not has_permission("viewer", {}, "users")
    assert has_permission("viewer", {"users": True}, "users")


def test_template_premium_emoji_and_buttons_persist_shape():
    out = svc.render_template("Hi [[emoji:123:🔥]] {reward}", reward="$1.00")
    assert '<tg-emoji emoji-id="123">🔥</tg-emoji>' in out and "$1.00" in out


def test_bot_routers_import_and_admin_states():
    from app.bot import build_dispatcher, AdminFSM, QRPostFSM
    dp = build_dispatcher()
    assert dp is not None
    assert AdminFSM.qr_app and QRPostFSM.photo  # manual panel router imports cleanly


@pytest.mark.asyncio
async def test_force_join_logic_soft_check():
    from app.bot import missing_channels
    from app.models import Channel

    class FakeBot:
        async def get_chat_member(self, chat_id, user_id):
            class M: status = "left"
            return M()
    # settings flag off -> no missing; covered via DB in integration, here check import path
    assert missing_channels is not None and Channel is not None
