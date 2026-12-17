"""Render entry point: HTTP health checks, Aiogram polling and Telethon lifecycle."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiohttp import web

from accounts import AccountService
from config import Settings, load_settings
from database import Database
from handlers import accounts as accounts_handlers
from handlers import admin, common, groups, lookup as lookup_handlers, settings as settings_handlers
from handlers import chat_analysis, text_input
from handlers.common import AccessMiddleware
from permissions import PermissionService
from services.group_service import GroupService
from services.chat_analyzer import ChatAnalyzer
from services.lookup_service import LookupService
from services.ui_state import UiStateService
from utils.crypto import SessionCipher
from utils.logger import get_logger, setup_logging
from utils.time_utils import to_iso, utcnow
from userbot import AccountManager

logger = get_logger("main")
DATABASE_KEY = web.AppKey("db", Database)


async def _health(request: web.Request) -> web.Response:
    db = request.app[DATABASE_KEY]
    try:
        healthy = await db.ping()
    except Exception as exc:
        logger.error("Health check database query failed: %s", type(exc).__name__)
        healthy = False
    return web.Response(
        text="ok" if healthy else "database unavailable",
        status=200 if healthy else 503,
        content_type="text/plain",
    )


async def _start_health_server(settings: Settings, db: Database) -> web.AppRunner:
    app = web.Application()
    app[DATABASE_KEY] = db
    app.router.add_get("/", _health)
    app.router.add_get("/health", _health)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host=settings.host, port=settings.port)
    await site.start()
    logger.info("Health server listening on %s:%s", settings.host, settings.port)
    return runner


async def _maintenance_loop(stop_event: asyncio.Event, db: Database, settings: Settings) -> None:
    next_backup = asyncio.get_running_loop().time()
    while not stop_event.is_set():
        try:
            await db.prune_logs(to_iso(utcnow() - timedelta(days=settings.log_retention_days)))
            await db.prune_operations(to_iso(utcnow() - timedelta(days=settings.operation_retention_days)))
            await db.checkpoint()
            now = asyncio.get_running_loop().time()
            if now >= next_backup:
                path = await db.backup(settings.backup_dir)
                if path:
                    logger.info("Database backup created: %s", path)
                next_backup = now + settings.backup_interval
        except Exception as exc:
            logger.exception("Periodic database maintenance failed: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=settings.maintenance_interval)
        except asyncio.TimeoutError:
            continue


async def run() -> None:
    settings = load_settings()
    setup_logging(settings.log_level)
    db = Database(settings.database_path)
    cipher = SessionCipher(settings.session_encryption_key)
    manager = AccountManager(db, cipher, settings)
    permissions = PermissionService(db, session_manager=manager)
    accounts_service = AccountService(db, manager, cipher, settings)
    groups_service = GroupService(db, manager)
    lookup_service = LookupService(
        db,
        manager,
        groups_service,
        max_items=settings.max_lookup_items,
        request_delay=settings.request_delay,
        duplicate_window=settings.duplicate_window,
    )
    chat_analyzer = ChatAnalyzer(
        db,
        manager,
        groups_service,
        settings.backup_dir,
    )
    ui_state = UiStateService(db)
    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher = Dispatcher()
    dispatcher["db"] = db
    dispatcher["permissions"] = permissions
    dispatcher["accounts"] = accounts_service
    dispatcher["groups"] = groups_service
    dispatcher["lookup"] = lookup_service
    dispatcher["chat_analyzer"] = chat_analyzer
    dispatcher["ui_state"] = ui_state

    access_middleware = AccessMiddleware(permissions, db)
    dispatcher.message.outer_middleware(access_middleware)
    dispatcher.callback_query.outer_middleware(access_middleware)
    dispatcher.include_routers(
        common.router,
        accounts_handlers.router,
        groups.router,
        lookup_handlers.router,
        chat_analysis.router,
        settings_handlers.router,
        admin.router,
        text_input.router,
    )

    stop_event = asyncio.Event()
    refresh_task: asyncio.Task[Any] | None = None
    maintenance_task: asyncio.Task[Any] | None = None
    health_runner: web.AppRunner | None = None
    database_ready = False
    try:
        await db.initialize()
        database_ready = True
        interrupted = await db.fail_running_operations("Operatsiya server qayta ishga tushgani uchun to‘xtatildi.")
        if interrupted:
            logger.warning("Marked %s interrupted operations as failed", interrupted)
        await manager.initialize()
        health_runner = await _start_health_server(settings, db)
        refresh_task = asyncio.create_task(manager.refresh_loop(stop_event), name="account-reconnect")
        maintenance_task = asyncio.create_task(
            _maintenance_loop(stop_event, db, settings),
            name="database-maintenance",
        )
        await dispatcher.start_polling(
            bot,
            allowed_updates=dispatcher.resolve_used_update_types(),
            close_bot_session=False,
        )
    finally:
        stop_event.set()
        background = [task for task in (refresh_task, maintenance_task) if task is not None]
        for task in background:
            task.cancel()
        if background:
            await asyncio.gather(*background, return_exceptions=True)
        if database_ready:
            try:
                await db.fail_running_operations("Operatsiya server to‘xtagani uchun yakunlandi.")
            except Exception:
                logger.exception("Could not finalize running operations during shutdown")
            try:
                await manager.shutdown()
            except Exception:
                logger.exception("Telethon clients did not shut down cleanly")
            try:
                await db.checkpoint()
                await db.backup(settings.backup_dir)
            except Exception:
                logger.exception("Final database checkpoint or backup failed")
        if health_runner is not None:
            try:
                await health_runner.cleanup()
            except Exception:
                logger.exception("Health server shutdown failed")
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(run())
