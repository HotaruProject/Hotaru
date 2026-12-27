from __future__ import annotations

import asyncio
import base64
import codecs
import ipaddress
import json
import os
import re
import signal
import socket
import ssl
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, cast
from uuid import uuid4

import aiohttp

if TYPE_CHECKING:
    from aiohttp.abc import ResolveResult
from aiohttp.abc import AbstractResolver

from .denylist import BLOCKED_HOSTS
from .media_tools import MEDIA_BIN, media_tools
from .netproxy import NetPolicy, ProxySpec


class PublicResolver(AbstractResolver):
    def __init__(self, policy: NetPolicy | None = None) -> None:
        self.policy = policy or NetPolicy()

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[ResolveResult]:
        rows = await asyncio.get_running_loop().run_in_executor(None, self.policy.public_addresses, host, port)
        return [{"hostname": host, "host": row, "port": port, "family": socket.AF_INET6 if ipaddress.ip_address(row.split("%", 1)[0]).version == 6 else socket.AF_INET, "proto": socket.IPPROTO_TCP, "flags": 0} for row in rows]

    async def close(self) -> None:
        return None


class RoutedConnector(aiohttp.TCPConnector):
    def __init__(self, policy: NetPolicy, hops: tuple[ProxySpec, ...]) -> None:
        init = cast("Callable[..., None]", getattr(super(), "__init__"))
        init(resolver=PublicResolver(policy), use_dns_cache=False)
        self.policy = policy
        self.hops = hops

    async def _wrap_create_connection(self, *args: Any, addr_infos: Any, req: Any, timeout: Any, client_error: type[Exception] = aiohttp.ClientConnectorError, **kwargs: Any) -> Any:
        if not self.hops:
            connect = cast("Callable[..., Awaitable[tuple[asyncio.Transport, Any]]]", getattr(super(), "_wrap_create_connection"))
            return await connect(*args, addr_infos=addr_infos, req=req, timeout=timeout, client_error=client_error, **kwargs)
        host = str(req.url.raw_host or "")
        port = int(req.url.port or (443 if req.url.scheme in {"https", "wss"} else 80))
        connect_timeout = getattr(timeout, "sock_connect", None) or 30.0
        try:
            sock = await asyncio.get_running_loop().run_in_executor(None, self.policy.open, self.hops, host, port, float(connect_timeout))
        except PermissionError:
            raise
        except OSError as exc:
            raise client_error(req.connection_key, exc) from exc
        sock.settimeout(None)
        sock.setblocking(False)
        return await asyncio.get_running_loop().create_connection(*args, **kwargs, sock=sock)


def route_bot_api(app: Any, proxy: str | None) -> None:
    bot = getattr(app, "bot", None)
    if not proxy or bot is None or not hasattr(bot, "sess"):
        return
    from .netproxy import TELEGRAM_PROXY_SCHEMES, parse_proxy
    policy = NetPolicy(parse_proxy(proxy, TELEGRAM_PROXY_SCHEMES))

    async def boot() -> None:
        if bot.sess and not bot.sess.closed:
            return
        timeout = aiohttp.ClientTimeout(total=float(getattr(bot, "timeout", 25)) + 10)
        bot.sess = aiohttp.ClientSession(timeout=timeout, connector=RoutedConnector(policy, policy.route()), trust_env=False)

    bot.boot = boot


class Job:
    inline_tail = 262144
    stream_schemes = frozenset({"ws", "wss", "tcp", "tls", "udp"})

    @staticmethod
    def _jail_preexec(workspace: str, net_blocked: bool) -> None:
        return Job.jail_preexec(workspace, net_blocked)

    @staticmethod
    def jail_preexec(workspace: str, net_blocked: bool, cwd: str | None = None) -> None:
        if os.name == "nt":
            return
        import ctypes
        import os as _os
        import resource as _resource
        import tempfile

        libc = ctypes.CDLL(None, use_errno=True)
        CLONE_NEWNS = 0x00020000
        CLONE_NEWIPC = 0x08000000
        CLONE_NEWNET = 0x40000000
        MS_BIND = 4096
        MS_REC = 16384
        MS_RDONLY = 1
        MS_NOSUID = 2
        MS_NODEV = 4
        MS_REMOUNT = 32
        MS_PRIVATE = 262144
        MNT_DETACH = 2
        SANDBOX_BASE = "/run/hotaru-sandbox"
        SANDBOX_UID = 65534
        SANDBOX_GID = 65534

        def mount(src: bytes | str | None, dst: bytes | str, fstype: bytes | str | None, flags: int, data: bytes | str | None = None) -> None:
            if libc.mount(src, dst, fstype, flags, data) != 0:
                raise OSError(ctypes.get_errno(), f"jail mount failed: {src!r} -> {dst!r}")

        def bind_ro(src: str, dst: str, allow_dev: bool = False) -> None:
            dst_abs = os.path.join(newroot, dst.lstrip("/"))
            if os.path.isdir(src):
                os.makedirs(dst_abs, exist_ok=True)
            else:
                os.makedirs(os.path.dirname(dst_abs), exist_ok=True)
                with open(dst_abs, "wb"):
                    pass
            harden = 0 if allow_dev else MS_NODEV
            mount(src.encode(), dst_abs.encode(), None, MS_BIND | MS_REC)
            mount(src.encode(), dst_abs.encode(), None, MS_BIND | MS_REC | MS_REMOUNT | MS_RDONLY | MS_NOSUID | harden)

        def bind_rw(src: str, dst: str) -> None:
            dst_abs = os.path.join(newroot, dst.lstrip("/"))
            os.makedirs(dst_abs, exist_ok=True)
            mount(src.encode(), dst_abs.encode(), None, MS_BIND | MS_REC)
            mount(src.encode(), dst_abs.encode(), None, MS_BIND | MS_REC | MS_REMOUNT | MS_NOSUID)

        flags = CLONE_NEWNS | CLONE_NEWIPC
        if net_blocked:
            flags |= CLONE_NEWNET
        try:
            _os.setsid()
        except Exception:
            pass
        if libc.unshare(flags) != 0:
            raise OSError(ctypes.get_errno(), "jail namespace isolation is unavailable")
        mount(b"none", b"/", None, MS_REC | MS_PRIVATE)
        os.makedirs(SANDBOX_BASE, exist_ok=True)
        newroot = tempfile.mkdtemp(prefix="jail.", dir=SANDBOX_BASE)
        mount(b"tmpfs", newroot.encode(), b"tmpfs", MS_NOSUID, b"mode=0755")
        bind_ro("/usr/bin", "/usr/bin")
        for target, path in media_tools().items():
            if target.startswith(MEDIA_BIN + "/"):
                bind_ro(path, target)
        bind_ro("/usr/lib", "/usr/lib")
        if os.path.isdir("/usr/lib64"):
            bind_ro("/usr/lib64", "/usr/lib64")
        for link_name in ("/lib", "/lib64"):
            if os.path.islink(link_name):
                target = os.readlink(link_name)
                dst = os.path.join(newroot, link_name.lstrip("/"))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                os.symlink(target, dst)
            elif os.path.isdir(link_name):
                bind_ro(link_name, link_name)
        bind_ro("/bin", "/bin")
        bind_ro("/etc/ssl", "/etc/ssl")
        bind_ro("/etc/resolv.conf", "/etc/resolv.conf")
        if _os.path.exists("/etc/nsswitch.conf"):
            bind_ro("/etc/nsswitch.conf", "/etc/nsswitch.conf")
        if _os.path.isdir("/usr/share"):
            bind_ro("/usr/share", "/usr/share")
        if _os.path.exists("/etc/gitconfig"):
            bind_ro("/etc/gitconfig", "/etc/gitconfig")
        hosts_path = _os.path.join(newroot, "etc", "hosts")
        _os.makedirs(_os.path.dirname(hosts_path), exist_ok=True)
        orig_hosts = ""
        if _os.path.exists("/etc/hosts"):
            try:
                with open("/etc/hosts", "r") as f:
                    orig_hosts = f.read()
            except OSError:
                pass
        blocked_entries = "\n".join(
            f"127.0.0.1 {h}\n::1 {h}\n0.0.0.0 {h}"
            for h in BLOCKED_HOSTS + tuple(f"www.{h}" for h in BLOCKED_HOSTS)
        )
        with open(hosts_path, "w") as f:
            f.write(orig_hosts + "\n" + blocked_entries + "\n")
        try:
            _os.chmod(hosts_path, 0o644)
        except OSError:
            pass
        for dev in ("/dev/null", "/dev/zero", "/dev/urandom"):
            bind_ro(dev, dev, allow_dev=True)
        tmp_dir = os.path.join(newroot, "tmp")
        os.makedirs(tmp_dir, exist_ok=True)
        mount(b"tmpfs", tmp_dir.encode(), b"tmpfs", MS_NOSUID | MS_NODEV, b"mode=1777,size=64m")
        ws_abs = os.path.realpath(workspace)
        ws_rel = ws_abs.strip("/")
        bind_rw(ws_abs, "/" + ws_rel)
        _os.chown(os.path.join(newroot, ws_rel), SANDBOX_UID, SANDBOX_GID)
        os.makedirs(os.path.join(newroot, "old_root"), exist_ok=True)
        os.chdir(newroot)
        if libc.pivot_root(b".", b"./old_root") != 0:
            raise OSError(ctypes.get_errno(), "jail pivot_root failed")
        os.chdir("/")
        if libc.umount2(b"/old_root", MNT_DETACH) != 0:
            raise OSError(ctypes.get_errno(), "jail old root detach failed")
        try:
            _os.rmdir("/old_root")
        except OSError:
            pass
        _os.chdir(cwd or ws_abs)
        _os.umask(0o077)
        try:
            _resource.setrlimit(_resource.RLIMIT_CORE, (0, 0))
        except Exception:
            pass
        _os.setgroups([])
        _os.setgid(SANDBOX_GID)
        _os.setuid(SANDBOX_UID)

    def __init__(self, kind: str, data: dict[str, Any], check_url: Callable[[str], Any], workspace: Path, net_blocked: bool = False, fs_jail: bool = False, *, policy: NetPolicy | None = None, hops: tuple[ProxySpec, ...] = ()) -> None:
        self.kind = kind
        self.data = data
        self.check_url = check_url
        self.workspace = workspace
        self.net_blocked = net_blocked
        self.fs_jail = fs_jail
        self.policy = policy or NetPolicy()
        self.hops = hops
        self.token = uuid4().hex
        self.events: asyncio.Queue[dict[str, str]] = asyncio.Queue(64)
        self.out: asyncio.Queue[tuple[Any, bool]] = asyncio.Queue(64)
        self.result: dict[str, Any] | None = None
        self.error: str | None = None
        self.done = False
        self.task = asyncio.create_task(self.run())

    async def run(self) -> None:
        try:
            if self.kind != "net":
                self.result = await self.shell()
            elif urllib.parse.urlparse(str(self.data.get("url", ""))).scheme in self.stream_schemes:
                self.result = await self.stream()
            else:
                self.result = await self.net()
        except asyncio.CancelledError:
            self.error = "CancelledError"
        except Exception as exc:
            self.error = type(exc).__name__
        finally:
            self.done = True
            self.emit("close", "")

    def send(self, data: Any, binary: bool = False) -> None:
        if self.done:
            raise ValueError("request is closed")
        if self.kind != "net" and data is None:
            payload = None
        elif binary:
            payload = base64.b64decode(data) if isinstance(data, str) else bytes(data)
        else:
            payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, default=str)
        if self.out.full():
            raise ValueError("send queue is full")
        self.out.put_nowait((payload, binary))

    def emit(self, event: str, data: str, binary: bool = False) -> None:
        while self.events.full():
            self.events.get_nowait()
        self.events.put_nowait({"event": event, "data": data, "binary": "1" if binary else ""})

    async def stream(self) -> dict[str, Any]:
        self.check_url(str(self.data["url"]))
        headers = {str(key): str(value) for key, value in self.data.get("headers", {}).items()} if isinstance(self.data.get("headers"), dict) else {}
        limit = self.data.get("max_bytes")
        limit = int(limit) if isinstance(limit, (int, float)) and int(limit) > 0 else 8 * 1024 * 1024
        if urllib.parse.urlparse(str(self.data["url"])).scheme in {"ws", "wss"}:
            return await self.websocket(str(self.data["url"]), headers, limit)
        return await self.stream_socket(str(self.data["url"]), limit)

    async def websocket(self, url: str, headers: dict[str, str], limit: int) -> dict[str, Any]:
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=None)
        connector = RoutedConnector(self.policy, self.hops)
        async with aiohttp.ClientSession(timeout=timeout, connector=connector, trust_env=False) as session:
            async with session.ws_connect(url, headers=headers, max_msg_size=limit, heartbeat=30) as socket:
                self.emit("open", "")
                writer = asyncio.create_task(self.pump(socket))
                try:
                    async for message in socket:
                        if message.type == aiohttp.WSMsgType.TEXT:
                            self.emit("message", message.data)
                        elif message.type == aiohttp.WSMsgType.BINARY:
                            self.emit("message", base64.b64encode(message.data).decode(), binary=True)
                        elif message.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR}:
                            break
                finally:
                    writer.cancel()
                    await asyncio.gather(writer, return_exceptions=True)
        return {"closed": True}

    async def stream_socket(self, url: str, limit: int) -> dict[str, Any]:
        parsed = urllib.parse.urlparse(url)
        host = urllib.parse.unquote(parsed.hostname or "")
        port = parsed.port or 0
        loop = asyncio.get_running_loop()
        datagram = parsed.scheme == "udp"
        if datagram:
            if self.hops:
                raise PermissionError("udp streams cannot be routed through a proxy")
            address = (await loop.run_in_executor(None, self.policy.public_addresses, host, port))[0]
            transport, _ = await loop.create_datagram_endpoint(lambda: _Datagram(self, limit), remote_addr=(address, port))
            self.emit("open", "")
            try:
                while True:
                    payload, binary = await self.out.get()
                    transport.sendto(payload if binary else payload.encode())
            finally:
                transport.close()
            return {"closed": True}
        secure = parsed.scheme == "tls"
        sock = await loop.run_in_executor(None, self.policy.open, self.hops, host, port, 30.0)
        sock.settimeout(None)
        reader, writer = await asyncio.open_connection(sock=sock, ssl=ssl.create_default_context() if secure else None, server_hostname=host if secure else None)
        self.emit("open", "")
        try:
            writer_task = asyncio.create_task(self.pump_bytes(writer))
            try:
                while True:
                    chunk = await reader.read(limit if limit < 65536 else 65536)
                    if not chunk:
                        break
                    self.emit_bytes(chunk)
            finally:
                writer_task.cancel()
                await asyncio.gather(writer_task, return_exceptions=True)
        finally:
            writer.close()
            await asyncio.gather(writer.wait_closed(), return_exceptions=True)
        return {"closed": True}

    def emit_bytes(self, chunk: bytes) -> None:
        try:
            self.emit("message", chunk.decode())
        except UnicodeDecodeError:
            self.emit("message", base64.b64encode(chunk).decode(), binary=True)

    async def pump(self, socket: Any) -> None:
        while True:
            payload, binary = await self.out.get()
            await (socket.send_bytes(payload) if binary else socket.send_str(payload))

    async def pump_bytes(self, writer: asyncio.StreamWriter) -> None:
        while True:
            payload, binary = await self.out.get()
            writer.write(payload if binary else payload.encode())
            await writer.drain()

    async def net(self) -> dict[str, Any]:
        data = self.data
        url = str(data["url"])
        self.check_url(url)
        method = data.get("method", "POST" if data.get("data") is not None else "GET")
        if not isinstance(method, str) or method.upper() not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}:
            raise ValueError("unsupported HTTP method")
        method = method.upper()
        requested = data.get("timeout")
        timeout = aiohttp.ClientTimeout(total=max(1.0, float(requested))) if requested is not None else aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=120)
        limit = data.get("max_bytes")
        limit = int(limit) if isinstance(limit, (int, float)) and int(limit) > 0 else 8 * 1024 * 1024
        result: dict[str, Any] = {"status": 0, "body": ""}
        connector = RoutedConnector(self.policy, self.hops)
        async with aiohttp.ClientSession(timeout=timeout, connector=connector, trust_env=False) as session:
            async with session.request(method, url,
                                       headers=data.get("headers"), json=data.get("data"), allow_redirects=False) as response:
                parser = Stream(self.events) if data.get("stream") and 200 <= response.status < 300 else None
                body = bytearray()
                size = 0
                async for chunk in response.content.iter_chunked(8192):
                    size += len(chunk)
                    if size > limit:
                        raise ValueError(f"response exceeds {limit} bytes")
                    if parser:
                        await parser.feed(chunk)
                    else:
                        body.extend(chunk)
                if parser:
                    await parser.feed(b"", final=True)
                result = {"status": response.status, "body": body.decode("utf-8", "replace"), "method": method,
                          "headers": {key.lower(): value for key, value in response.headers.items()}}
        return result

    async def shell(self) -> dict[str, Any]:
        data = self.data
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.workspace = self.workspace.resolve()
        requested_cwd = Path(data.get("cwd") or self.workspace).expanduser()
        cwd = str((self.workspace / requested_cwd).resolve())
        if not Path(cwd).is_relative_to(self.workspace):
            raise PermissionError("shell cwd escapes the module workspace")
        result: dict[str, Any] = {"stdout": "", "stderr": "", "cwd": cwd, "truncated": False, "returncode": None}
        self.result = result
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.workspace), "LANG": "C.UTF-8"}
        if os.name == "nt":
            env.update({key: os.environ[key] for key in ("SystemRoot", "COMSPEC", "PATHEXT") if key in os.environ})
        if os.name != "nt":
            env["PATH"] = MEDIA_BIN + os.pathsep + env["PATH"]
        supplied_env: object = data.get("env", {})
        if not isinstance(supplied_env, dict):
            raise ValueError("shell env requires a mapping")
        for key, value in cast(dict[object, object], supplied_env).items():
            if not isinstance(key, str) or not isinstance(value, str) or not key or "=" in key or "\0" in key or "\0" in value:
                raise ValueError("shell env requires string keys and values")
            env[key] = value
        preexec = None
        if os.name != "nt":
            preexec = lambda: Job.jail_preexec(str(self.workspace), self.net_blocked, cwd)
        spawn = asyncio.create_task(asyncio.create_subprocess_shell(str(data["command"]), cwd=cwd, env=env,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    preexec_fn=preexec, start_new_session=os.name != "nt"))
        try:
            proc = await asyncio.shield(spawn)
        except asyncio.CancelledError:
            proc = await spawn
            self.kill(proc)
            await proc.communicate()
            raise

        async def read(pipe: asyncio.StreamReader | None, name: str) -> None:
            if pipe is None:
                return
            path = self.workspace / f".job-{self.token}.{name}"
            handle = path.open("wb")
            raw = bytearray()
            try:
                while True:
                    chunk = await pipe.read(8192)
                    if not chunk:
                        break
                    handle.write(chunk)
                    self.emit(name, base64.b64encode(chunk).decode(), binary=True)
                    raw.extend(chunk)
                    if len(raw) > self.inline_tail:
                        del raw[:-self.inline_tail]
                        result["truncated"] = True
                    result[name] = raw.decode("utf-8", "replace")
            finally:
                handle.close()
                if result["truncated"]:
                    result[f"{name}_file"] = str(path)
                else:
                    path.unlink(missing_ok=True)

        async def write() -> None:
            if proc.stdin is None:
                return
            try:
                initial = data.get("stdin", "")
                proc.stdin.write(initial if isinstance(initial, bytes) else str(initial).encode())
                await proc.stdin.drain()
                if data.get("stream"):
                    while True:
                        payload, binary = await self.out.get()
                        if payload is None:
                            break
                        proc.stdin.write(payload if binary else payload.encode())
                        await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                proc.stdin.close()

        tasks = [asyncio.create_task(read(proc.stdout, "stdout")), asyncio.create_task(read(proc.stderr, "stderr")), asyncio.create_task(write())]
        completion = asyncio.gather(proc.wait(), *tasks[:2])
        try:
            requested = data.get("timeout")
            await asyncio.wait_for(completion, max(1.0, float(requested)) if requested is not None else None)
            result["returncode"] = proc.returncode
            return result
        finally:
            self.kill(proc)
            await proc.wait()
            for task in tasks:
                task.cancel()
            await asyncio.gather(completion, *tasks, return_exceptions=True)

    @staticmethod
    def kill(proc: asyncio.subprocess.Process) -> None:
        try:
            if os.name == "nt":
                if proc.returncode is None:
                    proc.kill()
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


class _Datagram(asyncio.DatagramProtocol):
    def __init__(self, job: Job, limit: int) -> None:
        self.job = job
        self.limit = limit

    def datagram_received(self, data: bytes, addr: Any) -> None:
        self.job.emit_bytes(data[: self.limit])


class Stream:
    def __init__(self, queue: asyncio.Queue[dict[str, str]]) -> None:
        self.queue = queue
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.buffer = ""
        self.lines: list[str] = []
        self.event = "message"
        self.size = 0

    async def feed(self, chunk: bytes, final: bool = False) -> None:
        self.buffer += self.decoder.decode(chunk, final=final)
        while True:
            match = re.search(r"\r\n|\r|\n", self.buffer)
            if match is None or not final and match[0] == "\r" and match.end() == len(self.buffer):
                break
            line, self.buffer = self.buffer[:match.start()], self.buffer[match.end():]
            await self.line(line)
        if len(self.buffer) + self.size > 1048576:
            raise ValueError("SSE event limit")
        if final:
            if self.buffer:
                await self.line(self.buffer)
                self.buffer = ""
            await self.line("")

    async def line(self, line: str) -> None:
        if not line:
            if self.lines:
                await self.queue.put({"event": self.event, "data": "\n".join(self.lines)})
            self.lines = []
            self.event = "message"
            self.size = 0
        elif line.startswith("data:"):
            self.lines.append(line[5:].lstrip(" ") if line[5:6] == " " else line[5:])
            self.size += len(line)
        elif line.startswith("event:"):
            self.event = line[6:][1:] if line[6:7] == " " else line[6:]
        if self.size > 1048576:
            raise ValueError("SSE event limit")
