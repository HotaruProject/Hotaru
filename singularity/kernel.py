from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from hotaru.config import load_dotenv
from relay.firewall import trusted_scope

from .observatory import ObservatoryTelemetry
from .relay import (
    HOTARU_WEBAPP_PHOTO_URLS,
    get_sanctuary_app_state,
    update_bot_menu_button,
)

log = logging.getLogger("hotaru.singularity")
PROJECT = Path(__file__).resolve().parent
TOKEN_PATTERN = re.compile(r"(app[0-9]+):[A-Za-z0-9_-]+")
PUBLISH_INTERVAL = 10
RETRY_INTERVAL = 30


class SingularityKernel:
    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.collector = ObservatoryTelemetry()
        self._task: asyncio.Task[None] | None = None
        self._initial_attempt = asyncio.Event()
        self._last_publish = 0.0
        self._verified_bot_id = 0
        self._menu_identity: tuple[int, int] | None = None
        self._next_menu_attempt = 0.0
        self.webapp_link = ""
        self.webapp_registered = False
        self._detail = "starting"

    @property
    def is_running(self) -> bool:
        return bool(self._last_publish and time.monotonic() - self._last_publish < 45)

    async def start(self) -> bool:
        if self._task and not self._task.done():
            return True
        variable = "HOTARU_DASHBOARD_TGCLOUD_TOKEN"
        token = (os.environ.get(variable) or load_dotenv().get(variable) or "").strip()
        match = TOKEN_PATTERN.fullmatch(token)
        if not match:
            self._detail = "configuration_required"
            return False
        local_cli = PROJECT / "node_modules" / ".bin" / "tgcloud"
        cli = str(local_cli) if local_cli.is_file() else shutil.which("tgcloud")
        if not cli:
            self._detail = "cli_missing"
            log.warning("Singularity requires @tgcloud/cli on PATH")
            return False
        self._initial_attempt.clear()
        self._task = asyncio.create_task(
            self._publish_loop(cli, token, match[1]), name="singularity:serverless"
        )
        return True

    async def _run_cloud(
        self, cli: str, token: str, workspace: Path, endpoint: str, *args: str
    ) -> None:
        env = os.environ.copy()
        env["TGCLOUD_TOKEN"] = token
        env["NO_COLOR"] = "1"
        for variable in ("TG_CLOUD_API_URL", "TGCLOUD_BETA", "TGCLOUD_DEBUG", "FORCE_COLOR"):
            env.pop(variable, None)
        proc = await asyncio.create_subprocess_exec(
            cli, "run", f"endpoints/{endpoint}", *args,
            cwd=workspace, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
            if proc.returncode or not re.search(rb"(?m)^< true(?: +[0-9]+ms)? *\r?$", output):
                raise RuntimeError(f"tgcloud {endpoint} failed")
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()

    async def _publish_loop(self, cli: str, token: str, app_id: str) -> None:
        with trusted_scope(), tempfile.TemporaryDirectory(prefix="hotaru-singularity-") as directory:
            workspace = Path(directory)
            (workspace / "tgcloud" / "lib").mkdir(parents=True)
            endpoints = workspace / "tgcloud" / "endpoints"
            endpoints.mkdir()
            shutil.copyfile(PROJECT / "tgcloud" / "schema.js", workspace / "tgcloud" / "schema.js")
            shutil.copyfile(PROJECT / "verifyBot.js", endpoints / "verifyBot.js")
            shutil.copyfile(PROJECT / "publishMetrics.js", endpoints / "publishMetrics.js")
            snapshot = workspace / "tgcloud" / "lib" / "snapshot.js"
            snapshot.write_text("export default null;\n", encoding="utf-8")
            registered_url = f"https://{app_id}.tgcloud.ai/"
            while True:
                interval = PUBLISH_INTERVAL
                try:
                    await self._publish_once(cli, token, workspace, snapshot, registered_url)
                except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
                    if self._detail != "publish_failed":
                        log.warning("Singularity Serverless: %s", exc)
                    self._detail = "publish_failed"
                    interval = RETRY_INTERVAL
                finally:
                    self._initial_attempt.set()
                await asyncio.sleep(interval)

    async def _publish_once(
        self, cli: str, token: str, workspace: Path, snapshot: Path, url: str
    ) -> None:
        runtime = self.runtime
        inline = getattr(getattr(runtime, "inline", None), "info", None)
        bot_id = getattr(inline, "bot_id", 0)
        username = getattr(inline, "username", "")
        owner_id = getattr(runtime, "owner_id", None) or getattr(
            getattr(runtime, "kernel", None), "owner_id", None
        )
        if not (isinstance(bot_id, int) and bot_id > 0 and username and isinstance(owner_id, int) and owner_id > 0):
            self._detail = "inline_bot_pending"
            return

        if bot_id != self._verified_bot_id:
            self.webapp_link = ""
            self.webapp_registered = False
            self._last_publish = 0.0
            self._menu_identity = None
            self._next_menu_attempt = 0.0
            await self._run_cloud(cli, token, workspace, "verifyBot", json.dumps({"botId": bot_id}))
            self._verified_bot_id = bot_id

        payload = {"ownerId": owner_id, "metrics": self.collector.collect(runtime)}
        snapshot.write_text(f"export default {json.dumps(payload, allow_nan=False)};\n", encoding="utf-8")
        try:
            await self._run_cloud(cli, token, workspace, "publishMetrics")
        finally:
            snapshot.write_text("export default null;\n", encoding="utf-8")
        self._last_publish = time.monotonic()
        self._detail = "ready"
        await self._sync_launch(runtime, bot_id, username, owner_id, url)

    async def _sync_launch(
        self, runtime: Any, bot_id: int, username: str, owner_id: int, url: str
    ) -> None:
        identity = (bot_id, owner_id)
        now = time.monotonic()
        if self._menu_identity != identity and now >= self._next_menu_attempt:
            self._next_menu_attempt = now + 60
            if await update_bot_menu_button(runtime, owner_id, url):
                self._menu_identity = identity
        self.webapp_registered = self._menu_identity == identity
        self.webapp_link = f"https://t.me/{username}" if self.webapp_registered else ""
        state = get_sanctuary_app_state(getattr(runtime, "state", None))
        if state.bot_id == bot_id and state.last_tunnel_url.rstrip("/") == url.rstrip("/") and state.app_link:
            self.webapp_link = state.app_link
            self.webapp_registered = True

    async def ensure_ready(self) -> dict[str, Any]:
        if await self.start():
            try:
                await asyncio.wait_for(self._initial_attempt.wait(), timeout=3)
            except TimeoutError:
                pass
        return {
            "running": self.is_running,
            "app_link": self.webapp_link,
            "registered": self.webapp_registered,
            "banner_url": HOTARU_WEBAPP_PHOTO_URLS[0],
            "detail": self._detail,
        }

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._last_publish = 0.0
        self.webapp_link = ""
        self.webapp_registered = False
        self._menu_identity = None
        self._next_menu_attempt = 0.0
        self._verified_bot_id = 0


SingularityService = SingularityKernel
