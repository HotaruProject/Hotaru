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
from .setup import (
    PROJECT, TOKEN_PATTERN, CredentialRejected, SetupError,
    acquire_token, deploy_dashboard, run_process, serverless_cli,
)
from .relay import (
    HOTARU_WEBAPP_PHOTO_URLS,
    get_sanctuary_app_state,
    update_bot_menu_button,
)

log = logging.getLogger("hotaru.singularity")
PUBLISH_INTERVAL = 10
RETRY_INTERVAL = 30
BOTFATHER_RETRY_INTERVAL = 300


class SingularityKernel:
    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.collector = ObservatoryTelemetry()
        self._task: asyncio.Task[None] | None = None
        self._initial_attempt = asyncio.Event()
        self._last_publish = 0.0
        self._verified_bot_id = 0
        self._deployed_bot_id = 0
        self._token = ""
        self._cli = ""
        self._allow_override = True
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
        self._initial_attempt.clear()
        self._task = asyncio.create_task(self._publish_loop(), name="singularity:serverless")
        return True

    async def _run_cloud(
        self, cli: str, token: str, workspace: Path, endpoint: str, *args: str
    ) -> None:
        error = f"tgcloud {endpoint} failed"
        output = await run_process([cli, "run", f"endpoints/{endpoint}", *args], workspace, error, token=token)
        if not re.search(rb"(?m)^< true(?: +[0-9]+ms)? *\r?$", output):
            raise SetupError(error)

    async def _publish_loop(self) -> None:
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
            while True:
                interval = PUBLISH_INTERVAL
                try:
                    await self._publish_once(workspace, snapshot)
                except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
                    detail = str(exc) if isinstance(exc, SetupError) else "publish_failed"
                    if self._detail != detail:
                        log.warning("Singularity Serverless: %s", detail)
                    self._detail = detail
                    interval = BOTFATHER_RETRY_INTERVAL if detail.startswith("botfather_") else RETRY_INTERVAL
                finally:
                    self._initial_attempt.set()
                await asyncio.sleep(interval)

    async def _publish_once(self, workspace: Path, snapshot: Path) -> None:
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

        key = f"singularity-serverless-token:{bot_id}"
        try:
            await self._prepare_dashboard(workspace, bot_id, username, key)
            payload = {"ownerId": owner_id, "metrics": self.collector.collect(runtime)}
            snapshot.write_text(f"export default {json.dumps(payload, allow_nan=False)};\n", encoding="utf-8")
            try:
                await self._run_cloud(self._cli, self._token, workspace, "publishMetrics")
            finally:
                snapshot.write_text("export default null;\n", encoding="utf-8")
        except CredentialRejected:
            state = getattr(runtime, "state", None)
            if state is not None:
                state.set_setting(key, None)
            self._allow_override = False
            self._reset_publication()
            raise

        self._last_publish = time.monotonic()
        self._detail = "ready"
        app_id = self._token.partition(":")[0]
        await self._sync_launch(runtime, bot_id, username, owner_id, f"https://{app_id}.tgcloud.ai/")

    async def _prepare_dashboard(self, workspace: Path, bot_id: int, username: str, key: str) -> None:
        if bot_id != self._verified_bot_id:
            self._reset_publication()
            if not self._cli:
                self._cli = await serverless_cli()
            variable = "HOTARU_DASHBOARD_TGCLOUD_TOKEN"
            override = (os.environ.get(variable) or load_dotenv().get(variable) or "").strip() if self._allow_override else ""
            state = getattr(self.runtime, "state", None)
            cached = state.get_setting(key) if state is not None else None
            token = override or cached
            if not isinstance(token, str) or not TOKEN_PATTERN.fullmatch(token):
                token = await acquire_token(self.runtime.app, username)
            await self._run_cloud(self._cli, token, workspace, "verifyBot", json.dumps({"botId": bot_id}))
            if not override and token != cached and state is not None:
                state.set_setting(key, token)
            self._verified_bot_id = bot_id
            self._token = token

        if bot_id != self._deployed_bot_id:
            self._detail = "serverless_deploying"
            await deploy_dashboard(self._cli, self._token)
            self._deployed_bot_id = bot_id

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
        self._reset_publication()

    def _reset_publication(self) -> None:
        self._last_publish = 0.0
        self.webapp_link = ""
        self.webapp_registered = False
        self._menu_identity = None
        self._next_menu_attempt = 0.0
        self._verified_bot_id = 0
        self._deployed_bot_id = 0
        self._token = ""


SingularityService = SingularityKernel
