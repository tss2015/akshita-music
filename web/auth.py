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
