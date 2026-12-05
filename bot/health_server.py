import time
from typing import Any, Callable, Optional
from aiohttp import web


class HealthServer:
    """Lightweight aiohttp health-check server on PORT || 8080 for Render cron pings."""

    def __init__(
        self,
        port: int,
        db: Any,
        telemetry_cache: Any,
        session_service: Any,
        tracker: Any,
        is_discord_ready: Callable[[], bool],
    ):
        self.port = port
        self.db = db
        self.telemetry_cache = telemetry_cache
        self.session_service = session_service
        self.tracker = tracker
        self.is_discord_ready = is_discord_ready
        self.start_time = time.time()
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None

    def _build_payload(self) -> dict:
        return {
            "status": "ok",
            "uptimeSeconds": int(time.time() - self.start_time),
            "dbConnected": bool(self.db.connected) if self.db else False,
            "discordReady": bool(self.is_discord_ready()),
            "activeSessionId": (
                self.session_service.get_active_session_id() if self.session_service else None
            ),
            "kickChannelSlug": self.tracker.channel_slug if self.tracker else None,
            "kickTrackedViewers": len(self.tracker.viewers) if self.tracker else 0,
            "cachedDiscordUsers": len(self.telemetry_cache.cache) if self.telemetry_cache else 0,
            "dirtyDiscordUsers": (
                self.telemetry_cache.dirty_count() if self.telemetry_cache else 0
            ),
        }

    async def handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response(self._build_payload(), status=200)

    def create_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/health", self.handle_health)
        app.router.add_get("/", self.handle_health)
        return app

    async def start(self) -> int:
        app = self.create_app()
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host="0.0.0.0", port=self.port)
        await self._site.start()
        sockets = self._site._server.sockets if self._site._server else []
        bound_port = sockets[0].getsockname()[1] if sockets else self.port
        return bound_port

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
