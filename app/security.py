import hashlib, hmac, secrets, time
import jwt
from .config import get_settings


def hash_password(pw: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 260_000)
    return f"pbkdf2${salt}${dk.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, salt, expected = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 260_000)
        return hmac.compare_digest(dk.hex(), expected)
    except Exception:
        return False


def make_jwt(admin_id: int, username: str, role: str) -> str:
    now = int(time.time())
    return jwt.encode({"sub": str(admin_id), "username": username, "role": role,
                       "iat": now, "exp": now + 12 * 3600},
                      get_settings().jwt_key, algorithm="HS256")


def decode_jwt(token: str) -> dict:
    return jwt.decode(token, get_settings().jwt_key, algorithms=["HS256"])


def make_csrf(admin_id: int) -> str:
    msg = f"{admin_id}:{int(time.time()) // 3600}"
    return hmac.new(get_settings().csrf_key.encode(), msg.encode(), hashlib.sha256).hexdigest()


def valid_csrf(admin_id: int, token: str) -> bool:
    if not token:
        return False
    # accept current and previous hour bucket
    for delta in (0, 1):
        msg = f"{admin_id}:{int(time.time()) // 3600 - delta}"
        expect = hmac.new(get_settings().csrf_key.encode(), msg.encode(), hashlib.sha256).hexdigest()
        if hmac.compare_digest(expect, token):
            return True
    return False
