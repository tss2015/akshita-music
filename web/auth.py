from __future__ import annotations

import hashlib
import hmac
import time


def verify_telegram_login(data: dict, bot_token: str, max_age: int = 86400) -> bool:
    if not isinstance(data, dict) or not isinstance(bot_token, str) or not bot_token:
        return False
    received = data.get("hash")
    if not isinstance(received, str) or not received:
        return False
    auth = {k: v for k, v in data.items() if k != "hash"}
    if not auth:
        return False
    if any(not isinstance(k, str) or not isinstance(v, (str, int, float)) for k, v in auth.items()):
        return False
    try:
        auth_date = int(auth.get("auth_date", 0))
    except (ValueError, TypeError):
        return False
    if auth_date <= 0 or time.time() - auth_date > max_age:
        return False
    check = "\n".join(f"{k}={auth[k]}" for k in sorted(auth))
    secret = hashlib.sha256(bot_token.encode()).digest()
    digest = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(digest, received)


def derive_session_secret(config) -> str:
    explicit = (getattr(config, "web_session_secret", "") or "").strip()
    if explicit:
        return explicit
    token = (getattr(config, "bot_token", "") or "").strip()
    if not token:
        return ""
    return hashlib.sha256(f"akshita-music-session:{token}".encode()).hexdigest()


def create_session_token(user_id: int, secret: str, ttl: int = 86400 * 7) -> str:
    uid = int(user_id)
    if uid <= 0 or not secret:
        raise ValueError("Valid user_id and secret are required")
    exp = int(time.time()) + max(60, int(ttl))
    payload = f"{uid}.{exp}"
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_session_token(token: str | None, secret: str) -> int | None:
    if not isinstance(token, str) or not token or not secret:
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    uid_str, exp_str, sig = parts
    try:
        uid = int(uid_str)
        exp = int(exp_str)
    except ValueError:
        return None
    if uid <= 0 or exp <= int(time.time()):
        return None
    expected = hmac.new(
        secret.encode(), f"{uid_str}.{exp_str}".encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    return uid
