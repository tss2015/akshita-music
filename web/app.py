from __future__ import annotations

from pathlib import Path

from aiohttp import web

from .auth import verify_telegram_login

_INDEX_HTML = Path(__file__).resolve().parent / "templates" / "index.html"


def create_web_app(config, supervisor, assistant_manager, monitor, stats):
    app = web.Application()
    routes = web.RouteTableDef()

    @routes.get("/health")
    async def health(request):
        active_players = sum(
            1 for p in supervisor.registry.all() if getattr(p, "current", None) is not None
        )
        return web.json_response(
            {
                "status": "ok",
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

    @routes.post("/auth/telegram")
    async def telegram_auth(request):
        data = await request.post()
        payload: dict[str, str] = {}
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
        if user_id != config.owner_id:
            return web.json_response({"ok": False}, status=403)
        return web.json_response({"ok": True, "user_id": user_id})

    app.add_routes(routes)
    return app
