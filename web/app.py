from __future__ import annotations

import json
import logging
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from services.admin import AdminService
from services.broadcast import BroadcastService

from .auth import (
    create_session_token,
    derive_session_secret,
    verify_session_token,
    verify_telegram_login,
)

log = logging.getLogger(__name__)

_INDEX_HTML = Path(__file__).resolve().parent / "templates" / "index.html"
_SESSION_COOKIE = "akshita_session"
_SESSION_TTL = 86400 * 7
_PLAYER_ACTIONS = {"pause", "resume", "skip", "stop", "clear", "shuffle"}


def _json_error(status: int, message: str) -> web.Response:
    return web.json_response({"ok": False, "error": message}, status=status)


def _is_secure_request(request: web.Request, config) -> bool:
    if request.secure:
        return True
    proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    if proto == "https":
        return True
    base = (getattr(config, "web_base_url", "") or "").strip().lower()
    return base.startswith("https://")


def _check_same_origin(request: web.Request, config) -> bool:
    origin = request.headers.get("Origin", "").strip()
    if not origin:
        return True
    origin_host = urlsplit(origin).netloc.lower()
    if not origin_host:
        return False
    allowed = {request.host.lower()}
    base_host = urlsplit(getattr(config, "web_base_url", "") or "").netloc.lower()
    if base_host:
        allowed.add(base_host)
    return origin_host in allowed


async def _read_json_body(request: web.Request) -> dict:
    try:
        data = await request.json()
    except (json.JSONDecodeError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _parse_int(raw) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return int(raw.strip())
        except ValueError:
            return None
    return None


def create_web_app(
    config, supervisor, assistant_manager, monitor, stats, admin: AdminService | None = None
):
    repo = getattr(supervisor, "repo", None)
    admin_service = admin if admin is not None else AdminService(config, repo)
    session_secret = derive_session_secret(config)

    app = web.Application()
    routes = web.RouteTableDef()

    def _set_session_cookie(response: web.StreamResponse, request: web.Request, user_id: int) -> None:
        if not session_secret:
            return
        token = create_session_token(user_id, session_secret, ttl=_SESSION_TTL)
        response.set_cookie(
            _SESSION_COOKIE,
            token,
            max_age=_SESSION_TTL,
            httponly=True,
            samesite="Lax",
            secure=_is_secure_request(request, config),
            path="/",
        )

    async def _require_admin(request: web.Request) -> tuple[int, str] | web.Response:
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and not _check_same_origin(
            request, config
        ):
            return _json_error(403, "Cross-origin request rejected")
        cookie = request.cookies.get(_SESSION_COOKIE)
        user_id = verify_session_token(cookie, session_secret)
        if user_id is None:
            return _json_error(401, "Authentication required")
        role = await admin_service.role_of(user_id)
        if role is None:
            return _json_error(403, "Owner or sudo access required")
        return user_id, role

    # ── Public endpoints ──────────────────────────────────────────────

    @routes.get("/health")
    async def health(request):
        active_players = sum(
            1 for p in supervisor.registry.all() if getattr(p, "current", None) is not None
        )
        return web.json_response(
            {
                "status": "ok",
                "name": "Akshita Music Bot",
                "bot": "online",
                "assistants": len(assistant_manager.workers),
                "active_players": active_players,
            }
        )

    @routes.get("/")
    async def index(request):
        return web.FileResponse(_INDEX_HTML)

    @routes.get("/api/status")
    async def status(request):
        return web.json_response(
            {
                "system": monitor.snapshot(),
                "assistants": assistant_manager.snapshot(),
                "players": supervisor.snapshot(),
                "statistics": await stats.snapshot(),
            }
        )

    # ── Authentication ────────────────────────────────────────────────

    @routes.get("/auth/me")
    async def auth_me(request):
        cookie = request.cookies.get(_SESSION_COOKIE)
        user_id = verify_session_token(cookie, session_secret)
        role = await admin_service.role_of(user_id) if user_id is not None else None
        return web.json_response(
            {
                "authenticated": role is not None,
                "user_id": user_id if role is not None else None,
                "role": role,
                "bot_username": admin_service.bot_username(),
            }
        )

    @routes.post("/auth/telegram")
    async def telegram_auth(request):
        if request.content_type == "application/json":
            raw = await _read_json_body(request)
            payload: dict = {}
            for k, v in raw.items():
                if not isinstance(k, str) or not isinstance(v, (str, int, float)):
                    return web.json_response({"ok": False}, status=400)
                payload[k] = str(v) if not isinstance(v, str) else v
        else:
            data = await request.post()
            payload = {}
            for k, v in data.items():
                if not isinstance(v, str):
                    return web.json_response({"ok": False}, status=400)
                payload[k] = v
        if not verify_telegram_login(payload, config.bot_token):
            return web.json_response({"ok": False}, status=401)
        try:
            user_id = int(payload.get("id", ""))
        except (ValueError, TypeError):
            return web.json_response({"ok": False}, status=400)
        role = await admin_service.role_of(user_id)
        if role is None:
            return web.json_response({"ok": False}, status=403)
        resp = web.json_response({"ok": True, "user_id": user_id, "role": role})
        _set_session_cookie(resp, request, user_id)
        return resp

    @routes.get("/auth/token")
    async def token_auth_get(request):
        token = request.query.get("token", "")
        headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        user_id = admin_service.consume_login_token(token)
        if user_id is None:
            return web.Response(
                text=(
                    "Login link is invalid or expired. "
                    "Run /panel in Telegram to generate a new one."
                ),
                status=401,
                headers=headers,
            )
        role = await admin_service.role_of(user_id)
        if role is None:
            return web.Response(
                text="Owner or sudo access required.",
                status=403,
                headers=headers,
            )
        resp = web.HTTPFound("/", headers=headers)
        _set_session_cookie(resp, request, user_id)
        raise resp

    @routes.post("/auth/token")
    async def token_auth_post(request):
        body = await _read_json_body(request)
        token = body.get("token", "")
        if not isinstance(token, str) or not token.strip():
            return _json_error(400, "Token is required")
        user_id = admin_service.consume_login_token(token)
        if user_id is None:
            return _json_error(401, "Invalid or expired login token")
        role = await admin_service.role_of(user_id)
        if role is None:
            return _json_error(403, "Owner or sudo access required")
        resp = web.json_response({"ok": True, "user_id": user_id, "role": role})
        _set_session_cookie(resp, request, user_id)
        return resp

    @routes.post("/auth/logout")
    async def logout(request):
        resp = web.json_response({"ok": True})
        resp.del_cookie(_SESSION_COOKIE, path="/")
        return resp

    # ── Owner & Sudo Admin API ────────────────────────────────────────

    @routes.get("/api/admin/overview")
    async def admin_overview(request):
        auth = await _require_admin(request)
        if isinstance(auth, web.Response):
            return auth
        user_id, role = auth
        groups = await admin_service.list_groups()
        group_titles = {g["chat_id"]: g["title"] for g in groups}
        players = []
        for p in supervisor.snapshot():
            if p.get("current") is None and p.get("queue", 0) == 0:
                continue
            item = dict(p)
            item["title"] = group_titles.get(p["target_id"], f"Chat {p['target_id']}")
            players.append(item)
        admins = await admin_service.list_admins()
        log_group = await admin_service.get_log_group_info()
        return web.json_response(
            {
                "ok": True,
                "user_id": user_id,
                "role": role,
                "system": monitor.snapshot(),
                "assistants": assistant_manager.snapshot(),
                "players": players,
                "statistics": await stats.snapshot(),
                "counts": {
                    "connected_groups": sum(1 for g in groups if g["connected"]),
                    "total_groups": len(groups),
                    "active_players": sum(
                        1 for p in players if p.get("current") is not None
                    ),
                    "sudo_users": sum(1 for a in admins if a["role"] == "sudo"),
                },
                "log_group": log_group,
                "ytdlp_method": getattr(config, "ytdlp_method", "auto"),
            }
        )

    @routes.get("/api/admin/groups")
    async def admin_groups(request):
        auth = await _require_admin(request)
        if isinstance(auth, web.Response):
            return auth
        connected_only = request.query.get("connected", "").lower() in {"1", "true", "yes"}
        groups = await admin_service.list_groups(connected_only=connected_only)
        players_by_id = {p["target_id"]: p for p in supervisor.snapshot()}
        enriched = []
        for g in groups:
            item = dict(g)
            p = players_by_id.get(g["chat_id"])
            item["active_track"] = p["current"] if p else None
            item["queue_len"] = p["queue"] if p else 0
            item["paused"] = bool(p["paused"]) if p else False
            item["assistant"] = p["assistant"] if p else None
            enriched.append(item)
        return web.json_response({"ok": True, "groups": enriched})

    @routes.post("/api/admin/groups/{chat_id}/refresh")
    async def admin_group_refresh(request):
        auth = await _require_admin(request)
        if isinstance(auth, web.Response):
            return auth
        chat_id = _parse_int(request.match_info.get("chat_id"))
        if chat_id is None:
            return _json_error(400, "Invalid chat_id")
        try:
            group = await admin_service.refresh_group(chat_id, create_invite=True)
        except Exception as exc:
            log.warning("Failed to refresh group %s: %s", chat_id, exc)
            return _json_error(502, f"Telegram API error: {type(exc).__name__}")
        if group is None:
            return _json_error(404, "Group not found")
        return web.json_response({"ok": True, "group": group})

    @routes.post("/api/admin/groups/{chat_id}/leave")
    async def admin_group_leave(request):
        auth = await _require_admin(request)
        if isinstance(auth, web.Response):
            return auth
        user_id, _ = auth
        chat_id = _parse_int(request.match_info.get("chat_id"))
        if chat_id is None:
            return _json_error(400, "Invalid chat_id")
        try:
            result = await admin_service.leave_group(
                chat_id, actor_id=user_id, supervisor=supervisor
            )
        except Exception as exc:
            log.warning("Failed to leave group %s: %s", chat_id, exc)
            return _json_error(502, f"Unable to leave group: {type(exc).__name__}")
        return web.json_response({"ok": True, **result})

    @routes.post("/api/admin/groups/{chat_id}/player/{action}")
    async def admin_player_action(request):
        auth = await _require_admin(request)
        if isinstance(auth, web.Response):
            return auth
        chat_id = _parse_int(request.match_info.get("chat_id"))
        action = (request.match_info.get("action") or "").strip().lower()
        if chat_id is None:
            return _json_error(400, "Invalid chat_id")
        if action not in _PLAYER_ACTIONS:
            return _json_error(400, f"Unsupported action: {action}")
        try:
            if action == "pause":
                changed = await supervisor.pause(chat_id)
                return web.json_response({"ok": True, "changed": bool(changed)})
            if action == "resume":
                changed = await supervisor.resume(chat_id)
                return web.json_response({"ok": True, "changed": bool(changed)})
            if action == "skip":
                track = await supervisor.skip(chat_id)
                return web.json_response(
                    {"ok": True, "next": getattr(track, "title", None)}
                )
            if action == "shuffle":
                await supervisor.shuffle(chat_id)
            elif action == "clear":
                await supervisor.clear(chat_id)
            elif action == "stop":
                await supervisor.stop(chat_id)
        except Exception as exc:
            log.exception("Admin player action %s failed for %s", action, chat_id)
            return _json_error(500, f"Action failed: {type(exc).__name__}")
        return web.json_response({"ok": True})

    @routes.get("/api/admin/log-group")
    async def admin_log_group_get(request):
        auth = await _require_admin(request)
        if isinstance(auth, web.Response):
            return auth
        refresh = request.query.get("refresh", "").lower() in {"1", "true", "yes"}
        info = await admin_service.get_log_group_info(refresh=refresh)
        return web.json_response({"ok": True, **info})

    @routes.post("/api/admin/log-group")
    async def admin_log_group_set(request):
        auth = await _require_admin(request)
        if isinstance(auth, web.Response):
            return auth
        user_id, _ = auth
        body = await _read_json_body(request)
        chat_id = _parse_int(body.get("chat_id"))
        if chat_id is None:
            return _json_error(400, "Numeric chat_id is required (use 0 to disable)")
        info = await admin_service.set_log_group(chat_id, actor_id=user_id)
        return web.json_response({"ok": True, **info})

    @routes.post("/api/admin/log-group/test")
    async def admin_log_group_test(request):
        auth = await _require_admin(request)
        if isinstance(auth, web.Response):
            return auth
        user_id, _ = auth
        try:
            result = await admin_service.send_test_log(actor_id=user_id)
        except ValueError as exc:
            return _json_error(400, str(exc))
        except Exception as exc:
            return _json_error(502, f"Failed to send test log: {type(exc).__name__}")
        return web.json_response(result)

    @routes.get("/api/admin/logs")
    async def admin_logs_get(request):
        auth = await _require_admin(request)
        if isinstance(auth, web.Response):
            return auth
        limit = _parse_int(request.query.get("limit")) or 150
        source = (request.query.get("source") or "events").strip().lower()
        if source == "file":
            lines = admin_service.read_app_log_tail(lines=limit)
            return web.json_response({"ok": True, "source": "file", "lines": lines})
        raw_cid = request.query.get("chat_id", "").strip()
        chat_id = _parse_int(raw_cid) if raw_cid else None
        if raw_cid and chat_id is None:
            return _json_error(400, "Invalid chat_id filter")
        category = request.query.get("category", "").strip() or None
        logs = await admin_service.list_logs(
            limit=limit, chat_id=chat_id, category=category
        )
        return web.json_response({"ok": True, "source": "events", "logs": logs})

    @routes.post("/api/admin/logs/clear")
    async def admin_logs_clear(request):
        auth = await _require_admin(request)
        if isinstance(auth, web.Response):
            return auth
        await admin_service.clear_logs()
        return web.json_response({"ok": True})

    @routes.get("/api/admin/sudo")
    async def admin_sudo_list(request):
        auth = await _require_admin(request)
        if isinstance(auth, web.Response):
            return auth
        return web.json_response(
            {"ok": True, "admins": await admin_service.list_admins()}
        )

    @routes.post("/api/admin/sudo")
    async def admin_sudo_add(request):
        auth = await _require_admin(request)
        if isinstance(auth, web.Response):
            return auth
        user_id, _ = auth
        body = await _read_json_body(request)
        target_id = _parse_int(body.get("telegram_id"))
        if target_id is None or target_id <= 0:
            return _json_error(400, "Valid positive numeric telegram_id is required")
        name = body.get("name", "")
        if not isinstance(name, str):
            name = ""
        try:
            result = await admin_service.add_sudo(
                target_id, actor_id=user_id, name=name
            )
        except ValueError as exc:
            return _json_error(400, str(exc))
        return web.json_response({"ok": True, **result})

    @routes.delete("/api/admin/sudo/{telegram_id}")
    async def admin_sudo_remove(request):
        auth = await _require_admin(request)
        if isinstance(auth, web.Response):
            return auth
        user_id, _ = auth
        target_id = _parse_int(request.match_info.get("telegram_id"))
        if target_id is None or target_id <= 0:
            return _json_error(400, "Invalid telegram_id")
        try:
            removed, message = await admin_service.remove_sudo(
                target_id, actor_id=user_id
            )
        except ValueError as exc:
            return _json_error(400, str(exc))
        return web.json_response(
            {"ok": removed, "message": message}, status=200 if removed else 404
        )

    @routes.post("/api/admin/broadcast")
    async def admin_broadcast(request):
        auth = await _require_admin(request)
        if isinstance(auth, web.Response):
            return auth
        user_id, _ = auth
        body = await _read_json_body(request)
        text = body.get("text", "")
        if not isinstance(text, str) or not text.strip():
            return _json_error(400, "Broadcast text is required")
        if admin_service.bot is None:
            return _json_error(503, "Telegram bot client is not connected")
        groups = await admin_service.list_groups(connected_only=True)
        log_gid = await admin_service.get_log_group_id()
        chat_ids = [g["chat_id"] for g in groups if g["chat_id"] != log_gid]
        result = await BroadcastService(admin_service.bot).send(chat_ids, text.strip())
        await admin_service.emit_log(
            f"Broadcast sent to {result['successful']}/{len(chat_ids)} connected groups",
            category="broadcast",
            actor_id=user_id,
        )
        return web.json_response({"ok": True, "total": len(chat_ids), **result})

    app.add_routes(routes)
    return app
