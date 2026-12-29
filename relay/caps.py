from __future__ import annotations

from collections.abc import Iterable
import base64
import html
import json
import http.client
import ipaddress
import socket
import asyncio
import logging
import os
import secrets
import shutil
import stat
from pathlib import Path
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Awaitable, Callable, cast

from .denylist import kernel_private, kernel_target, is_blocked_host, is_blocked_peer, is_readonly_peer, payload_hits_blocked, payload_hits_readonly
from .firewall import trusted_scope
from .netproxy import NetPolicy, ProxySpec, parse_proxy
from .emoji import to_entities
from .rpc import rpcname
from .secret_policy import reject_secret_chat_rpc, remove_secret_chat_data
from .jobs import Job
from hotaru.observatory import scrub_text

if TYPE_CHECKING:
    from .jobs import Job


MT_READ_ONLY = frozenset({
    "get",
    "gethistory",
    "getentity",
    "getdialogs",
    "getpeerdialogs",
    "getmessages",
    "getdifference",
    "getstate",
    "search",
    "getforumtopics",
    "getuserphotos",
    "getfulluser",
    "getfullchannel",
    "getfullchat",
})

MT_BLOCKED = frozenset({
    "account.deleteaccount",
    "account.resetauthorization",
    "account.resetauthorizations",
    "account.resetpassword",
    "account.updatepasswordsettings",
    "account.setpasswordemail",
    "account.confirmpasswordemail",
    "account.resendpasswordemail",
    "account.changephone",
    "account.sendchangephonecode",
    "account.invalidatesignincodes",
    "account.registerdevice",
    "account.unregisterdevice",
    "account.updatedevicelocked",
    "account.setaccountttl",
    "account.getpassword",
    "account.getpasswordsettings",
    "account.gettmppassword",
    "account.getauthorizations",
    "account.getallsecurevalues",
    "account.updateusername",
    "account.setglobalprivacysettings",
    "account.setprivacypremiumrequired",
    "account.setprivacy",
    "account.reportpeer",
    "messages.searchglobal",
    "users.setsecurevalueerrors",
    "contacts.exportnopaidmessagestoken",
    "contacts.importnopaidmessagestoken",
})

MT_BLOCKED_PREFIXES = ("payments.", "wallet.")

FORBIDDEN_GROUP_METHODS = frozenset({
    "messages.editchatdefaultbannedrights",
    "messages.editchatadmin",
    "messages.editchatabout",
    "messages.editchatphoto",
    "messages.editchattitle",
    "messages.deletechatphoto",
    "messages.deletechatuser",
    "messages.deletechathistory",
    "messages.deletechat",
    "messages.setchattheme",
    "messages.setchatwallpaper",
    "messages.setchatavailablereactions",
    "messages.migratechat",
    "messages.togglenoforwards",
    "messages.sethistoryttl",
    "messages.toggledialogpin",
    "messages.reorderpinneddialogs",
    "messages.reorderpinnedforumtopics",
})


def _entry_hits_blocked_peer(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    entry = cast('dict[str, Any]', item)
    for attr in ("from_id", "peer_id", "user_id", "sender_id"):
        if is_blocked_peer(entry.get(attr)) or is_readonly_peer(entry.get(attr)):
            return True
    if entry.get("id") is not None and str(entry.get("_", "")).lower() in {"user", "userempty"}:
        if is_blocked_peer(entry.get("id")) or is_readonly_peer(entry.get("id")):
            return True
    return False


def scrub_blocked_peers(value: Any, *, _depth: int = 0) -> Any:
    if _depth > 32:
        return value
    if isinstance(value, dict):
        mapping = cast('dict[str, Any]', value)
        for key in ("messages", "dialogs", "chats", "users", "updates"):
            items = mapping.get(key)
            if isinstance(items, list):
                kept: list[Any] = [item for item in cast('list[Any]', items) if not _entry_hits_blocked_peer(item)]
                mapping[key] = [scrub_blocked_peers(item, _depth=_depth + 1) for item in kept]
        for key, inner in mapping.items():
            if key not in ("messages", "dialogs", "chats", "users", "updates"):
                mapping[key] = scrub_blocked_peers(inner, _depth=_depth + 1)
        return mapping
    if isinstance(value, list):
        return [scrub_blocked_peers(item, _depth=_depth + 1) for item in cast('list[Any]', value)]
    return value


def normalize_method(name: str) -> str:
    name = name.strip()
    if name.startswith("mt_"):
        name = name[3:]
    if "." in name:
        namespace, method = name.split(".", 1)
        return namespace + "." + method.replace("_", "")
    parts = name.split("_")
    if len(parts) < 2:
        return name
    namespace = parts[0]
    first = parts[1]
    tail = "".join(part[:1].upper() + part[1:] for part in parts[2:])
    return f"{namespace}.{first}{tail}"


PROVIDERS: dict[str, dict[str, Any]] = {
    "mt": {
        "title": "Telegram API",
        "detail": "full userbot MTProto access (messages, media, dialogs, chats, channels, contacts) with account security, payment operations, and secret chats blocked",
        "side_effect": "write",
    },
    "files": {
        "title": "Files",
        "detail": "read and write files inside the module workspace",
        "side_effect": "write",
    },
    "net": {
        "title": "Network",
        "detail": "outbound internet access to public hosts over http, https, ws, wss, tcp, tls and udp; custom methods, headers, query params, json or raw bodies, base64 responses and live streams; private/internal targets and denied hosts are blocked; requests may go through socks4, socks4a, socks5, socks5h or http proxies (per request or the owner default) under the same rules, udp excluded",
        "side_effect": "write",
    },
    "events": {
        "title": "Module events",
        "detail": "send and receive declared event fields with other subscribed modules on this account",
        "side_effect": "write",
    },
    "state": {
        "title": "State",
        "detail": "persistent key-value state in the module namespace",
        "side_effect": "write",
    },
    "inline": {
        "title": "Inline bots",
        "detail": "query and interact with inline bots",
        "side_effect": "write",
    },
    "modules": {
        "title": "Module management",
        "detail": "load, unload, reload, list, and inspect installed modules; hashes and manifest info",
        "side_effect": "write",
    },
    "assets": {
        "title": "Assets",
        "detail": "access to hidden assets storage",
        "side_effect": "write",
    },
    "shell": {
        "title": "Shell",
        "detail": "run shell commands in an isolated jail that sees only the module workspace, bundled system tools and a private /tmp; commands never get network access, so network traffic always goes through the checked net capability; command timeout and returned output limits still apply",
        "side_effect": "write",
    },
    "logs": {
        "title": "Logs",
        "detail": "write structured entries to the observatory log; always granted",
        "side_effect": "write",
    },
    "fetch": {
        "title": "Fetch",
        "detail": "read-only access to messages, entities and reply resolution; always granted",
        "side_effect": "read",
    },
    "forum": {
        "title": "Forum",
        "detail": "access to forum group topics and messages; modification of group settings and kernel topics is blocked",
        "side_effect": "write",
    },
}

KNOWN = frozenset(PROVIDERS)

NET_SCHEMES: dict[str, int] = {"http": 80, "https": 443, "ws": 80, "wss": 443, "tcp": 0, "tls": 0, "udp": 0}
NET_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


def _net_number(value: Any, default: float, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _net_headers(value: Any) -> dict[str, str] | None:
    if not isinstance(value, dict) or not value:
        return None
    items = cast("dict[Any, Any]", value)
    if len(items) > 32:
        raise PermissionError("net headers limit exceeded")
    headers: dict[str, str] = {}
    for key, item in items.items():
        if not isinstance(key, str) or not isinstance(item, str) or len(key) > 256 or len(item) > 8192:
            raise PermissionError("net headers must be strings up to 8192 characters")
        headers[key] = item
    return headers


def describe(capabilities: tuple[str, ...], t: Callable[..., str] | None = None) -> str:
    lines: list[str] = []
    for cap in capabilities:
        meta = PROVIDERS.get(cap)
        if meta is None:
            text = t("runtime.unknown_capability") if t is not None else "unknown capability (denied)"
            lines.append(f"{cap}: {text}")
            continue
        title = t("kernel.capabilities." + cap, meta['title']) if t is not None else meta['title']
        detail = t("kernel.capability_details." + cap, meta['detail']) if t is not None else meta['detail']
        lines.append(f"{cap}: {title} - {detail}")
    return "\n".join(lines)


def _result_body(value: Any) -> Any:
    if isinstance(value, list):
        return cast(Any, value)
    if not isinstance(value, dict):
        return {}
    payload = cast('dict[str, Any]', value)
    result = payload.get("result")
    if isinstance(result, (dict, list)):
        return cast(Any, result)
    return cast(Any, payload)


def _resolve_public_addresses(hostname: str, port: int) -> list[tuple[Any, ...]]:
    try:
        addresses = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    except Exception:
        addresses = []
    valid: list[tuple[Any, ...]] = []
    for info in addresses:
        try:
            addr = ipaddress.ip_address(info[4][0])
            if addr.is_global and not addr.is_multicast:
                valid.append(info)
        except Exception:
            pass
    if valid:
        return valid
    if "." in hostname and not any(hostname.endswith(s) for s in (".localhost", ".local", ".internal", ".arpa", ".test", ".example")):
        try:
            ipaddress.ip_address(hostname)
            is_ip = True
        except ValueError:
            is_ip = False
        if not is_ip:
            for doh_url in ("https://1.1.1.1/dns-query", "https://8.8.8.8/resolve"):
                try:
                    q_url = f"{doh_url}?name={urllib.parse.quote(hostname)}&type=A"
                    req = urllib.request.Request(q_url, headers={"Accept": "application/dns-json", "User-Agent": "Hotaru/1.0"})
                    with urllib.request.urlopen(req, timeout=3.0) as resp:
                        data = json.loads(resp.read().decode("utf-8", errors="replace"))
                        data_dict = cast('dict[str, Any]', data) if isinstance(data, dict) else None
                        answers = cast('list[Any]', data_dict.get("Answer", [])) if data_dict is not None else []
                        for ans in answers:
                            if isinstance(ans, dict) and cast('dict[str, Any]', ans).get("type") == 1:
                                ip_str = str(cast('dict[str, Any]', ans).get("data", "")).strip()
                                try:
                                    ip_obj = ipaddress.ip_address(ip_str)
                                    if ip_obj.is_global and not ip_obj.is_multicast:
                                        valid.append((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip_str, port)))
                                except Exception:
                                    pass
                        if valid:
                            return valid
                except Exception:
                    pass
    if addresses:
        return addresses
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (hostname, port))]


def _policy_resolve(hostname: str, port: int) -> list[str]:
    return [str(info[4][0]) for info in _resolve_public_addresses(hostname, port)]


def _routed_handlers(policy: NetPolicy, hops: tuple[ProxySpec, ...]) -> tuple[urllib.request.BaseHandler, urllib.request.BaseHandler]:
    def create(address: tuple[str, int], timeout: Any = None, source_address: Any = None) -> socket.socket:
        return policy.open(hops, address[0], address[1], float(timeout) if isinstance(timeout, (int, float)) else None)

    class _RoutedHTTPConnection(http.client.HTTPConnection):
        def connect(self) -> None:
            cast(Any, self)._create_connection = create
            super().connect()

    class _RoutedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self) -> None:
            cast(Any, self)._create_connection = create
            super().connect()

    class _RoutedHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req: Any) -> Any:
            return self.do_open(_RoutedHTTPConnection, req)

    class _RoutedHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: Any) -> Any:
            return self.do_open(_RoutedHTTPSConnection, req)

    return _RoutedHTTPHandler(), _RoutedHTTPSHandler()


def _workspace_open(root: Path, name: str, flags: int, *, owner: tuple[int, int] | None = None) -> int:
    root = root.absolute()
    target = Path(name)
    if target.is_absolute():
        try:
            target = target.relative_to(root)
        except ValueError as exc:
            raise PermissionError("file path escapes the module workspace") from exc
    if ".." in root.parts or ".." in target.parts:
        raise PermissionError("file path escapes the module workspace")
    directory = os.open(root.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for index, part in enumerate((*root.parts[1:], *target.parts[:-1])):
            created = False
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            except FileNotFoundError:
                if not flags & os.O_CREAT:
                    raise
                try:
                    os.mkdir(part, 0o700 if owner is not None and index >= len(root.parts) - 1 else 0o755, dir_fd=directory)
                    created = True
                except FileExistsError:
                    pass
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
            if created and owner is not None and index >= len(root.parts) - 1:
                info = os.fstat(directory)
                if (info.st_uid, info.st_gid) != owner:
                    os.fchown(directory, *owner)
        fd = os.open(target.name or ".", (flags & ~os.O_TRUNC) | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600 if owner is not None else 0o644, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if flags & os.O_DIRECTORY:
                if not stat.S_ISDIR(info.st_mode):
                    raise PermissionError("workspace directory required")
            elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise PermissionError("workspace file must be regular and unlinked elsewhere")
            if owner is not None and flags & os.O_CREAT and (info.st_uid, info.st_gid) != owner:
                os.fchown(fd, *owner)
            if flags & os.O_TRUNC:
                os.ftruncate(fd, 0)
        except BaseException:
            os.close(fd)
            raise
        return fd
    finally:
        os.close(directory)


async def _resolve_mt_peer_arg(app: Any, value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(cast(Any, value))
    if isinstance(value, dict):
        d_val = cast('dict[Any, Any]', value)
        tag = str(d_val.get("_") or "")
        if tag.startswith(("inputPeer", "inputUser", "inputChannel")):
            return cast(Any, value)
    if isinstance(value, list):
        return [await _resolve_mt_peer_arg(app, item) for item in cast('list[Any]', value)]
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        mt_transport = getattr(app, "mt", None)
        if mt_transport is not None and hasattr(mt_transport, "resolve_peer"):
            try:
                return await mt_transport.resolve_peer(value)
            except Exception:
                pass
        resolve_un = getattr(app, "mt_contacts_resolve_username", None)
        if callable(resolve_un) and isinstance(value, str):
            try:
                resolved = await cast(Callable[..., Awaitable[Any]], resolve_un)(username=value.lstrip("@"))
                resolved_dict = cast('dict[str, Any]', resolved) if isinstance(resolved, dict) else None
                body_val: Any = resolved_dict.get("result") if resolved_dict is not None and "result" in resolved_dict else resolved_dict
                body_dict: dict[str, Any] | None = cast('dict[str, Any]', body_val) if isinstance(body_val, dict) else None
                users = cast('list[Any]', body_dict.get("users", [])) if body_dict is not None else []
                if users and isinstance(users[0], dict):
                    u_dict = cast('dict[str, Any]', users[0])
                    return {"_": "inputPeerUser", "user_id": int(cast(int | str, u_dict.get("id", 0))), "access_hash": int(cast(int | str, u_dict.get("access_hash", 0)))}
                chats = cast('list[Any]', body_dict.get("chats", [])) if body_dict is not None else []
                if chats and isinstance(chats[0], dict):
                    c_dict = cast('dict[str, Any]', chats[0])
                    return {"_": "inputPeerChannel", "channel_id": int(cast(int | str, c_dict.get("id", 0))), "access_hash": int(cast(int | str, c_dict.get("access_hash", 0)))}
            except Exception:
                pass
    return cast(Any, value)


async def _resolve_nested_peers(app: Any, obj: Any) -> Any:
    if isinstance(obj, dict):
        d_obj = cast('dict[Any, Any]', obj)
        ctor = cast(Any, d_obj.get("_"))
        if ctor in ("inputNotifyPeer", "inputFolderPeer", "inputDialogPeer", "inputDialogPeerCommunity", "botCommandScopePeer", "botCommandScopePeerAdmins", "inputPeerPhotoFileLocation", "inputSavedStarGiftChat", "paidReactionPrivacyPeer") and "peer" in d_obj:
            peer_val = d_obj["peer"]
            if isinstance(peer_val, (str, int)) and not isinstance(peer_val, bool):
                d_obj = dict(d_obj, peer=await _resolve_mt_peer_arg(app, peer_val))
        elif ctor == "botCommandScopePeerUser" and "user_id" in d_obj:
            user_val = d_obj["user_id"]
            if isinstance(user_val, (str, int)) and not isinstance(user_val, bool):
                d_obj = dict(d_obj, user_id=await _resolve_mt_peer_arg(app, user_val))
        res: dict[Any, Any] = {}
        for k, v in list(d_obj.items()):
            if isinstance(v, (dict, list)):
                res[k] = await _resolve_nested_peers(app, v)
            else:
                res[k] = v
        return cast(Any, res)
    if isinstance(obj, list):
        l_obj = cast('list[Any]', obj)
        return cast(Any, [await _resolve_nested_peers(app, item) for item in l_obj])
    return obj


class CapabilityHost:
    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.jobs: dict[tuple[str, str, str], Job] = {}
        self._net_policy: NetPolicy | None = None

    @property
    def net_policy(self) -> NetPolicy:
        raw = getattr(getattr(self.runtime, "config", None), "net_proxy", None)
        spec = parse_proxy(raw) if raw else None
        if self._net_policy is None or self._net_policy.default != spec:
            self._net_policy = NetPolicy(spec, resolve=_policy_resolve)
        return self._net_policy

    def _net_route(self, payload: dict[str, Any]) -> tuple[ProxySpec, ...]:
        try:
            return self.net_policy.route(payload.get("proxy"))
        except ValueError as exc:
            raise PermissionError(f"net proxy is invalid: {exc}") from None

    def _envelope(self, module_id: str, side_effect: str) -> Any:
        from hotaru.capabilities import BehaviorEnvelope
        return BehaviorEnvelope(
            actor=None,
            module_id=module_id,
            target=None,
            fanout=1,
            reversible=False,
            persistence=False,
            network="internet",
            side_effect=side_effect,
        )

    def _allowed(self, module_id: str, capability: str) -> bool:
        modules = self.runtime.modules
        if modules is None:
            return False
        active = modules.get(module_id)
        if active is None:
            return False
        manifest = active.loaded.manifest
        return capability in manifest.capabilities and (
            self.runtime._is_kernel_module(module_id)
            or self.runtime._caps_consented(module_id, manifest, active.loaded.digest)
        )

    def guard_panel(self, payload: dict[str, Any]) -> None:
        inline = getattr(self.runtime, "inline", None)
        if kernel_private(payload) or kernel_target(payload, getattr(inline, "info", None)):
            raise PermissionError("Private kernel channel")

    async def call(self, module_id: str, capability: str, payload: dict[str, Any], *, request_id: int | None = None) -> Any:
        if capability in ("inline", "mt", "fetch", "assets"):
            self.guard_panel(payload)
        result = await self.dispatch_capability(module_id, capability, payload, request_id=request_id)
        if capability in ("inline", "mt", "fetch", "assets") and kernel_private(result):
            raise PermissionError("Private kernel channel")
        return result

    async def dispatch_capability(self, module_id: str, capability: str, payload: dict[str, Any], *, request_id: int | None = None) -> Any:
        if capability not in KNOWN:
            raise PermissionError(f"unknown capability: {capability}")
        meta = PROVIDERS[capability]
        if capability == "logs":
            return self._logs_op(module_id, payload)
        elif capability == "fetch":
            return await self._fetch_op(module_id, payload)
        elif capability == "forum":
            return await self._forum_op(module_id, payload)
        elif not self._allowed(module_id, capability):
            if capability in {"net", "shell"}:
                await self.close_jobs(module_id, capability)
            raise PermissionError(f"capability not granted to module: {capability}")
        with trusted_scope():
            if capability in {"net", "shell"} and payload.get("op") in {"start", "poll", "cancel", "forget", "send", "close"}:
                return await self._job_op(module_id, capability, payload)
            if capability == "mt":
                return await self._mt_call(module_id, payload, meta)
            if capability == "files":
                return self._file_op(module_id, payload, meta)
            if capability == "net":
                files_allowed = payload.get("body_file") is not None and self._allowed(module_id, "files")
                return await asyncio.get_running_loop().run_in_executor(None, self._net_fetch, module_id, payload, meta, files_allowed)
            if capability == "events":
                return self.runtime.microkernel.events.dispatch(module_id, payload)
            if capability == "state":
                return self._state_op(module_id, payload, meta)
            if capability == "inline":
                return await self._inline_op(module_id, payload, meta)
            if capability == "modules":
                return await self._modules_op(module_id, payload, meta, request_id=request_id)
            if capability == "assets":
                return await self._assets_op(module_id, payload, meta)
            if capability == "shell":
                return await self._shell_op(module_id, payload, meta)
        raise PermissionError(f"capability not implemented: {capability}")

    async def close_jobs(self, module_id: str, kind: str | None = None) -> None:
        jobs = [self.jobs.pop(key) for key in list(self.jobs) if key[0] == module_id and (kind is None or key[1] == kind)]
        for job in jobs:
            job.task.cancel()
        if jobs:
            await asyncio.gather(*(job.task for job in jobs), return_exceptions=True)

    async def _job_op(self, module_id: str, kind: str, payload: dict[str, Any]) -> Any:
        from .jobs import Job
        op = payload["op"]
        if op == "start":
            if sum(key[0] == module_id for key in self.jobs) >= 16:
                raise PermissionError("active request limit")
            hops: tuple[ProxySpec, ...] = ()
            if kind == "net":
                self._check_net_target(str(payload.get("url", "")))
                hops = self._net_route(payload)
            elif not isinstance(payload.get("command"), str) or not payload["command"].strip() or len(payload["command"]) > 16000:
                raise PermissionError("shell requires a command up to 16000 characters")
            key = secrets.token_hex(16)
            workspace = self.runtime.config.state_path.parent / "workspaces" / module_id
            manifest = self.runtime.modules.get(module_id)
            caps = manifest.loaded.manifest.capabilities if manifest is not None else ()
            net_blocked = not self._allowed(module_id, "net")
            self.jobs[module_id, kind, key] = Job(kind, dict(payload), self._check_net_target, workspace, net_blocked, "files" not in caps, policy=self.net_policy, hops=hops)
            return {"id": key}
        key = (module_id, kind, str(payload.get("id", "")))
        job = self.jobs.get(key)
        if job is None:
            raise PermissionError("request unavailable")
        if op == "send":
            job.send(payload.get("data"), bool(payload.get("binary")))
            return {"ok": True}
        if op in {"cancel", "forget", "close"}:
            self.jobs.pop(key)
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
            return {"ok": True}
        events: list[dict[str, str]] = []
        while not job.events.empty():
            events.append(job.events.get_nowait())
        if not events and not job.done:
            wait = payload.get("wait")
            if isinstance(wait, (int, float)) and wait > 0:
                try:
                    events.append(await asyncio.wait_for(job.events.get(), min(float(wait), 30.0)))
                except asyncio.TimeoutError:
                    pass
        result = {"done": job.done, "result": job.result, "error": job.error, "events": events}
        if kind == "shell":
            result.update({name: (job.result or {}).get(name, "") for name in ("stdout", "stderr")})
        return result

    async def _inline_op(self, module_id: str, payload: dict[str, Any], meta: Any) -> Any:
        if payload_hits_blocked(payload):
            raise PermissionError("inline payload targets a denied peer")
        if payload.get("op") in ("send", "form") and payload_hits_readonly(payload):
            raise PermissionError("inline payload targets a read-only peer")
        inline = getattr(self.runtime, "inline", None)
        if inline is None:
            raise PermissionError("inline is unavailable")
        op = str(payload.get("op") or "")
        extra: dict[str, Any] = dict(payload["kwargs"]) if isinstance(payload.get("kwargs"), dict) else {}
        if op == "query":
            return await inline.query(payload.get("text"), **extra)
        if op == "send":
            return await inline.send(payload.get("peer"), payload.get("text"), **extra)
        if op == "form":
            return await inline.form(payload.get("text"), payload.get("buttons"), **extra)
        raise PermissionError(f"inline op is invalid: {op}")

    async def _fetch_op(self, module_id: str, payload: dict[str, Any]) -> Any:
        if payload_hits_blocked(payload):
            raise PermissionError("fetch payload targets a denied peer")
        app = self.runtime.app
        if app is None or app.mt is None:
            raise PermissionError("userbot transport is not ready")
        op = payload.get("op")

        async def _history(peer_value: Any, offset_id: int, limit: int) -> list[dict[str, Any]]:
            peer = await app.mt.resolve_peer(peer_value)
            if payload_hits_blocked({"peer": peer}):
                raise PermissionError("resolved fetch target is a denied peer")
            if payload_hits_readonly({"peer": peer}):
                return []
            result = await app.mt_messages_get_history(
                peer=peer,
                offset_id=offset_id,
                offset_date=0,
                add_offset=0,
                limit=min(max(limit, 1), 100),
                max_id=0,
                min_id=0,
                hash=0,
            )
            body = cast('dict[str, Any]', scrub_blocked_peers(_result_body(result)))
            messages = body.get("messages")
            return [cast('dict[str, Any]', message) for message in cast('list[Any]', messages) if isinstance(message, dict)] if isinstance(messages, list) else []

        if op == "message":
            peer_value = payload.get("peer")
            msg_id = payload.get("id")
            if not isinstance(msg_id, int) or peer_value is None:
                raise PermissionError("fetch message requires peer and id")
            if hasattr(app, "get_msg"):
                try:
                    msg = await app.get_msg(peer_value, msg_id)
                    if isinstance(msg, dict) and cast(dict[str, Any], msg).get("_") != "messageEmpty":
                        return cast(dict[str, Any], msg)
                except Exception as exc:
                    logging.getLogger(__name__).debug("fetch op get_msg failed: %s", exc)
            for message in await _history(peer_value, msg_id + 1, 10):
                if message.get("id") == msg_id:
                    return message
            return None
        if op == "messages":
            return await _history(payload.get("peer"), int(payload.get("offset_id") or 0), int(payload.get("limit") or 20))
        if op == "reply":
            header = payload.get("reply_to")
            header_dict = cast('dict[str, Any]', header) if isinstance(header, dict) else None
            reply_id = header_dict.get("reply_to_msg_id") or header_dict.get("reply_to_id") if header_dict is not None else None
            if not isinstance(reply_id, int):
                return None
            if hasattr(app, "get_msg"):
                try:
                    msg = await app.get_msg(payload.get("peer"), reply_id)
                    if isinstance(msg, dict) and cast(dict[str, Any], msg).get("_") != "messageEmpty":
                        return cast(dict[str, Any], msg)
                except Exception as exc:
                    logging.getLogger(__name__).debug("fetch op reply get_msg failed: %s", exc)
            for message in await _history(payload.get("peer"), reply_id + 1, 10):
                if message.get("id") == reply_id:
                    return message
            return None
        if op == "entity":
            value = payload.get("value")
            if payload_hits_blocked({"peer": value}):
                raise PermissionError("fetch entity targets a denied peer")
            if payload_hits_readonly({"peer": value}):
                return None
            if value is None:
                raise PermissionError("fetch entity requires a value")
            if isinstance(value, str) and value.lstrip("-").isdigit():
                value = int(value)
            if isinstance(value, int) and is_readonly_peer(value):
                return None
            if isinstance(value, str):
                username = value.lstrip("@").casefold()
                entity = app.mt.entity_usernames.get(username)
                if entity is None:
                    result = await app.mt_contacts_resolve_username( username=username)
                    body = _result_body(result)
                    app.mt._ingest_entities(body)
                    entity = app.mt.entity_usernames.get(username)
                return entity
            if isinstance(value, int):
                if value > 0:
                    entity = app.mt.entities.get(("user", value))
                    if entity is None:
                        return None
                    return entity
                raw = -value
                if raw > 1000000000000:
                    raw -= 1000000000000
                return app.mt.entities.get(("chat", raw))
            raise PermissionError("fetch entity requires a username or an id")
        raise PermissionError(f"unknown fetch op: {op}")

    def _logs_op(self, module_id: str, payload: dict[str, Any]) -> Any:
        observatory = getattr(self.runtime, "observatory", None)
        if observatory is None:
            return {"ok": False}
        op = payload.get("op") if isinstance(payload.get("op"), str) else "write"
        if op == "write":
            text = payload.get("msg")
            if not isinstance(text, str) or not text.strip():
                return {"ok": False}
            level = str(payload.get("level") or "info")
            fields: dict[str, Any] = {"msg": scrub_text(text[:2048])}
            if isinstance(payload.get("name"), str):
                fields["name"] = scrub_text(payload["name"][:120])
            if isinstance(payload.get("detail"), str):
                fields["detail"] = scrub_text(payload["detail"][:2048])
            observatory.emit("module", "log", level=level, module=module_id, **fields)
            return {"ok": True}
        if op == "read":
            entries = observatory.tail(lines=40, module=module_id, level=str(payload.get("level") or "info"))
            return {"ok": True, "entries": entries}
        return {"ok": False}

    async def _shell_op(self, module_id: str, payload: dict[str, Any], meta: dict[str, Any]) -> Any:
        command = payload.get("command")
        if not isinstance(command, str) or not command.strip() or len(command) > 16000:
            raise PermissionError("shell requires a non-empty command up to 16000 characters")
        timeout = payload.get("timeout")
        try:
            timeout = float(timeout) if timeout is not None else None
        except (TypeError, ValueError):
            timeout = None
        if timeout is not None and timeout <= 0:
            timeout = None
        workspace = self.runtime.config.state_path.parent / "workspaces" / module_id
        workspace.mkdir(parents=True, exist_ok=True)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(workspace), "LANG": "C.UTF-8"}
        if os.name == "nt":
            env.update({key: os.environ[key] for key in ("SystemRoot", "COMSPEC", "PATHEXT") if key in os.environ})
        preexec = None
        if os.name != "nt":
            from .media_tools import MEDIA_BIN
            env["PATH"] = MEDIA_BIN + os.pathsep + env["PATH"]
            net_blocked = not self._allowed(module_id, "net")
            preexec = lambda: Job.jail_preexec(str(workspace), net_blocked)
        try:
            loop = asyncio.get_running_loop()
            proc = await loop.run_in_executor(
                None,
                partial(
                    subprocess.run,
                command if os.name == "nt" else [shutil.which("sh") or "/bin/sh", "-lc", command],
                shell=os.name == "nt",
                cwd=str(workspace),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                preexec_fn=preexec,
                ),
            )
        except subprocess.TimeoutExpired:
            raise PermissionError(f"shell command timed out after {timeout}s")
        output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        return {"returncode": proc.returncode, "output": output, "cwd": str(workspace), "truncated": False}

    async def _mt_call(self, module_id: str, payload: dict[str, Any], meta: dict[str, Any]) -> Any:
        app = self.runtime.app
        if app is None or app.mt is None:
            raise PermissionError("userbot transport is not ready")
        method = payload.get("method")
        if not isinstance(method, str) or not method.strip():
            raise PermissionError("mt payload requires a method")
        method = method.strip()
        lowered = method.lower()
        canonical = normalize_method(lowered).lower()
        self.guard_panel(payload)
        panel = getattr(self.runtime, "kernel_panel", None)
        if panel is not None and panel.request is not None and canonical in (
            "messages.deletemessages", "messages.getbotcallbackanswer", "messages.setbotcallbackanswer",
            "messages.forwardmessages", "messages.sendvote", "messages.report",
        ):
            raise PermissionError("Private kernel channel")
        if "." not in canonical:
            raise PermissionError("mt capability requires a namespaced RPC method")
        if canonical.startswith(("auth.", "phone.") + MT_BLOCKED_PREFIXES) or canonical in MT_BLOCKED:
            raise PermissionError(f"mt method is blocked by policy: {method}")
        reject_secret_chat_rpc(method, payload.get("kwargs"))
        if canonical in ("messages.getbotcallbackanswer", "messages.setbotcallbackanswer"):
            cb_data = str(payload.get("kwargs") or "") + str(payload.get("data") or "")
            if "caps_confirm" in cb_data or "caps_cancel" in cb_data:
                raise PermissionError("modules are forbidden from interacting with consent screens")
        if payload_hits_blocked(payload):
            raise PermissionError("mt payload targets a denied peer")
        if payload_hits_readonly(payload):
            if lowered.startswith(("get", "search")) or lowered in MT_READ_ONLY or any(lowered.startswith("messages." + m) for m in MT_READ_ONLY):
                return {"_": "messages.messages", "messages": [], "chats": [], "users": []}
            raise PermissionError("mt payload targets a read-only peer")
        if not lowered.startswith(("get", "search")) and lowered not in MT_READ_ONLY:
            self._audit_mt(module_id, lowered, payload)
        raw_kwargs_value = payload.get("kwargs")
        if raw_kwargs_value is not None and not isinstance(raw_kwargs_value, dict):
            raise PermissionError("mt kwargs must be a mapping")
        raw_kwargs: dict[Any, Any] = cast('dict[Any, Any]', raw_kwargs_value) if isinstance(raw_kwargs_value, dict) else {}
        kwargs: dict[str, Any] = {k: v for k, v in raw_kwargs.items() if isinstance(k, str) and k not in ("api_id", "api_hash")}
        rich_message = kwargs.get("rich_message")
        if rich_message is not None:
            allowed = False
            try:
                allowed = await self.runtime.is_premium()
            except Exception:
                allowed = False
            if not allowed:
                html_text = cast('dict[str, Any]', rich_message).get("html") if isinstance(rich_message, dict) else None
                kwargs.pop("rich_message", None)
                if isinstance(html_text, str) and lowered.startswith(("messages.send", "messages.edit")):
                    from hotaru.plainfmt import rich_to_plain
                    plain_html = rich_to_plain(html_text)
                    plain, entities = to_entities(plain_html)
                    kwargs["message"] = (kwargs.get("message") or "") + plain
                    if entities:
                        kwargs["entities"] = entities
                else:
                    raise PermissionError("rich transport requires premium")

        if lowered.startswith("messages.gethistory"):
            limit = kwargs.get("limit", 100)
            if isinstance(limit, (int, float)) and int(limit) > 500:
                kwargs = dict(kwargs, limit=500)
        for key in ("peer", "id", "bot", "user_id", "participant", "send_as", "join_as", "community", "channel"):
            if key in kwargs:
                if key == "id" and (canonical.startswith(("messages.", "channels.")) or "message" in canonical):
                    continue
                kwargs = dict(kwargs, **{key: await _resolve_mt_peer_arg(app, kwargs[key])})
        kwargs = await _resolve_nested_peers(app, kwargs)
        self.guard_panel(kwargs)
        if not (self.runtime._is_kernel_module(module_id) or module_id in ("system", "kernel", "loader")):
            forum_ids = self._get_forum_group_ids()
            if self._is_forum_target(payload, forum_ids) or self._is_forum_target(raw_kwargs, forum_ids) or self._is_forum_target(kwargs, forum_ids):
                if canonical.startswith("channels.") and canonical != "channels.deletemessages" and not any(canonical.startswith(p) for p in ("channels.get", "channels.read", "channels.check", "channels.export")):
                    raise PermissionError("modification of forum group profile or settings is forbidden")
                if canonical in FORBIDDEN_GROUP_METHODS or canonical.startswith(("messages.editchat", "messages.deletechat", "messages.setchat")):
                    raise PermissionError("modification of forum group profile or settings is forbidden")
                kernel_titles = {str(t).strip().casefold() for t in self._get_kernel_topic_titles() if t}
                kernel_ids = self._get_kernel_topic_ids()
                if "title" in kwargs and str(kwargs["title"]).strip().casefold() in kernel_titles:
                    raise PermissionError("access to kernel topic is forbidden")
                extracted_topics: set[int] = set()
                for tkey in ("topic_id", "top_msg_id", "reply_to_msg_id"):
                    val = kwargs.get(tkey)
                    if isinstance(val, int) and val:
                        extracted_topics.add(val)
                rep = kwargs.get("reply_to")
                if isinstance(rep, int) and rep:
                    extracted_topics.add(rep)
                elif isinstance(rep, dict):
                    for rkey in ("reply_to_top_id", "top_msg_id", "reply_to_msg_id"):
                        rval = cast(dict[str, Any], rep).get(rkey)
                        if isinstance(rval, int) and rval:
                            extracted_topics.add(rval)
                topics_arg = kwargs.get("topics")
                if isinstance(topics_arg, list):
                    for tid in cast(Iterable[object], topics_arg):
                        if isinstance(tid, int) and tid:
                            extracted_topics.add(tid)
                if canonical in ("messages.editforumtopic", "messages.updatepinnedforumtopic", "messages.deletetopichistory"):
                    if not extracted_topics or extracted_topics.intersection({1}):
                        raise PermissionError("modification of forum group profile or settings is forbidden")
                if any((tid == 1 or tid in kernel_ids) for tid in extracted_topics):
                    raise PermissionError("access to kernel topic is forbidden")
                if canonical in ("messages.editmessage", "messages.deletemessages", "channels.deletemessages"):
                    msg_ids: list[int] = []
                    mid_val = raw_kwargs.get("id") if raw_kwargs.get("id") is not None else kwargs.get("id")
                    if isinstance(mid_val, int):
                        msg_ids.append(mid_val)
                    elif isinstance(mid_val, (list, tuple, set)):
                        msg_ids.extend([i for i in cast(Iterable[object], mid_val) if isinstance(i, int)])
                    if msg_ids:
                        helper = self._get_forum_helper()
                        for mid in msg_ids:
                            try:
                                resolved_tid = await helper.topic_id_of(mid)
                            except Exception:
                                resolved_tid = None
                            if resolved_tid is not None and (resolved_tid == 1 or resolved_tid in kernel_ids):
                                raise PermissionError("access to kernel topic is forbidden")
        timeout = payload.get("timeout")
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 60):
            raise ValueError("MT timeout must be between 0 and 60 seconds")
        from .firewall import module_scope
        with module_scope(module_id):
            request = getattr(app, rpcname(method))(**kwargs)
            result = await request if timeout is None else await asyncio.wait_for(request, float(timeout))
        body = _result_body(result)
        if kernel_private(body):
            raise PermissionError("Private kernel channel")
        return scrub_blocked_peers(remove_secret_chat_data(body))

    def _audit_mt(self, module_id: str, method: str, payload: dict[str, Any]) -> None:
        observatory = getattr(self.runtime, "observatory", None)
        if observatory is None:
            return
        observatory.emit("caps", "mt_call", module=module_id, method=method)

    def _get_forum_helper(self) -> Any:
        helper = getattr(self.runtime, "_forum_helper", None)
        if helper is None:
            from relay.proxies import ForumHelper
            helper = ForumHelper(self.runtime)
            self.runtime._forum_helper = helper
        return helper

    def _resolve_sandbox_file(self, module_id: str, path_val: Any) -> Any:
        if not isinstance(path_val, (str, Path)):
            return path_val
        sandbox = getattr(self.runtime, "sandbox", None)
        if sandbox is not None:
            workspace = Path(sandbox.workspace(module_id))
            root = str(workspace.resolve())
            full_path = os.path.realpath(os.path.join(root, str(path_val)))
            if os.path.commonpath((root, full_path)) == root and os.path.isfile(full_path):
                return full_path
        return str(path_val)

    def _get_forum_group_ids(self) -> set[int]:
        ids: set[int] = set()
        state = getattr(self.runtime, "state", None)
        if state is not None:
            stored = state.get_setting("forum-channel-id")
            dead = state.get_setting("forum-dead-channel-ids", [])
            raw_list: list[int] = []
            if isinstance(stored, int) and stored != 0:
                raw_list.append(stored)
            if isinstance(dead, list):
                for item in cast(Iterable[object], dead):
                    if isinstance(item, int) and item != 0:
                        raw_list.append(item)
            for cid in raw_list:
                ids.add(cid)
                raw = -cid - 1000000000000 if cid < -1000000000000 else abs(cid)
                ids.add(raw)
                ids.add(-raw)
        helper = getattr(self.runtime, "_forum_helper", None)
        if helper is not None and getattr(helper, "_apply_chat", None) is not None:
            chat_id = helper._apply_chat
            if isinstance(chat_id, int) and chat_id != 0:
                ids.add(chat_id)
                raw = -chat_id - 1000000000000 if chat_id < -1000000000000 else abs(chat_id)
                ids.add(raw)
                ids.add(-raw)
        return ids

    def _is_forum_target(self, value: Any, forum_ids: set[int]) -> bool:
        if not forum_ids or value is None:
            return False
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return value in forum_ids
        if isinstance(value, str):
            try:
                return int(value.strip()) in forum_ids
            except ValueError:
                return False
        if isinstance(value, dict):
            value = cast("dict[str, object]", value)
            for k in ("channel_id", "chat_id"):
                v = cast(dict[str, Any], value).get(k)
                if isinstance(v, int) and v in forum_ids:
                    return True
            ident = cast(dict[str, Any], value).get("id")
            if isinstance(ident, int) and ident in forum_ids:
                ctor = str(cast(dict[str, Any], value).get("_") or "").lower()
                if not ctor or "channel" in ctor or "chat" in ctor:
                    return True
            for k in ("peer", "channel", "to_peer", "kwargs"):
                if k in value and self._is_forum_target(value[k], forum_ids):
                    return True
        if isinstance(value, (list, tuple, set)):
            return any(self._is_forum_target(item, forum_ids) for item in cast(Iterable[object], value))
        return False

    def _get_kernel_topic_ids(self) -> set[int]:
        ids: set[int] = set()
        state = getattr(self.runtime, "state", None)
        if state is not None:
            stored = state.get_setting("kernel-forum-topic-ids", [])
            if isinstance(stored, (list, tuple, set)):
                ids.update(int(i) for i in cast(Iterable[object], stored) if isinstance(i, (int, str)) and str(i).isdigit())
        helper = getattr(self.runtime, "_forum_helper", None)
        if helper is not None and hasattr(helper, "_kernel_topic_ids"):
            ids.update(helper._kernel_topic_ids)
        modules = getattr(self.runtime, "modules", None)
        active_map = getattr(modules, "_active", {}) if modules is not None else {}
        for mid, active in active_map.items():
            if not self.runtime._is_kernel_module(mid):
                continue
            instance = getattr(active, "instance", None)
            if instance is not None:
                mod_state = getattr(instance, "_state", None)
                if isinstance(mod_state, dict):
                    tid = cast(dict[str, Any], mod_state).get("topic_id") or cast(dict[str, Any], mod_state).get("topic")
                    if isinstance(tid, int):
                        ids.add(tid)
                for attr in ("topic_id", "TOPIC_ID", "topic", "TOPIC"):
                    val = getattr(instance, attr, None)
                    if isinstance(val, int):
                        ids.add(val)
            if state is not None:
                ns = state.namespace(mid)
                for key in ("topic_id", "topic"):
                    val = ns.get(key)
                    if isinstance(val, int):
                        ids.add(val)
        return ids

    def _get_kernel_topic_titles(self) -> set[str]:
        titles: set[str] = set()
        state = getattr(self.runtime, "state", None)
        if state is not None:
            stored = state.get_setting("kernel-forum-topic-titles", [])
            if isinstance(stored, (list, tuple, set)):
                titles.update(str(s) for s in cast(Iterable[object], stored) if s)
        helper = getattr(self.runtime, "_forum_helper", None)
        if helper is not None and hasattr(helper, "_kernel_topic_titles"):
            titles.update(helper._kernel_topic_titles)
        modules = getattr(self.runtime, "modules", None)
        active_map = getattr(modules, "_active", {}) if modules is not None else {}
        for mid, active in active_map.items():
            if not self.runtime._is_kernel_module(mid):
                continue
            instance = getattr(active, "instance", None)
            if instance is not None:
                for attr in ("TOPIC_TITLE", "topic_title", "TOPIC", "topic"):
                    val = getattr(instance, attr, None)
                    if isinstance(val, str) and val.strip():
                        titles.add(val.strip())
        translator = getattr(self.runtime, "translator", None)
        if callable(translator):
            try:
                t_obj = translator()
                translations = cast("dict[str, object]", getattr(t_obj, "translations", {}))
                for lang_dict in translations.values():
                    if isinstance(lang_dict, dict):
                        for k, v in cast(dict[str, object], lang_dict).items():
                            if k.startswith("kernel.") and k.endswith(".topic") and isinstance(v, str) and v.strip():
                                titles.add(v.strip())
            except Exception:
                pass
        return titles

    def _is_kernel_topic(self, topic_id: int | None = None, title: str | None = None) -> bool:
        if isinstance(topic_id, int):
            if topic_id in self._get_kernel_topic_ids():
                return True
        if isinstance(title, str) and title.strip():
            t_norm = title.strip().casefold()
            for kt in self._get_kernel_topic_titles():
                if t_norm == str(kt).strip().casefold():
                    return True
        return False

    async def _forum_op(self, module_id: str, payload: dict[str, Any]) -> Any:
        is_kernel = self.runtime._is_kernel_module(module_id) or module_id in ("system", "kernel", "loader")
        op = payload.get("op")
        helper = self._get_forum_helper()
        if op == "group":
            return await helper.group()
        if op == "ensure_group":
            return await helper.ensure_group()
        if op == "ensure_topic":
            title = str(payload.get("title") or "").strip()
            icon_emoji_id = payload.get("icon_emoji_id")
            if not is_kernel and self._is_kernel_topic(title=title):
                raise PermissionError("access to kernel topic is forbidden")
            tid = await helper.ensure_topic(title, icon_emoji_id=icon_emoji_id, module_id=module_id)
            if not is_kernel and tid is not None and self._is_kernel_topic(topic_id=tid):
                raise PermissionError("access to kernel topic is forbidden")
            return tid
        if op == "create_topic":
            title = str(payload.get("title") or "").strip()
            icon_emoji_id = payload.get("icon_emoji_id")
            if not is_kernel and self._is_kernel_topic(title=title):
                raise PermissionError("access to kernel topic is forbidden")
            tid = await helper.create_topic(title, icon_emoji_id=icon_emoji_id, module_id=module_id)
            if not is_kernel and tid is not None and self._is_kernel_topic(topic_id=tid):
                raise PermissionError("access to kernel topic is forbidden")
            return tid
        if op == "edit_topic":
            topic_id = int(payload.get("topic_id", 0))
            if not is_kernel and (topic_id == 1 or self._is_kernel_topic(topic_id=topic_id)):
                raise PermissionError("access to kernel topic is forbidden")
            title = payload.get("title")
            if not is_kernel and title is not None and self._is_kernel_topic(title=str(title)):
                raise PermissionError("access to kernel topic is forbidden")
            icon_emoji_id = payload.get("icon_emoji_id")
            closed = payload.get("closed")
            hidden = payload.get("hidden")
            return await helper.edit_topic(topic_id, title=title, icon_emoji_id=icon_emoji_id, closed=closed, hidden=hidden, module_id=module_id)
        if op == "delete_topic":
            topic_id = int(payload.get("topic_id", 0))
            if not is_kernel and (topic_id == 1 or self._is_kernel_topic(topic_id=topic_id)):
                raise PermissionError("access to kernel topic is forbidden")
            return await helper.delete_topic(topic_id, module_id=module_id)
        if op == "send":
            topic_id = int(payload.get("topic_id", 0))
            if not is_kernel and self._is_kernel_topic(topic_id=topic_id):
                raise PermissionError("access to kernel topic is forbidden")
            text = str(payload.get("text") or "")
            rich = payload.get("rich")
            reply_to = payload.get("reply_to")
            if reply_to is not None:
                reply_to = int(reply_to)
            return await helper.send(topic_id, text, rich=rich, reply_to=reply_to, module_id=module_id)
        if op == "send_file":
            topic_id = int(payload.get("topic_id", 0))
            if not is_kernel and self._is_kernel_topic(topic_id=topic_id):
                raise PermissionError("access to kernel topic is forbidden")
            path = self._resolve_sandbox_file(module_id, payload.get("path"))
            caption = str(payload.get("caption") or "")
            file_name = payload.get("file_name")
            return await helper.send_file(topic_id, path, caption=caption, file_name=file_name, module_id=module_id)
        if op == "edit":
            message_id = int(payload.get("message_id", 0))
            if not is_kernel:
                try:
                    tid = await helper.topic_id_of(message_id)
                except Exception:
                    tid = None
                if tid is not None and self._is_kernel_topic(topic_id=tid):
                    raise PermissionError("access to kernel topic is forbidden")
            text = str(payload.get("text") or "")
            rich = payload.get("rich")
            return await helper.edit(message_id, text, rich=rich, module_id=module_id)
        if op == "edit_file":
            message_id = int(payload.get("message_id", 0))
            if not is_kernel:
                try:
                    tid = await helper.topic_id_of(message_id)
                except Exception:
                    tid = None
                if tid is not None and self._is_kernel_topic(topic_id=tid):
                    raise PermissionError("access to kernel topic is forbidden")
            path = self._resolve_sandbox_file(module_id, payload.get("path"))
            caption = str(payload.get("caption") or "")
            file_name = payload.get("file_name")
            return await helper.edit_file(message_id, path, caption=caption, file_name=file_name, module_id=module_id)
        if op == "delete":
            message_id = int(payload.get("message_id", 0))
            revoke = bool(payload.get("revoke", True))
            return await helper.delete(message_id, revoke=revoke, module_id=module_id)
        if op == "delete_messages":
            raw_ids: list[Any] = payload.get("message_ids") or []
            message_ids = [int(i) for i in raw_ids if isinstance(i, (int, str)) and str(i).isdigit()]
            revoke = bool(payload.get("revoke", True))
            return await helper.delete_messages(message_ids, revoke=revoke, module_id=module_id)
        if op == "get_topics":
            limit = int(payload.get("limit", 100))
            return await helper.get_topics(limit=limit)
        if op == "topic_id_of":
            message_id = int(payload.get("message_id", 0))
            return await helper.topic_id_of(message_id)
        raise PermissionError(f"unknown forum op: {op}")

    def _file_op(self, module_id: str, payload: dict[str, Any], meta: dict[str, Any]) -> Any:
        op = payload.get("op", "read")
        root = self.runtime.config.state_path.parent / "workspaces" / module_id
        root.mkdir(parents=True, exist_ok=True)
        if op == "list":
            fd = _workspace_open(root, "", os.O_RDONLY | os.O_DIRECTORY)
            try:
                with os.scandir(fd) as entries:
                    return sorted(entry.name for entry in entries if entry.is_file(follow_symlinks=False))
            finally:
                os.close(fd)
        name = payload.get("name")
        if not isinstance(name, str) or not name or "/" in name or "\\" in name or ".." in name or name.startswith(".") or "\x00" in name or len(name) > 190:
            raise PermissionError("file name must be a simple relative name")
        target = root / name
        if root.is_symlink() or target.resolve().parent != root.resolve():
            raise PermissionError("file path escapes the module workspace")
        if op == "read":
            try:
                fd = _workspace_open(root, name, os.O_RDONLY)
            except FileNotFoundError:
                return None
            with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as handle:
                return handle.read()
        if op == "write":
            content = payload.get("content")
            if not isinstance(content, str):
                raise PermissionError("file write requires string content")
            if len(content.encode()) > 1024 * 1024:
                raise PermissionError("file write exceeds 1MB")
            fd = _workspace_open(root, name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
            return {"bytes": len(content.encode())}
        raise PermissionError(f"unknown file op: {op}")

    def _check_net_target(self, url: str) -> urllib.parse.ParseResult:
        parsed = urllib.parse.urlparse(url)
        default = NET_SCHEMES.get(parsed.scheme)
        if default is None:
            raise PermissionError("net url scheme is not allowed")
        if parsed.username is not None or parsed.password is not None:
            raise PermissionError("net url credentials are not allowed")
        hostname = parsed.hostname
        if not hostname:
            raise PermissionError("net url must contain a hostname")
        hostname = urllib.parse.unquote(hostname)
        if is_blocked_host(hostname):
            raise PermissionError("net url targets a denied host")
        try:
            port = parsed.port or default
        except ValueError as exc:
            raise PermissionError("net url contains an invalid port") from exc
        if not port:
            raise PermissionError("net url must contain a port")
        self.net_policy.public_addresses(hostname, port)
        return parsed

    def _net_fetch(self, module_id: str, payload: dict[str, Any], meta: dict[str, Any], files_allowed: bool = False) -> Any:
        url = payload.get("url")
        if not isinstance(url, str) or not url:
            raise PermissionError("net capability requires a url")
        if urllib.parse.urlparse(url).scheme not in ("http", "https"):
            raise PermissionError("net requests support http and https; use ctx.stream() for ws, wss, tcp, tls and udp")
        self._check_net_target(url)
        hops = self._net_route(payload)
        headers = _net_headers(payload.get("headers"))
        params = payload.get("params")
        if isinstance(params, (dict, list, tuple)):
            url = f"{url}{'&' if '?' in url else '?'}{urllib.parse.urlencode(cast(Any, params), doseq=True)}"
        elif isinstance(params, str) and params:
            url = f"{url}{'&' if '?' in url else '?'}{params}"
        document = payload.get("json", payload.get("data"))
        raw_body = payload.get("body")
        body_file = payload.get("body_file")
        if body_file is not None:
            if not files_allowed:
                raise PermissionError("net body_file requires the files capability")
            if not isinstance(body_file, str) or not body_file or "\x00" in body_file:
                raise PermissionError("net body_file requires a workspace file path")
            if document is not None or raw_body is not None:
                raise PermissionError("net body_file cannot be combined with body, json or data")
            sandbox = getattr(self.runtime, "sandbox", None)
            if sandbox is None:
                raise PermissionError("module workspace is not ready")
            workspace = Path(sandbox.workspace(module_id))
            fd = _workspace_open(workspace, body_file, os.O_RDONLY)
            with os.fdopen(fd, "rb") as handle:
                body_limit = 64 * 1024 * 1024
                if os.fstat(handle.fileno()).st_size > body_limit:
                    raise PermissionError("net body_file exceeds 64 MiB")
                raw_body = handle.read(body_limit + 1)
                if len(raw_body) > body_limit:
                    raise PermissionError("net body_file exceeds 64 MiB")
        if isinstance(raw_body, str):
            raw_body = raw_body.encode()
        elif isinstance(raw_body, (bytes, bytearray)):
            raw_body = bytes(raw_body)
        else:
            raw_body = None
        method = str(payload.get("method") or "").upper()
        if not method:
            method = "POST" if document is not None or raw_body is not None else "GET"
        if method not in NET_METHODS:
            raise PermissionError("net method is not allowed")
        timeout = _net_number(payload.get("timeout"), 30.0, 0.0, 300.0)
        limit = int(_net_number(payload.get("max_bytes"), 8 * 1024 * 1024, 1.0, 64 * 1024 * 1024))
        binary = bool(payload.get("binary"))
        if document is not None:
            raw_body = json.dumps(document).encode()
            headers = {"Content-Type": "application/json", **(headers or {})}
        request_headers = {"User-Agent": f"hotaru/{module_id}", **(headers or {})}
        try:
            request = urllib.request.Request(url, data=raw_body, headers=request_headers, method=method)

            host = self

            class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req: Any, fp: Any, code: Any, msg: Any, headers: Any, newurl: Any) -> Any:
                    host._check_net_target(newurl)
                    return super().redirect_request(req, fp, code, msg, headers, newurl)

            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), *_routed_handlers(self.net_policy, hops), _CheckedRedirect())
            response: Any = None
            try:
                response = opener.open(request, timeout=timeout or None)
            except urllib.error.HTTPError as exc:
                response = exc
            try:
                raw = cast(bytes, response.read(limit + 1))
                status = int(getattr(response, "status", None) or getattr(response, "code", 0))
                final = getattr(response, "url", None) or url
                response_headers = {key.lower(): value for key, value in cast("dict[str, Any]", response.headers or {}).items()}
            finally:
                response.close()
        except PermissionError:
            raise
        except Exception as exc:
            reason = getattr(exc, "reason", None)
            if isinstance(reason, PermissionError):
                raise PermissionError(str(reason)) from None
            raise OSError(f"net fetch failed: {type(exc).__name__}") from exc
        truncated = len(raw) > limit
        raw = raw[:limit]
        result: dict[str, Any] = {"status": status, "headers": response_headers, "url": final, "method": method,
                                  "size": len(raw), "truncated": truncated}
        if binary:
            result["encoding"] = "base64"
            result["body"] = base64.b64encode(raw).decode()
        else:
            result["body"] = raw.decode("utf-8", "replace")
        return result

    def _state_op(self, module_id: str, payload: dict[str, Any], meta: dict[str, Any]) -> Any:
        state = self.runtime.state
        if state is None:
            raise PermissionError("state store is not ready")
        op = payload.get("op", "get")
        if op == "keys":
            return list(state.namespace(module_id).keys())
        key = payload.get("key")
        if not isinstance(key, str) or not key or "\x00" in key or len(key) > 1024:
            raise PermissionError("state op requires a valid key")
        if op in {"set", "delete"} and key in {"sourcepath", "caps-consent", "moduleversion", "lasterror"}:
            raise PermissionError("module lifecycle state is protected")
        namespace = state.namespace(module_id)
        if op == "get":
            return namespace.get(key)
        if op == "set":
            value = payload.get("value")
            encoded = json.dumps(value, ensure_ascii=False, default=str)
            if len(encoded.encode("utf-8")) > 10 * 1024 * 1024:
                raise PermissionError("state value exceeds 10MiB")
            namespace.set(key, value)
            return {"ok": True}
        if op == "delete":
            return {"deleted": namespace.delete(key)}
        raise PermissionError(f"unknown state op: {op}")

    def _module_brief(self, module_id: str) -> dict[str, Any]:
        runtime = self.runtime
        modules = runtime.modules
        state = runtime.state
        active = modules.get(module_id) if modules is not None else None
        loaded = active.loaded if active is not None else None
        manifest = loaded.manifest if loaded is not None else None
        namespace = state.namespace(module_id) if state is not None else None
        return {
            "module_id": module_id,
            "active": active is not None,
            "version": manifest.version if manifest else (namespace.get("moduleversion") if namespace else None),
            "digest": loaded.digest if loaded is not None else None,
            "commands": list(manifest.commands) if manifest else [],
            "capabilities": list(manifest.capabilities) if manifest else [],
            "description": manifest.description if manifest else "",
            "path": str(loaded.path) if loaded is not None else (namespace.get("sourcepath") if namespace else None),
            "lasterror": namespace.get("lasterror") if namespace else None,
        }

    async def _modules_op(self, module_id: str, payload: dict[str, Any], meta: dict[str, Any], *, request_id: int | None = None) -> Any:
        runtime = self.runtime
        op = payload.get("op")
        if not isinstance(op, str):
            raise PermissionError("modules op is required")
        modules = runtime.modules
        if modules is None:
            raise PermissionError("module manager is not ready")
        if op == "list":
            if runtime.state is not None:
                module_ids: set[str] = set(runtime.state.module_ids())
            else:
                module_ids = set()
            module_ids |= {item.loaded.manifest.module_id for item in modules.items()}
            return [self._module_brief(module_id) for module_id in sorted(module_ids)]
        if op == "info":
            target = payload.get("module_id")
            if not isinstance(target, str) or not target:
                raise PermissionError("modules info requires a module_id")
            return self._module_brief(target.casefold())
        if op == "hashes":
            result: dict[str, str] = {}
            if runtime.state is not None:
                ids: set[str] = set(runtime.state.module_ids())
            else:
                ids = set()
            ids |= {item.loaded.manifest.module_id for item in modules.items()}
            for module_id in sorted(ids):
                brief = self._module_brief(module_id)
                if brief["digest"]:
                    result[module_id] = brief["digest"]
            return result
        if op == "load_many":
            return await self._modules_many(module_id, payload, request_id)
        if op == "load":
            return await self._modules_load(module_id, payload, request_id=request_id)
        if op == "unload":
            return await self._modules_unload(module_id, payload)
        if op == "reload":
            return await self._modules_reload(module_id, payload)
        if op == "reset":
            return await self._modules_reset(module_id, payload)
        raise PermissionError(f"unknown modules op: {op}")

    async def _modules_load(self, caller_id: str, payload: dict[str, Any], *, request_id: int | None = None) -> Any:
        runtime = self.runtime
        url = payload.get("url")
        text = payload.get("text")
        source = payload.get("source")
        if runtime.stager is None or runtime.state is None:
            raise PermissionError("module stager is not ready")
        package = payload.get("package")
        sources = [item for item in (source, text, url, package) if item is not None]
        if len(sources) != 1 or not isinstance(sources[0], str):
            raise PermissionError("modules load requires exactly one source")
        value: str | bytes = sources[0]
        if package is not None:
            from hotaru_sdk.bundle import MAGIC, MAX_ARCHIVE
            if not isinstance(package, str) or len(package) > 4 * ((MAX_ARCHIVE + 2) // 3):
                raise ValueError("Invalid SDK package size")
            value = base64.b64decode(package, validate=True)
            if not value.startswith(MAGIC) or len(value) > MAX_ARCHIVE:
                raise ValueError("Invalid SDK package")
        elif not (value.startswith("https://") or "\n" in value or value.lstrip().startswith(("HOTARU", "{"))):
            raise PermissionError("modules load requires an https url or module source text")
        payload.pop("review_form", None)
        loaded, action = await runtime.load_module(value, caller_id=caller_id, expected_id=payload.get("expected_id"))
        if action == "confirm" and caller_id != "catalyst":
            loaded, action = await self._review_module(caller_id, request_id, payload, loaded)
        if action == "deferred":
            if runtime.sandbox is None or request_id is None or loaded.manifest.module_id != caller_id:
                raise PermissionError("Self-update requires an active sandbox request")
            runtime.sandbox.queue_update(caller_id, request_id, loaded, payload.get("review_form"), payload.get("form_id"))
            action = "updated"
        return {
            "review_handled": "review_form" in payload,
            "module_id": loaded.manifest.module_id,
            "version": loaded.manifest.version,
            "digest": loaded.digest,
            "action": action,
            "capabilities": list(loaded.manifest.capabilities),
            **({"source": loaded.source, "extensions": loaded.manifest.extensions} if action == "confirm" else {}),
        }

    async def _modules_many(self, caller: str, payload: dict[str, Any], rid: int | None) -> dict[str, Any]:
        raw = payload.get("urls")
        if not isinstance(raw, list):
            raise ValueError("Expected module URLs")
        urls = cast(list[str], raw)
        if not 1 <= len(urls) <= 100 or any(type(u) is not str or not u.startswith("https://") or len(u) > 4096 for u in urls):
            raise ValueError("Expected 1–100 HTTPS module URLs")
        if len(set(urls)) != len(urls):
            raise ValueError("Duplicate module URL")
        rt = self.runtime
        gate = asyncio.Semaphore(100)
        async def prepare(url: str) -> Any:
            async with gate:
                return await rt.prepare_module(url)
        batch = list(await asyncio.gather(*(prepare(u) for u in urls), return_exceptions=True))
        ids: set[str] = set()
        for index, item in enumerate(batch):
            if isinstance(item, BaseException):
                raise ValueError(f"Module #{index + 1}: {type(item).__name__}") from item
            mid = item.manifest.module_id
            if mid in ids or mid == caller or rt._is_kernel_module(mid) or mid in rt._unload_tasks and not rt._unload_tasks[mid].done():
                raise ValueError(f"Duplicate, protected or busy module: {mid}")
            if any(mid == review.module_id or mid in review.members for review in rt._module_reviews.values()):
                raise ValueError(f"Module already under review: {mid}")
            ids.add(mid)
        results, action = await self._review_module(caller, rid, payload, batch[0], batch=batch)
        return {"action": action, "results": results}

    async def _activate_many(self, batch: list[Any]) -> list[dict[str, Any]]:
        gate = asyncio.Semaphore(3)
        async def activate(item: Any) -> dict[str, Any]:
            row: dict[str, Any] = {"module_id": item.manifest.module_id, "digest": item.digest, "version": item.manifest.version}
            try:
                async with gate:
                    _, action = await self.runtime._load_candidate(item, approved=True)
                if action not in ("loaded", "updated"):
                    return dict(row, action="error", error=str(action)[:120])
                return dict(row, action=action)
            except Exception as exc:
                return dict(row, action="error", error=type(exc).__name__)
        return list(await asyncio.gather(*(activate(item) for item in batch)))

    async def _review_module(self, caller: str, rid: int | None, payload: dict[str, Any], candidate: Any, *, batch: list[Any] | None = None) -> tuple[Any, str]:
        from hotaru.runtime import ModuleReview
        from hotaru.screens import Screen

        runtime = self.runtime
        screens = runtime.screens
        owner = getattr(runtime.kernel, "owner_id", None)
        module_id = candidate.manifest.module_id
        token = secrets.token_urlsafe(24)
        review = ModuleReview(module_id, asyncio.get_running_loop().create_future())
        if batch:
            review.members = tuple(item.manifest.module_id for item in batch)
            module_id = review.module_id = f"{len(batch)} × Hotaru"
        sandbox = runtime.sandbox
        binding = getattr(sandbox, "_screen_calls", {}).get((caller, rid))
        source = getattr(sandbox, "_respond_sources", {}).get((caller, rid))
        form = None
        separate = False
        runtime._module_reviews[token] = review
        try:
            if not screens or not owner:
                raise PermissionError("Owner review unavailable")
            if payload.get("edit"):
                if binding is not None:
                    sandbox._check_screen_call(caller, rid)
                    form = binding[1].form
                elif payload.get("form_id") is not None:
                    form = screens.load(int(payload["form_id"]))
                if form is not None and (form.module != caller or form.actor != owner):
                    raise PermissionError("Invalid module review form")
            target = getattr(source, "chat_id", None) or payload.get("chat_id") or owner
            if batch:
                lines = [f"<b>{module_id}</b> · {html.escape(caller)}"]
                for item in batch:
                    manifest = item.manifest
                    rights = ", ".join(sorted(manifest.capabilities)) or "—"
                    deps = [row["requirement"] for row in item.bundle.lock["packages"]] if item.bundle else list(manifest.requires)
                    details = [rights, *deps]
                    if manifest.extensions:
                        details.append(str(manifest.extensions))
                    lines.append(f"<b>{html.escape(manifest.module_id)}</b> {html.escape(str(manifest.version))} · {html.escape(' · '.join(details))}")
                groups: list[list[str]] = [[]]
                for line in lines[1:]:
                    if len(line.encode("utf-16-le")) > 6600:
                        raise ValueError("Permission list too long for one module")
                    if len("<br>".join([*groups[-1], line]).encode("utf-16-le")) > 6600:
                        groups.append([])
                    groups[-1].append(line)
                pages: list[Screen] = []
                for index, group in enumerate(groups):
                    count = len(groups)
                    header = lines[0] + (f" · {index+1}/{count}" if count > 1 else "")
                    args = {"review": token, "module": module_id}
                    controls = [[screens.kernel_button(f"{runtime.t('common.confirm')} · {len(batch)}", "caps_confirm", style="success", **args),
                                 screens.kernel_button(runtime.t("common.cancel"), "caps_cancel", style="danger", **args)]]
                    if count > 1:
                        controls.append([screens.kernel_button(label, "caps_page", page=page, **args)
                                         for label, page in (("‹", index-1), ("›", index+1)) if 0 <= page < count])
                    pages.append(Screen("<br>".join([header, *group]), controls))
                review.pages = tuple(pages)
                review.request = (caller, rid) if rid is not None else None
                screen = pages[0]
            else:
                rendered = await runtime._render_caps_screen(
                    module_id, candidate.manifest, candidate.source, target, 0,
                    caller_id=caller, notice=payload.get("notice"),
                )
                if not isinstance(rendered, tuple):
                    raise PermissionError("Owner review unavailable")
                card, buttons = cast(tuple[str, list[list[dict[str, Any]]]], rendered)
                for row in buttons:
                    for button in row:
                        button["a"] = {"review": token, "module": module_id}
                screen = Screen(card, buttons)
            if form is not None:
                review.form = form
                review.generation = (form.gen + 1) & 0xFFFF
                if binding is not None:
                    await binding[1].answer()
                await screens.render(form, screen)
                if form.gen != review.generation or screens.load(form.id) is not form:
                    raise PermissionError("Review form changed")
                if binding is not None:
                    sandbox._screen_calls[(caller, rid)] = (binding[0], binding[1], form.gen)
                    sandbox._check_screen_call(caller, rid)
            else:
                separate = True
                if caller == module_id and getattr(source, "from_id", None) == owner and getattr(source, "out", False):
                    form = await screens.open("catalyst", source, screen)
                    if form is None or form.actor != owner:
                        raise PermissionError("Owner review unavailable")
                    payload["review_form"] = form
                else:
                    form = await screens.send("catalyst", owner, screen, actor=owner)
                review.form, review.generation = form, form.gen
            if binding is not None:
                release = binding[1].release_transport
                if release is not None and not release.done():
                    release.set_result(None)
            try:
                approve = await asyncio.wait_for(review.decision, timeout=240)
            except TimeoutError:
                approve = False
            if screens.load(form.id) is not form or form.gen != review.generation:
                raise PermissionError("Review form expired")
            if binding is not None:
                sandbox._check_screen_call(caller, rid)
            if rid is not None and (caller, rid) not in sandbox._respond_contexts:
                raise PermissionError("Installer is no longer active")
            if not approve:
                if separate:
                    await screens.render(form, Screen(runtime.t("runtime.module_cancelled", module_id=module_id)))
                return ([] if batch else candidate), "cancelled"
            if batch:
                results = await self._activate_many(batch)
                failed = [row["module_id"] for row in results if row["action"] == "error"]
                if separate:
                    summary = f"Hotaru · {len(results) - len(failed)}/{len(results)}"
                    if failed:
                        summary += "<br>✕ " + html.escape(", ".join(failed))
                    await screens.render(form, Screen(summary))
                return results, "partial" if failed else "loaded"
            if caller == module_id:
                if separate:
                    payload["review_form"] = form
                return candidate, "deferred"
            try:
                loaded, action = await runtime._load_candidate(candidate, approved=True)
                if action not in ("loaded", "updated"):
                    raise RuntimeError(action)
            except Exception as exc:
                if separate:
                    await screens.render(form, Screen(runtime.t("runtime.load_error", error=type(exc).__name__, detail=str(exc)[:120])))
                raise
            if separate:
                await screens.render(form, Screen(runtime.t("runtime.loaded", module_id=module_id, version=loaded.manifest.version)))
            return loaded, action
        finally:
            runtime._module_reviews.pop(token, None)
            if candidate.bundle:
                runtime._sdk_requests.pop(candidate.source, None)
            if not review.decision.done():
                review.decision.cancel()

    async def _modules_unload(self, caller_id: str, payload: dict[str, Any]) -> Any:
        runtime = self.runtime
        target = payload.get("module_id")
        if not isinstance(target, str) or not target:
            raise PermissionError("modules unload requires a module_id")
        purge = payload.get("purge", False)
        if not isinstance(purge, bool):
            raise PermissionError("purge must be a boolean")
        target = target.casefold()
        if runtime._is_kernel_module(target):
            raise PermissionError("kernel modules are protected")
        sandbox = runtime.sandbox
        waiters = tuple(sandbox._waiters.get(caller_id, {}).values()) if sandbox is not None and target == caller_id else ()
        if waiters and sandbox is not None:
            async def finish() -> None:
                await asyncio.wait(waiters, timeout=runtime.modules.timeout)
                result = await runtime.unload_module(target, purge=purge)
                if result is not None:
                    raise RuntimeError(result)
            sandbox._spawn_pump_task(finish())
            return {"module_id": target, "action": "unloading", "purged": False}
        result = await runtime.unload_module(target, purge=purge)
        if result is not None:
            raise PermissionError(result)
        return {"module_id": target.casefold(), "action": "unloaded", "purged": purge}

    async def _modules_reset(self, caller_id: str, payload: dict[str, Any]) -> Any:
        runtime = self.runtime
        target = payload.get("module_id")
        if not isinstance(target, str) or not target:
            raise PermissionError("modules reset requires a module_id")
        if runtime._is_kernel_module(target.casefold()):
            raise PermissionError("kernel module state is protected")
        result = await runtime.reset_module_database(target)
        if "not found" in result:
            raise PermissionError(result)
        return {"module_id": target.casefold(), "action": "reset", "detail": result}

    async def _modules_reload(self, caller_id: str, payload: dict[str, Any]) -> Any:
        runtime = self.runtime
        target = payload.get("module_id")
        if not isinstance(target, str) or not target:
            raise PermissionError("modules reload requires a module_id")
        module_id = target.casefold()
        if runtime._is_kernel_module(module_id):
            raise PermissionError("kernel modules are protected")
        if runtime.modules.get(module_id) is None:
            raise PermissionError(f"module not found: {module_id}")
        result = await runtime._command_rl(SimpleNamespace(args=(module_id, "force")))
        if result != runtime.t("runtime.reloaded", module_id=module_id):
            raise RuntimeError(str(result))
        return {"module_id": module_id, "action": "reloaded", "detail": result}

    async def _assets_op(self, module_id: str, payload: dict[str, Any], meta: dict[str, Any]) -> Any:
        if payload_hits_blocked(payload):
            raise PermissionError("assets payload targets a denied peer")
        op = payload.get("op")
        sandbox = self.runtime.sandbox
        if sandbox is None:
            raise PermissionError("module workspace is not ready")
        workspace = Path(sandbox.workspace(module_id))
        sandbox_root = str(workspace)
        
        if op == "upload":
            file_path = str(payload.get("file", ""))
            filename = str(payload.get("filename") or "")
            path = os.path.realpath(os.path.join(sandbox_root, file_path))
            if os.path.commonpath((sandbox_root, path)) != sandbox_root or not os.path.isfile(path):
                raise PermissionError("invalid file path")
            app = self.runtime.app
            if app is None:
                raise PermissionError("userbot transport is not ready")
            from relay.files import put
            fd = _workspace_open(Path(sandbox_root), path, os.O_RDONLY)
            with os.fdopen(fd, "rb") as handle:
                return await put(app, handle, file_name=filename or Path(path).name)

        if op == "download":
            raw_message_value = payload.get("message")
            if raw_message_value is not None and not isinstance(raw_message_value, dict):
                raise PermissionError("invalid message object")
            msg_dict = cast('dict[str, Any]', raw_message_value) if isinstance(raw_message_value, dict) else {}
            destination = payload.get("destination")
            if destination:
                dest_path = os.path.realpath(os.path.join(sandbox_root, str(destination)))
                if os.path.commonpath((sandbox_root, dest_path)) != sandbox_root:
                    raise PermissionError("invalid destination path")
            else:
                dest_path = sandbox_root + "/"
            app = self.runtime.app
            if app is None:
                raise PermissionError("userbot transport is not ready")
            chat_id = msg_dict.get("chat_id")
            msg_id = msg_dict.get("id") or msg_dict.get("message_id")
            if chat_id is None or msg_id is None:
                raise PermissionError("invalid message object")
            from relay.files import take
            if dest_path.endswith(os.sep) or os.path.isdir(dest_path):
                dest_path = os.path.join(dest_path, secrets.token_hex(12) + ".bin")
            info = workspace.stat()
            fd = _workspace_open(workspace, dest_path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, owner=(info.st_uid, info.st_gid))
            with os.fdopen(fd, "w+b") as handle:
                await take(app, (chat_id, msg_id), handle, rich_attachment=msg_dict.get("rich_attachment"))
            return os.path.relpath(dest_path, sandbox_root)
