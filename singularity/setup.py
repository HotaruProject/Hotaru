from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from relay.inline import BOTFATHER_ID, _result_body

PROJECT = Path(__file__).resolve().parent
TOKEN_PATTERN = re.compile(r"(app[0-9]+):[A-Za-z0-9_-]+")
ENDPOINTS = ("tgcloud/schema.js", "tgcloud/endpoints/readMetrics.js")
SUBPROCESS_ENV = {
    "PATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SystemRoot",
    "TMP", "TEMP", "TMPDIR", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "LANG", "LC_ALL",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "PLAYWRIGHT_BROWSERS_PATH",
}


class SetupError(RuntimeError):
    pass


class CredentialRejected(SetupError):
    pass


async def run_process(
    command: list[str], cwd: Path, error: str, *, token: str = "", data: bytes | None = None,
    timeout: int = 30,
) -> bytes:
    env = {key: value for key, value in os.environ.items() if key in SUBPROCESS_ENV}
    env["NO_COLOR"] = "1"
    if token:
        env["TGCLOUD_TOKEN"] = token
    proc = await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE if token else asyncio.subprocess.DEVNULL,
    )
    try:
        try:
            output, stderr = await asyncio.wait_for(proc.communicate(data), timeout)
        except TimeoutError:
            raise SetupError(error) from None
        if proc.returncode:
            if token and re.search(rb"(?m)TGCLOUD_TOKEN \(app[0-9]+\):", stderr or b""):
                raise CredentialRejected("serverless_token_rejected")
            raise SetupError(error)
        return output
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()


async def _install_dependencies(project: Path, executable: str) -> None:
    if (project / "node_modules" / ".bin" / executable).is_file():
        return
    npm = shutil.which("npm")
    if not npm:
        raise SetupError("node_dependencies_missing")
    await run_process([npm, "ci", "--no-audit", "--no-fund"], project, "node_dependencies_failed", timeout=180)


async def serverless_cli() -> str:
    await _install_dependencies(PROJECT, "tgcloud")
    return str(PROJECT / "node_modules" / ".bin" / "tgcloud")


async def _botfather_url(app: Any) -> str:
    resolved = _result_body(await app.mt_contacts_resolve_username(username="BotFather"))
    users = resolved.get("users") or []
    user = next((entry for entry in users if isinstance(entry, dict)
                 and entry.get("id") == BOTFATHER_ID and entry.get("bot")
                 and str(entry.get("username", "")).casefold() == "botfather"), None)
    if user is None or not isinstance(user.get("access_hash"), int):
        raise SetupError("botfather_unverified")

    access_hash = user["access_hash"]
    result = _result_body(await app.mt_messages_request_main_web_view(
        peer={"_": "inputPeerUser", "user_id": BOTFATHER_ID, "access_hash": access_hash},
        bot={"_": "inputUser", "user_id": BOTFATHER_ID, "access_hash": access_hash},
        platform="tdesktop",
    ))
    url = result.get("url")
    parsed = urlsplit(url) if isinstance(url, str) else None
    if parsed is None or parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password \
            or not parse_qs(parsed.fragment).get("tgWebAppData"):
        raise SetupError("botfather_webview_missing")
    return url


async def run_botfather(app: Any, operation: str, **fields: Any) -> Any:
    await _install_dependencies(PROJECT, "playwright")
    node = shutil.which("node")
    if not node:
        raise SetupError("node_dependencies_missing")
    browser = next((path for name in ("chromium", "chromium-browser", "google-chrome")
                    if (path := shutil.which(name))), None)
    if not browser:
        await run_process(
            [str(PROJECT / "node_modules" / ".bin" / "playwright"), "install", "chromium", "--only-shell"],
            PROJECT, "botfather_browser_unavailable", timeout=180,
        )
    try:
        url = await asyncio.wait_for(_botfather_url(app), timeout=20)
    except SetupError:
        raise
    except Exception:
        raise SetupError("botfather_webview_missing") from None
    data = json.dumps({"url": url, "executablePath": browser, "operation": operation, **fields}).encode()
    output = await run_process(
        [node, str(PROJECT / "botfather.js")], PROJECT, f"botfather_{operation}_unavailable",
        data=data, timeout=70,
    )
    try:
        return json.loads(output)
    except ValueError:
        raise SetupError(f"botfather_{operation}_invalid_response") from None


async def acquire_token(app: Any, username: str) -> str:
    token = await run_botfather(app, "serverless", username=username)
    if not isinstance(token, str) or not TOKEN_PATTERN.fullmatch(token):
        raise SetupError("botfather_token_missing")
    return token


def _check_destination(workspace: Path) -> None:
    remote = workspace / ".tgcloud" / "remote"
    deployed_schema = remote / "schema.js"
    deployed_endpoint = remote / "endpoints" / "readMetrics.js"
    if deployed_schema.is_file() and deployed_schema.read_text() != (PROJECT / ENDPOINTS[0]).read_text():
        raise SetupError("serverless_schema_in_use")
    if deployed_endpoint.is_file() and deployed_endpoint.read_text() != (PROJECT / ENDPOINTS[1]).read_text():
        raise SetupError("serverless_endpoint_in_use")
    if (workspace / ".tgcloud" / "static.json").is_file() and not (deployed_schema.is_file() and deployed_endpoint.is_file()):
        raise SetupError("serverless_site_in_use")


async def deploy_dashboard(cli: str, token: str) -> None:
    frontend = PROJECT / "frontend"
    await _install_dependencies(frontend, "vite")
    npm = shutil.which("npm")
    if not npm:
        raise SetupError("node_dependencies_missing")
    await run_process([npm, "run", "build"], frontend, "dashboard_build_failed", timeout=120)
    with tempfile.TemporaryDirectory(prefix="hotaru-dashboard-deploy-") as directory:
        workspace = Path(directory)
        shutil.copyfile(PROJECT / "tgcloud.json", workspace / "tgcloud.json")
        for relative in ENDPOINTS:
            target = workspace / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(PROJECT / relative, target)
        shutil.copytree(frontend / "dist", workspace / "frontend" / "dist")
        await run_process([cli, "fetch"], workspace, "serverless_fetch_failed", token=token)
        _check_destination(workspace)
        await run_process(
            [cli, "push", *ENDPOINTS, "frontend/dist"], workspace, "serverless_deploy_failed",
            token=token, timeout=120,
        )
        await run_process([cli, "migrate", "--safe"], workspace, "serverless_migration_failed", token=token)
