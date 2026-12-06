from __future__ import annotations

import hmac
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from aiohttp import web

from .horizon import HorizonTunnel
from .setup import SetupError, build_dashboard


def authorized_owner(raw: str, token: str, owner_id: int) -> bool:
    try:
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=32)
        fields = dict(pairs)
        if len(fields) != len(pairs):
            return False
        signature = fields.pop("hash")
        if len(signature) != 64 or not signature.isascii():
            return False
        check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
        secret = hmac.digest(b"WebAppData", token.encode(), "sha256")
        expected = hmac.digest(secret, check.encode(), "sha256").hex()
        if not hmac.compare_digest(signature, expected):
            return False
        age = time.time() - int(fields["auth_date"])
        user = json.loads(fields["user"])
        return isinstance(user, dict) and type(user.get("id")) is int and user["id"] == owner_id and -30 <= age <= 3600
    except (KeyError, ValueError, TypeError):
        return False


class TunnelDashboard:
    def __init__(self, token: str, owner_id: int) -> None:
        self.token = token
        self.owner_id = owner_id
        self.metrics: dict[str, Any] | None = None
        self._runner: web.AppRunner | None = None
        self._tunnel: HorizonTunnel | None = None

    @property
    def url(self) -> str:
        tunnel = self._tunnel
        return (tunnel.public_url or "") if tunnel and tunnel.is_alive else ""

    async def _metrics(self, request: web.Request) -> web.Response:
        header = request.headers.get("Authorization", "")
        raw = header.removeprefix("tma ") if header.startswith("tma ") else ""
        headers = {"Cache-Control": "no-store"}
        if not authorized_owner(raw, self.token, self.owner_id):
            return web.json_response({"error": "OWNER_ONLY"}, status=403, headers=headers)
        return web.json_response({"metrics": self.metrics}, headers=headers)

    def _app(self, dist: Path) -> web.Application:
        app = web.Application()

        async def index(_request: web.Request) -> web.FileResponse:
            return web.FileResponse(dist / "index.html")

        app.router.add_get("/", index)
        app.router.add_get("/api/metrics", self._metrics)
        app.router.add_static("/assets/", dist / "assets")
        return app

    async def start(self) -> str:
        if self.url:
            return self.url
        await self.stop()
        dist = await build_dashboard()
        self._runner = web.AppRunner(self._app(dist), access_log=None, shutdown_timeout=2)
        try:
            await self._runner.setup()
            site = web.TCPSite(self._runner, "127.0.0.1", 0)
            await site.start()
            port = self._runner.addresses[0][1]
            self._tunnel = HorizonTunnel(port)
            url = await self._tunnel.start()
            if not url:
                raise SetupError("cloudflare_tunnel_unavailable")
            return url
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        tunnel, self._tunnel = self._tunnel, None
        runner, self._runner = self._runner, None
        try:
            if tunnel is not None:
                await tunnel.stop()
        finally:
            if runner is not None:
                await runner.cleanup()
