import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_web.db"
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "testpass123"
os.environ["SECRET_KEY"] = "test-secret-key-1234567890"
os.environ["RUN_BOT"] = "false"

import asyncio
import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    if os.path.exists("test_web.db"):
        os.remove("test_web.db")
    from app.main import init_db
    asyncio.run(init_db())
    from app.web import app
    with TestClient(app) as c:
        yield c


def test_health_and_index(client):
    assert client.get("/health").json() == {"ok": True}
    assert client.get("/").status_code == 200


def test_auth_csrf_dashboard_qr_buttons(client):
    assert client.get("/api/dashboard").status_code == 401
    r = client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
    assert r.status_code == 401
    r = client.post("/api/auth/login", json={"username": "admin", "password": "testpass123"})
    assert r.status_code == 200 and r.json()["role"] == "owner"
    csrf = r.json()["csrf"]
    d = client.get("/api/dashboard")
    assert d.status_code == 200 and "users" in d.json()
    # mutation without CSRF blocked
    assert client.put("/api/buttons/balance", json={"label": "x"}).status_code == 403
    # create QR
    r = client.post("/api/qr", headers={"X-CSRF-Token": csrf},
                    json={"app_name": "Paytm", "reward_usd": "0.50", "expiry_minutes": 60,
                          "payment_link": "https://example.com/pay"})
    assert r.status_code == 200 and r.json()["reward"] == "$0.50"
    # button edit persists incl premium emoji id
    r = client.put("/api/buttons/balance", headers={"X-CSRF-Token": csrf},
                   json={"label": "💰 My Wallet", "style": "success", "premium_emoji_id": "123456"})
    assert r.status_code == 200
    b = client.get("/api/buttons").json()["balance"]
    assert b == {"label": "💰 My Wallet", "style": "success", "premium_emoji_id": "123456"}
    # settings + export
    r = client.put("/api/settings", headers={"X-CSRF-Token": csrf},
                   json={"min_withdraw_cents": "200"})
    assert r.json()["min_withdraw_cents"] == "200"
    assert client.get("/api/export/users.csv").status_code == 200
