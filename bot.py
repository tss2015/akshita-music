from __future__ import annotations

import asyncio
import logging
import signal

from aiohttp import web
from pyrogram import Client

from config import Config
from core.assistant_manager import AssistantManager
from core.player_supervisor import PlayerSupervisor
from database.database import Database
from database.repository import Repository
from logging_setup import setup_logging
from services.admin import AdminService
from services.monitoring import Monitor
from services.statistics import Statistics
from telegram.callbacks import register_callbacks
from telegram.commands import register_handlers
from web.app import create_web_app


async def main() -> None:
    config = Config.from_env()
    config.ensure_dirs()
    setup_logging(config.log_level)
    log = logging.getLogger("akshita_music")

    errors = config.validate()
    if errors:
        raise RuntimeError("Configuration errors: " + "; ".join(errors))

    db = Database(config.database_url)
    assistants: AssistantManager | None = None
    runner: web.AppRunner | None = None
    bot: Client | None = None
    bot_started = False

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass

    try:
        await db.connect()
        repo = Repository(db)
        assistants = AssistantManager(config)
        await assistants.start()
        if not assistants.choose():
            raise RuntimeError("At least one assistant must be online for startup")

        supervisor = PlayerSupervisor(config, assistants, repo)
        stats = Statistics(db)
        monitor = Monitor()
        admin = AdminService(config, repo)

        bot = Client(
            "akshita_music_bot",
            api_id=config.api_id,
            api_hash=config.api_hash,
            bot_token=config.bot_token,
            in_memory=True,
        )
        admin.set_bot(bot)
        register_handlers(bot, supervisor, stats, config.owner_id, admin=admin, config=config)
        await register_callbacks(bot, supervisor)

        app = create_web_app(config, supervisor, assistants, monitor, stats, admin=admin)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, config.web_host, config.web_port)
        await site.start()

        await bot.start()
        bot_started = True
        c_status = supervisor.resolver.cookie_status()
        if not c_status["configured"]:
            cookie_note = "none"
        elif not c_status["exists"]:
            cookie_note = "missing"
        elif not c_status["valid"]:
            cookie_note = f"invalid ({c_status['error']})"
        else:
            cookie_note = (
                f"{c_status['youtube']} yt / auth={'yes' if c_status['has_auth'] else 'no'}"
            )
        js_note = ",".join(supervisor.resolver.active_js_runtimes()) or "none"
        log.info(
            "Akshita Music Bot started on %s:%s (yt-dlp method: %s, js_runtimes: %s, cookies: %s)",
            config.web_host,
            config.web_port,
            config.ytdlp_method,
            js_note,
            cookie_note,
        )
        await admin.emit_log(
            f"Akshita Music Bot started (yt-dlp: {config.ytdlp_method})",
            category="system",
        )
        await stop_event.wait()
    finally:
        if bot is not None and bot_started:
            try:
                await bot.stop()
            except Exception:
                log.exception("Bot stop failed")
        if runner is not None:
            try:
                await runner.cleanup()
            except Exception:
                log.exception("Web server cleanup failed")
        if assistants is not None:
            try:
                await assistants.stop()
            except Exception:
                log.exception("Assistant manager stop failed")
        try:
            await db.close()
        except Exception:
            log.exception("Database close failed")


if __name__ == "__main__":
    asyncio.run(main())
