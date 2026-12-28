from __future__ import annotations

import __future__
import asyncio
import base64
import itertools
import json
import logging
import os
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Sequence, cast

from . import toolkit as _toolkit
from . import context as _context
from . import translation as _translation
from . import denylist as _denylist
from relay.firewall import module_scope, trusted_scope
from relay.media_tools import MEDIA_BIN, media_tools
from hotaru.observatory import scrub_text

_CONTEXT_SOURCE = Path(_context.__file__).read_text(encoding="utf-8")
_TRANSLATION_SOURCE = Path(_translation.__file__).read_text(encoding="utf-8")
_DENYLIST_SOURCE = Path(_denylist.__file__).read_text(encoding="utf-8")

_TOOLKIT_SOURCE = Path(_toolkit.__file__).read_text(encoding="utf-8")

_PROTO_BYTES_KEY = "$bytes"

log = logging.getLogger(__name__)


def _proto_default(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        return {_PROTO_BYTES_KEY: base64.b64encode(bytes(value)).decode("ascii")}
    raise TypeError(f"object of type {type(value).__name__} is not JSON serializable")


def _proto_object_hook(data: dict[str, Any]) -> Any:
    if set(data.keys()) == {_PROTO_BYTES_KEY}:
        encoded = data[_PROTO_BYTES_KEY]
        if isinstance(encoded, str):
            try:
                return base64.b64decode(encoded.encode("ascii"))
            except ValueError:
                return data
    return data


def _proto_dumps(payload: Any) -> str:
    return json.dumps(payload, default=_proto_default)


def _proto_loads(text: str) -> Any:
    return json.loads(text, object_hook=_proto_object_hook)

SANDBOX_BASE_ROOT = "/run/hotaru-sandbox"
SANDBOX_UID = 65534
SANDBOX_GID = 65534


def userns_supported() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    probe = "import ctypes,os;os._exit(0 if ctypes.CDLL(None,use_errno=True).unshare(0x10000000)==0 else 1)"
    try:
        done = subprocess.run([os.path.realpath(sys.executable), "-c", probe], capture_output=True, timeout=15)
    except Exception:
        return False
    return done.returncode == 0

WORKER_SOURCE = r'''
import asyncio
import __future__
import base64
import io
import itertools
import json
import os
try:
    import resource
except ImportError:
    resource = None
import queue
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
import re as _re

_HOST_OUT = sys.stdout
_HOST_LOCK = threading.Lock()
_HEARTBEAT_SECONDS = 2.0
_LOCAL = threading.local()
_reply_wait = {}
_reply_ids = itertools.count(1)
_busy_lock = threading.Lock()
_busy_count = 0


def _host_raw(text):
    with _HOST_LOCK:
        _HOST_OUT.write(text)
        _HOST_OUT.flush()


def _host_emit(payload):
    _host_raw(_proto_dumps(payload) + "\n")


def _busy(delta):
    global _busy_count
    with _busy_lock:
        _busy_count += delta


def _fail(exc):
    import traceback
    frames = [line for line in traceback.format_tb(exc.__traceback__) if 'File "<string>"' not in line]
    return {
        "ok": False,
        "error": "%s: %s" % (type(exc).__name__, exc),
        "trace": "".join(frames)[-2000:],
    }


def _ask(payload, timeout=None):
    cid = next(_reply_ids)
    payload["cid"] = cid
    payload["rid"] = getattr(_LOCAL, "rid", 0)
    waiter = _reply_wait[cid] = queue.Queue(maxsize=1)
    try:
        _host_emit(payload)
        return waiter.get(timeout=timeout)
    finally:
        _reply_wait.pop(cid, None)


def _heartbeat_loop():
    while True:
        time.sleep(_HEARTBEAT_SECONDS)
        if _busy_count <= 0:
            continue
        try:
            _host_emit({"_hb": 1})
        except Exception:
            return


_CPU_LIMIT_SECONDS = 45.0
_CLK_TCK = float(os.sysconf("SC_CLK_TCK") or 100)
_active_cpu = {}
_warned_cpu = {}
_cpu_lock = threading.Lock()


def _thread_cpu(tid):
    try:
        with open("/proc/self/task/%d/stat" % tid, "rb") as handle:
            data = handle.read()
        fields = data[data.rindex(b")") + 2:].split()
        return (int(fields[11]) + int(fields[12])) / _CLK_TCK
    except Exception:
        return 0.0


def _cpu_watch_loop():
    while True:
        time.sleep(1.0)
        _cpu_scan_once()


def _cpu_scan_once():
    for rid, (tid, base) in list(_active_cpu.items()):
        burned = _thread_cpu(tid) - base
        if burned < _CPU_LIMIT_SECONDS or rid in _warned_cpu:
            continue
        _warned_cpu[rid] = True
        try:
            _host_emit({"log": "request %s has burned %.0fs of CPU and is still running" % (rid, burned), "stream": "stderr"})
        except Exception:
            pass
    for rid in list(_warned_cpu):
        if rid not in _active_cpu:
            _warned_cpu.pop(rid, None)


_PROTO_BYTES_KEY = "$bytes"

def _proto_default(value):
    if isinstance(value, (bytes, bytearray)):
        return {_PROTO_BYTES_KEY: base64.b64encode(bytes(value)).decode("ascii")}
    raise TypeError("object of type " + type(value).__name__ + " is not JSON serializable")


def _proto_object_hook(data):
    if isinstance(data, dict) and set(data) == {_PROTO_BYTES_KEY}:
        encoded = data[_PROTO_BYTES_KEY]
        if isinstance(encoded, str):
            try:
                return base64.b64decode(encoded.encode("ascii"))
            except ValueError:
                return data
    return data


def _proto_dumps(payload):
    return json.dumps(payload, default=_proto_default)


def _proto_loads(text):
    return json.loads(text, object_hook=_proto_object_hook)


def rich_html(html):
    return {"html": _re.sub(r"\n(?![^<]*>)", "<br>", html)}

SECCOMP_CFG = {"allow": set(), "errno": set(), "kill": set()}
CLONE_NR = 56
CLONE_NS_MASK = 0x7E020000
CLONE_THREAD_MASK = 0x10800
CLONE3_NR = 435
ARCH_X86_64 = 0xC000003E
RET_ALLOW = 0x7FFF0000
RET_ERRNO = 0x00050001
RET_ERRNO_NOSYS = 0x00050026
RET_KILL = 0x80000000


def install_seccomp():
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    libc.prctl.restype = ctypes.c_int
    if libc.prctl(38, 1, 0, 0, 0) != 0:
        raise OSError("seccomp requires no_new_privs")
    libc.prctl(4, 0, 0, 0, 0)
    allowed = sorted(SECCOMP_CFG["allow"])
    errno_set = sorted(SECCOMP_CFG["errno"])
    insns = []

    def emit(code, jt=0, jf=0, k=0):
        insns.append([code, jt, jf, k])
        return len(insns) - 1

    emit(0x20, k=4)
    emit(0x15, 1, 2, ARCH_X86_64)
    emit(0x06, k=RET_KILL)
    emit(0x20, k=0)
    allow_start = len(insns)
    for nr in allowed:
        emit(0x15, 0, 0, nr)
    allow_fallthrough = emit(0x05)
    allow_ret = emit(0x06, k=RET_ALLOW)
    for idx in range(allow_start, allow_fallthrough):
        insns[idx][1] = allow_ret - idx - 1
    errno_start = len(insns)
    insns[allow_fallthrough][3] = errno_start - allow_fallthrough - 1
    for nr in errno_set:
        emit(0x15, 0, 0, nr)
    errno_fallthrough = emit(0x05)
    errno_ret = emit(0x06, k=RET_ERRNO)
    for idx in range(errno_start, errno_fallthrough):
        insns[idx][1] = errno_ret - idx - 1
    clone3_check = emit(0x15, 0, 0, CLONE3_NR)
    clone3_enosys = emit(0x06, k=RET_ERRNO_NOSYS)
    clone_check = emit(0x15, 0, 0, CLONE_NR)
    clone_load = emit(0x20, k=0x10)
    emit(0x54, 0, 0, CLONE_THREAD_MASK)
    clone_thread_ok = emit(0x15, 0, 0, CLONE_THREAD_MASK)
    clone_allow = emit(0x06, k=RET_ALLOW)
    emit(0x06, k=RET_ERRNO)
    default_kill = emit(0x06, k=RET_KILL)
    insns[errno_fallthrough][3] = clone3_check - errno_fallthrough - 1
    insns[clone3_check][1] = clone3_enosys - clone3_check - 1
    insns[clone3_check][2] = clone_check - clone3_check - 1
    insns[clone_check][1] = clone_load - clone_check - 1
    insns[clone_check][2] = default_kill - clone_check - 1
    insns[clone_thread_ok][1] = clone_allow - clone_thread_ok - 1
    insns[clone_thread_ok][2] = clone_allow - clone_thread_ok

    class SockFilter(ctypes.Structure):
        _fields_ = [("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte), ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint)]

    class SockFprog(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.POINTER(SockFilter))]

    filters = (SockFilter * len(insns))(*[SockFilter(*insn) for insn in insns])
    program = SockFprog(len=len(insns), filter=filters)
    if libc.prctl(22, 2, ctypes.cast(ctypes.byref(program), ctypes.c_void_p).value or 0, 0, 0) != 0:
        raise OSError("seccomp filter installation failed")


def install_firewall(protected, namespaces=False, deps_root="", workspace=""):
    workspace = str(Path(workspace).resolve()) if workspace else ""
    roots = [str(Path(item).resolve()) for item in protected]
    if workspace:
        roots = [root for root in roots if root != workspace]
    native_root = str((Path(os.__file__).resolve().parent / "lib-dynload").resolve()) + os.sep
    module_deps = str(Path(deps_root).resolve()) + os.sep if deps_root else ""

    def deny_process(*args, **kwargs):
        raise PermissionError("module process escape is denied")

    for module_name, attribute in (("subprocess", "_fork_exec"), ("_posixsubprocess", "fork_exec")):
        module = sys.modules.get(module_name)
        if module is not None and hasattr(module, attribute):
            setattr(module, attribute, deny_process)

    def audit(event, args):
        if not namespaces and event == "os.chdir":
            raise PermissionError("portable sandbox working directory is fixed")
        if event.startswith("ctypes."):
            raise PermissionError("module native code access is denied")
        if event == "import" and args and str(args[0]).split(".", 1)[0].casefold() in {"goygram", "hotaru", "relay"}:
            raise PermissionError("module cannot import Hotaru/GoyGram internals; use capability proxies")
        if not namespaces and event == "import" and len(args) > 1 and args[1]:
            resolved = str(Path(os.fsdecode(args[1])).resolve())
            pure_python_dep = bool(module_deps) and resolved.startswith(module_deps) and not resolved.endswith((".so", ".pyd", ".dylib"))
            if not resolved.startswith(native_root) and not pure_python_dep:
                raise PermissionError("portable sandbox only permits standard-library native extensions")
        if event in {"open", "os.open"} and args and isinstance(args[0], (str, bytes)):
            if not namespaces and args[1] is None and not os.path.isabs(args[0]):
                raise PermissionError("portable sandbox requires absolute paths for descriptor opens")
            value = str(Path(os.fsdecode(args[0])).resolve())
            mode = args[1] if len(args) > 1 else None
            flags = args[2] if len(args) > 2 else 0
            reading_dep = bool(module_deps) and value.startswith(module_deps) and not (isinstance(mode, str) and any(char in mode for char in "wax+")) and not (isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            own_workspace = bool(workspace) and (value == workspace or value.startswith(workspace + os.sep))
            if value.endswith((".vault", ".session", ".secret")) or any((value == root or value.startswith(root + os.sep)) and not ((reading_dep or own_workspace) and (module_deps.startswith(root + os.sep) or workspace == root or workspace.startswith(root + os.sep))) for root in roots):
                raise PermissionError("module access to Telegram session storage is denied")
        if event in {"os.remove", "os.rmdir", "os.truncate", "shutil.rmtree", "os.rename", "os.link", "os.symlink"}:
            count = 2 if event in {"os.rename", "os.link", "os.symlink"} else 1
            for path in args[:count]:
                if not isinstance(path, (str, bytes)):
                    continue
                if not namespaces and not os.path.isabs(path) and any(isinstance(fd, int) and fd != -1 for fd in args[count:]):
                    raise PermissionError("portable sandbox requires absolute paths for descriptor operations")
                value = str(Path(os.fsdecode(path)).resolve())
                own_workspace = bool(workspace) and (value == workspace or value.startswith(workspace + os.sep))
                if value.endswith((".vault", ".session", ".secret")) or any((value == root or value.startswith(root + os.sep) or root.startswith(value.rstrip(os.sep) + os.sep)) and not (own_workspace and (workspace == root or workspace.startswith(root + os.sep))) for root in roots):
                    raise PermissionError("module access to Telegram session storage is denied")
        if event in {"subprocess.Popen", "os.system", "os.posix_spawn", "os.exec", "os.fork", "os.forkpty", "multiprocessing.Process"}:
            raise PermissionError("module process escape is denied")

    sys.addaudithook(audit)


def apply_policy(net_blocked):
    if net_blocked:
        real_socket = socket.socket

        class NetBlocked(real_socket):
            def __init__(self, *a, **k):
                raise OSError("network is blocked in sandbox")

        def _real_socketpair(family=None, type=socket.SOCK_STREAM, proto=0):
            import _socket as raw_socket
            if family is None:
                family = getattr(socket, "AF_UNIX", socket.AF_INET)
            a, b = raw_socket.socketpair(family, type, proto)
            return real_socket(family, type, proto, a.detach()), real_socket(family, type, proto, b.detach())

        socket.socket = NetBlocked
        socket.socketpair = _real_socketpair
        socket.create_connection = lambda *a, **k: (_ for _ in ()).throw(OSError("network is blocked"))
        socket.getaddrinfo = lambda *a, **k: (_ for _ in ()).throw(OSError("network is blocked"))
    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except Exception:
        pass


def _cap_call(name, payload, timeout=None):
    resp = _ask({"cap": name, "payload": payload}, timeout=timeout)
    if not resp.get("ok"):
        error = {"PermissionError": PermissionError, "OSError": OSError, "TimeoutError": TimeoutError, "ConnectionError": ConnectionError, "ValueError": ValueError, "TypeError": TypeError}.get(resp.get("error_type", "PermissionError"), RuntimeError)
        raise error(resp.get("error", "capability failed"))
    return resp.get("result")


class _WorkerLogs:
    def debug(self, *msg):
        return _cap_call("logs", {"op": "write", "level": "debug", "msg": " ".join(str(m) for m in msg)})
    def info(self, *msg):
        return _cap_call("logs", {"op": "write", "level": "info", "msg": " ".join(str(m) for m in msg)})
    def warn(self, *msg):
        return _cap_call("logs", {"op": "write", "level": "warn", "msg": " ".join(str(m) for m in msg)})
    def error(self, *msg):
        return _cap_call("logs", {"op": "write", "level": "error", "msg": " ".join(str(m) for m in msg)})
    def crit(self, *msg):
        return _cap_call("logs", {"op": "write", "level": "crit", "msg": " ".join(str(m) for m in msg)})
    def exc(self, err, *msg):
        text = " ".join(str(m) for m in msg) if msg else type(err).__name__
        return _cap_call("logs", {"op": "write", "level": "error", "msg": text, "name": type(err).__name__, "detail": str(err)[:500]})


def _mt_call(method, **kwargs):
    return _cap_call("mt", {"method": method, "kwargs": kwargs})


def _op_call(method, **kwargs):
    resp = _ask({"op_call": {"method": method, "kwargs": kwargs}})
    if not resp.get("ok"):
        error = {"PermissionError": PermissionError, "OSError": OSError, "TimeoutError": TimeoutError, "ConnectionError": ConnectionError, "ValueError": ValueError, "TypeError": TypeError}.get(resp.get("error_type", "PermissionError"), RuntimeError)
        raise error(resp.get("error", "operation failed"))
    return resp.get("result")


def _net_call(url, data=None, timeout=10.0, **options):
    payload = {key: value for key, value in options.items() if value is not None}
    payload.update(url=url, data=data, timeout=timeout)
    return _cap_call("net", payload)


def _respond_call(payload):
    resp = _ask({"respond": payload})
    if not resp.get("ok"):
        raise PermissionError(resp.get("error", "respond failed"))
    return resp.get("result")


class _StateProxy:
    def get(self, key, default=None):
        try:
            value = _cap_call("state", {"op": "get", "key": key})
        except PermissionError:
            return default
        return default if value is None else value

    def set(self, key, value):
        return _cap_call("state", {"op": "set", "key": key, "value": value})

    def delete(self, key):
        return _cap_call("state", {"op": "delete", "key": key})

    def keys(self):
        return _cap_call("state", {"op": "keys"})

    def pointer(self, key, default=None):
        return _StatePointer(self, key, default)

class _StatePointer:
    def __init__(self, namespace, key, default):
        self.namespace = namespace
        self.key = key
        self.default = default

    @property
    def value(self):
        return self.namespace.get(self.key, self.default)

    def set(self, val):
        self.namespace.set(self.key, val)

    @value.setter
    def value(self, val):
        self.set(val)


_sandbox_callbacks = {}


def _cb_respond_call(data):
    msg = _ask({"cb_respond": data})
    result = msg.get("cb_respond_result") or {}
    if not result.get("ok"):
        raise PermissionError(result.get("error", "cb_respond failed"))
    return result.get("result")


class Memory(int):
    @property
    def bytes(self):
        return int(self)

    @property
    def kb(self):
        return round(self / 1024, 2)

    @property
    def mb(self):
        return round(self / (1024 * 1024), 2)

    @property
    def gb(self):
        return round(self / (1024 * 1024 * 1024), 2)

    def format(self):
        if self >= 1024 * 1024 * 1024:
            return f"{self.gb:.2f} GB"
        if self >= 1024 * 1024:
            return f"{self.mb:.1f} MB"
        if self >= 1024:
            return f"{self.kb:.1f} KB"
        return f"{self} B"

    def __call__(self):
        return self


class Prefix(str):
    def __call__(self):
        return str(self)


class ContextOperations:
    def get_memory(self):
        try:
            val = _cap_call("$sys", {"op": "memory"}, timeout=0.5)
            if isinstance(val, (int, float)):
                return Memory(int(val))
        except Exception:
            pass
        data = getattr(self, "_msg", getattr(self, "_data", {}))
        return Memory(int(data.get("memory") or 0))

    def get_ram(self):
        return self.get_memory()

    @property
    def memory(self):
        return self.get_memory()

    @property
    def ram(self):
        return self.get_memory()

    def get_prefix(self):
        data = getattr(self, "_msg", getattr(self, "_data", {}))
        return Prefix(str(data.get("prefix") or "."))

    @property
    def prefix(self):
        return self.get_prefix()


class SandboxCallbackProxy(ContextOperations):
    def form_allowed(self, key):
        return bool(_respond_call({"form": key, "op": "allowed"}))
    def __init__(self, cb_data):
        self._data = cb_data

    @property
    def forum(self):
        return _ForumProxy()

    async def respond(self, text="", alert=False):
        return _cb_respond_call({"action": "respond", "text": str(text), "alert": bool(alert)})

    async def edit(self, text, **kwargs):
        return _cb_respond_call({"action": "edit", "text": str(text), **{k: v for k, v in kwargs.items() if isinstance(v, (str, int, float, bool, list, dict, type(None)))}})

    async def delete(self):
        return _cb_respond_call({"action": "delete"})

    @property
    def chat_id(self):
        return self._data.get("chat_id")

    @property
    def message_id(self):
        return self._data.get("message_id")

    @property
    def from_id(self):
        return self._data.get("from_id")

    @property
    def inline_message_id(self):
        return self._data.get("inline_message_id")


class SandboxAttachment:
    __slots__ = ("kind", "file_name", "mime_type", "size")

    def __init__(self, data):
        data = data or {}
        self.kind = data.get("kind")
        self.file_name = data.get("file_name")
        self.mime_type = data.get("mime_type")
        self.size = data.get("size")

    @property
    def name(self):
        return self.file_name

    def __repr__(self):
        return f"SandboxAttachment(kind={self.kind!r}, file_name={self.file_name!r})"


_template_providers = {}
_template_resolving = set()


class ExtensionProxy:
    def __init__(self, names):
        self.names = frozenset(names)

    def has(self, name):
        return name in self.names

    async def call(self, name, method, value):
        if not self.has(name):
            raise ValueError("Extension unavailable")
        return _cap_call("$extension", {"name": name, "method": method, "value": value})

    async def emit(self, name, event, data):
        return _cap_call("events", {"op": "emit", "name": name, "event": event, "data": data})

    async def receive(self, name, event):
        return _cap_call("events", {"op": "receive", "name": name, "event": event})

    async def peek(self, name, event):
        return _cap_call("events", {"op": "peek", "name": name, "event": event})

    async def ack(self, name, event, ident):
        return _cap_call("events", {"op": "ack", "name": name, "event": event, "id": ident})


class SandboxContext(ContextOperations):
    def __init__(self, tools, payload):
        payload = payload or {}
        self.chat_id = payload.get("chat_id")
        self.message_id = payload.get("message_id")
        self.args = list(payload.get("args") or [])
        self.topic_id = payload.get("topic_id")
        self.state = _StateProxy()
        self.ext = ExtensionProxy(payload.get("extensions", ()))
        self.tools = SimpleNamespace(**{k: v for k, v in (tools or {}).items()})
        self._msg = payload

    @property
    def version(self):
        return self._msg["version"]

    @property
    def uptime(self):
        return max(0, int(time.monotonic() - self._msg["started_at"]))

    def render_template(self, key, **values):
        entry = self._msg.get("templates", {}).get(key)
        if entry is None:
            raise ValueError(f"{key}: no template_fields declared")
        if any("/" in name for name in self.tools.template_names(entry["value"], legacy_braces=entry["legacy_braces"])):
            raise ValueError("Shared fields require await ctx.render_template_async(key, **values)")
        return self.tools.template_render(entry["value"], entry["fields"], values, legacy_braces=entry["legacy_braces"])

    async def render_template_async(self, key, **values):
        entry = self._msg.get("templates", {}).get(key)
        if entry is None:
            raise ValueError(f"{key}: no template_fields declared")
        local = {}
        names = self.tools.template_names(entry["value"], legacy_braces=entry["legacy_braces"])
        fields = dict(entry["fields"], **{name: {} for name in names if "/" in name})
        for name in self.tools.template_names(entry["value"], fields, legacy_braces=entry["legacy_braces"]):
            handler = _template_providers.get(name)
            if handler is not None:
                if name in _template_resolving:
                    raise ValueError("Template provider cycle")
                _template_resolving.add(name)
                try:
                    local[name] = await asyncio.wait_for(handler(self), timeout=2.0)
                finally:
                    _template_resolving.discard(name)
        return _cap_call("$template", {"key": key, "values": values, "local": local})

    @property
    def config(self):
        return dict(self._msg.get("config", {}))

    @property
    def i18n(self):
        return SimpleNamespace(language=self._msg.get("language", "en"), t=self.t)

    def t(self, key, /, default=None, **params):
        value = self._msg.get("translations") or {}
        for part in str(key).split("."):
            if not isinstance(value, dict) or part not in value:
                value = default if isinstance(default, str) else str(key)
                break
            value = value[part]
        if not isinstance(value, str):
            value = default if isinstance(default, str) else str(key)
        try:
            return value.format(**params)
        except (KeyError, IndexError, ValueError):
            return default if isinstance(default, str) else str(key)

    @property
    def message(self):
        return SimpleNamespace(
            chat_id=self.chat_id,
            id=self.message_id,
            is_me=self._msg.get("out", False),
            out=self._msg.get("out", False),
            from_id=self._msg.get("from_id"),
        )

    @property
    def has_media(self) -> bool:
        return self.attachment is not None

    @property
    def attachment(self):
        data = self._msg.get("attachment")
        return SandboxAttachment(data) if data else None

    @property
    def reply_attachment(self):
        data = self._msg.get("reply_attachment")
        return SandboxAttachment(data) if data else None

    def args_list(self):
        return list(self.args)

    async def reply(self, message=None):
        target = self._msg if message is None else message
        if target is None:
            return None
        reply_to = target.get("reply_to")
        if not isinstance(reply_to, dict):
            return None
        fetched = _cap_call("fetch", {"op": "reply", "peer": self.chat_id, "reply_to": reply_to})
        return fetched if isinstance(fetched, dict) else None

    async def reply_text(self, message=None):
        reply = await self.reply(message)
        if reply is None:
            return None
        text = reply.get("message") or reply.get("text") or reply.get("caption")
        return str(text) if text is not None else None

    async def msg(self, chat_id, message_id):
        fetched = _cap_call("fetch", {"op": "message", "peer": chat_id, "id": int(message_id)})
        return fetched if isinstance(fetched, dict) else None

    async def resolve(self, value):
        fetched = _cap_call("fetch", {"op": "entity", "value": value})
        return fetched if isinstance(fetched, dict) else None

    @staticmethod
    def escape(value):
        import html as _html
        return _html.escape(str(value), quote=False)

    async def _ctx_prepare(self, text, parse_mode, buttons):
        return _respond_call({"prepare": {"text": text, "parse_mode": parse_mode, "buttons": buttons}})

    async def respond(self, content=None, **kwargs):
        if any(key in kwargs for key in ("peer", "chat_id", "message_id", "target")):
            return await self._ctx_operation("respond", content, **kwargs)
        return _respond_call({"content": content, "kwargs": kwargs})

    async def send(self, text, **kwargs):
        kwargs.setdefault("output", "reply")
        return await self.respond(text, **kwargs)

    async def edit(self, text, **kwargs):
        if any(key in kwargs for key in ("peer", "chat_id", "message_id", "target")):
            return await self._ctx_operation("edit", text, **kwargs)
        return await self.respond(text, output="edit", **kwargs)

    async def smart_respond(self, content=None, **kwargs):
        return await self.respond(content, **kwargs)

    async def reply_html(self, text, **kwargs):
        kwargs.setdefault("output", "reply")
        return await self.respond(text, **kwargs)

    async def edit_html(self, text, **kwargs):
        kwargs.setdefault("output", "edit")
        return await self.respond(text, **kwargs)

    async def respond_file(self, media, caption=None, **kwargs):
        kwargs.setdefault("output", "auto")
        kwargs.setdefault("caption", caption)
        return await self.send_file(media, kwargs.pop("caption", None), **kwargs)

    async def respond_media(self, media, **kwargs):
        kwargs.setdefault("output", "auto")
        return await self.send_file(media, **kwargs)

    async def respond_rich(self, rich_message, **kwargs):
        return await self.respond(rich_message, rich=True, **kwargs)

    async def send_rich(self, html, **kwargs):
        return await self._ctx_operation("send_rich", html, **kwargs)

    async def inline_form(self, text, buttons=None, form_handle=False, **kwargs):
        return _respond_call({"content": text, "form_handle": bool(form_handle), "kwargs": {"buttons": buttons, "output": "inline", **kwargs}})

    async def edit_form(self, key, text, buttons=None):
        return _respond_call({"form": key, "op": "edit", "content": text, "buttons": buttons})

    def form_allowed(self, key):
        return bool(_respond_call({"form": key, "op": "allowed"}))

    @property
    def rich(self):
        return _RichProxy()

    @property
    def ui(self):
        return _UiProxy(self.t)

    @property
    def screens(self):
        return _ScreensProxy(self.t)

    async def _ctx_media_rpc(self, method, **kwargs):
        return _respond_call({"media_rpc": {"method": method, "kwargs": kwargs}})

    async def send_file(self, media, caption=None, **kwargs):
        output = kwargs.pop("output", "send")
        explicit = any(key in kwargs for key in ("peer", "chat_id", "message_id", "target"))
        if output in {"auto", "edit"} and not explicit and self._msg.get("out"):
            return await self._ctx_operation("edit_media", media, caption=caption, **kwargs)
        operation = "reply_file" if output in {"auto", "reply"} and not explicit else "send_file"
        return await self._ctx_operation(operation, media, caption, **kwargs)

    async def send_media(self, media, caption=None, **kwargs):
        return await self.send_file(media, caption, **kwargs)

    async def upload_file(self, source, **kwargs):
        return _cap_call("assets", {"op": "upload", "file": source, "filename": kwargs.get("file_name")})

    async def read_attachment_text(self, *, reply=False, max_bytes=1048576):
        return _cap_call("fetch", {"op": "attachment_text", "reply": reply, "max_bytes": max_bytes})

    async def download_file(self, source, destination=None, **kwargs):
        return _cap_call("assets", {"op": "download", "message": source, "destination": destination})

    def file_media(self, up, *, mime="application/octet-stream", file_name=None, force_file=True):
        name = file_name or (up.get("name") if isinstance(up, dict) else None) or "file"
        if isinstance(up, dict) and up.get("big"):
            file = {"_": "inputFileBig", "id": up["id"], "parts": up["parts"], "name": up["name"]}
        else:
            file = {"_": "inputFile", "id": up["id"], "parts": up["parts"], "name": up["name"], "md5_checksum": up.get("md5", "")}
        return {"_": "inputMediaUploadedDocument", "file": file, "mime_type": mime, "attributes": [{"_": "documentAttributeFilename", "file_name": name}], "force_file": force_file}

    async def cap(self, capability, payload=None):
        return _cap_call(capability, payload or {})

    async def _mt_call(self, method, **kwargs):
        return _mt_call(method, **kwargs)

    async def _ctx_call(self, method, **kwargs):
        return _op_call(method, **kwargs)

    @property
    def tg(self):
        return _TgProxy()

    @property
    def html(self):
        return _HtmlHelper()

    @property
    def inline(self):
        return _InlineProxy()

    async def load_module(self, source, **kwargs):
        return await self.modules.load(source, **kwargs)

    async def unload_module(self, module_id, *, purge=False):
        return await self.modules.unload(module_id, purge=purge)

    @property
    def modules(self):
        return _ModulesProxy()

    @property
    def assets(self):
        return _AssetsProxy()

    @property
    def forum(self):
        return _ForumProxy()


class _ForumProxy:
    async def group(self):
        return _cap_call("forum", {"op": "group"})

    async def ensure_group(self):
        return _cap_call("forum", {"op": "ensure_group"})

    async def ensure_topic(self, title, icon_emoji_id=None):
        return _cap_call("forum", {"op": "ensure_topic", "title": title, "icon_emoji_id": icon_emoji_id})

    async def create_topic(self, title, icon_emoji_id=None):
        return _cap_call("forum", {"op": "create_topic", "title": title, "icon_emoji_id": icon_emoji_id})

    async def edit_topic(self, topic_id, title=None, icon_emoji_id=None, closed=None, hidden=None):
        return _cap_call("forum", {"op": "edit_topic", "topic_id": topic_id, "title": title, "icon_emoji_id": icon_emoji_id, "closed": closed, "hidden": hidden})

    async def delete_topic(self, topic_id):
        return _cap_call("forum", {"op": "delete_topic", "topic_id": topic_id})

    async def send(self, topic_id, text, *, rich=None, reply_to=None):
        return _cap_call("forum", {"op": "send", "topic_id": topic_id, "text": text, "rich": rich, "reply_to": reply_to})

    async def send_message(self, topic_id, text, *, rich=None, reply_to=None):
        return await self.send(topic_id, text, rich=rich, reply_to=reply_to)

    async def send_file(self, topic_id, path, caption="", *, file_name=None):
        return _cap_call("forum", {"op": "send_file", "topic_id": topic_id, "path": path, "caption": caption, "file_name": file_name})

    async def edit(self, message_id, text, *, rich=None):
        return _cap_call("forum", {"op": "edit", "message_id": message_id, "text": text, "rich": rich})

    async def edit_message(self, message_id, text, *, rich=None):
        return await self.edit(message_id, text, rich=rich)

    async def edit_file(self, message_id, path, caption="", *, file_name=None):
        return _cap_call("forum", {"op": "edit_file", "message_id": message_id, "path": path, "caption": caption, "file_name": file_name})

    async def delete(self, message_id, *, revoke=True):
        return _cap_call("forum", {"op": "delete", "message_id": message_id, "revoke": revoke})

    async def delete_message(self, message_id, *, revoke=True):
        return await self.delete(message_id, revoke=revoke)

    async def delete_messages(self, message_ids, *, revoke=True):
        return _cap_call("forum", {"op": "delete_messages", "message_ids": message_ids, "revoke": revoke})

    async def topic_id_of(self, message_id):
        return _cap_call("forum", {"op": "topic_id_of", "message_id": message_id})

    async def get_topics(self, limit=100):
        return _cap_call("forum", {"op": "get_topics", "limit": limit})

    async def get_all_topics(self, limit=100):
        return await self.get_topics(limit=limit)

    async def get_active_topics(self, limit=100):
        topics = await self.get_topics(limit=limit)
        return [t for t in topics if not t.get("closed") and not t.get("hidden")]

    async def is_topic_exists(self, topic_id=None, title=None):
        topics = await self.get_topics(limit=100)
        for t in topics:
            if topic_id is not None and t.get("id") == int(topic_id):
                return True
            if title is not None and str(t.get("title") or "") == str(title):
                return True
        return False


class _AssetsProxy:
    async def upload(self, file, filename=None):
        return _cap_call("assets", {"op": "upload", "file": file, "filename": filename})
        
    async def download(self, message, destination=None):
        return _cap_call("assets", {"op": "download", "message": message, "destination": destination})


class _RichProxy:
    async def send(self, html, **kwargs):
        return _respond_call({"content": html, "kwargs": {"rich": True, **kwargs}})

    async def edit(self, message_id, html, **kwargs):
        return _respond_call({"content": html, "kwargs": {"rich": True, "output": "edit", "message_id": message_id, **kwargs}})

    async def respond(self, html, **kwargs):
        return await self.send(html, **kwargs)


class SandboxNav:
    def __init__(self, data):
        self.args = dict(data.get("args") or {})
        self.value = data.get("value")
        self.text = data.get("value") or ""
        self.actor = data.get("actor")

    def arg(self, name, default=None):
        return self.args.get(name, default)

    def int(self, name, default=0):
        try:
            return int(self.args.get(name, default))
        except (TypeError, ValueError):
            return default

    @property
    def is_input(self):
        return self.value is not None

    async def answer(self, text=None, *, alert=False):
        return _cb_respond_call({"action": "respond", "text": text or "", "alert": alert})

    async def toast(self, text):
        return await self.answer(text)


class _ScreensProxy:
    def __init__(self, t=None):
        self.t = t or (lambda k, d=None: d or k)

    @staticmethod
    def screen(text, rows=None, **options):
        data = {"text": text, "rows": rows or []}
        for key in ("toast", "alert", "rich", "notice"):
            if key in options:
                data[key] = options[key]
        return data

    @staticmethod
    async def show(screen, **options):
        if isinstance(screen, str):
            screen = _ScreensProxy.screen(screen)
        if not isinstance(screen, dict):
            raise TypeError("screen must be a mapping or text")
        return _respond_call({"screen": screen, "screen_options": options})

    @staticmethod
    async def send(screen, **options):
        return await _ScreensProxy.show(screen, **options)

    @staticmethod
    def button(text, action_id, *, style=None, icon=None, **args):
        return _UiProxy.button(text, action_id, payload=args if args else None, style=style)

    @staticmethod
    def primary(text, callback, **args):
        return _ScreensProxy.button(text, callback, style="primary", **args)

    @staticmethod
    def danger(text, callback, **args):
        return _ScreensProxy.button(text, callback, style="danger", **args)

    @staticmethod
    def success(text, callback, **args):
        return _ScreensProxy.button(text, callback, style="success", **args)

    def close(self, text=None):
        t_fn = getattr(self, "t", None) or (lambda k, d=None: d or k)
        if not text or text in {"Close", "✕ Close"}:
            text = t_fn("common.close", "✕ Close")
        return _UiProxy.button(text, "close", style="danger")

    @staticmethod
    def url(text, link, style=None):
        return {"text": text, "url": str(link), "style": style}

    @staticmethod
    def webapp(text, link, style=None):
        return {"text": text, "web_app": {"url": str(link)}, "style": style}

    def footer(self, back=None, **args):
        row = []
        if back:
            t_fn = getattr(self, "t", None) or (lambda k, d=None: d or k)
            row.append(self.button(t_fn("common.back", "« Back"), back, **args))
        row.append(self.close())
        return [row]

    icons = {}

    @classmethod
    def icon(cls, name):
        return cls.icons.get(name, "")

    @staticmethod
    def badge(text, style=None, *, icon=None):
        return f"<code>{text}</code>"

    @staticmethod
    def tap_copy(text, value, *, icon="copy"):
        return f"<code>{value}</code>"

    @staticmethod
    def details(summary, body, *, open=False):
        return f"\n<blockquote expandable><b>{summary}</b>\n{body}</blockquote>"


class _UiProxy:
    def __init__(self, t):
        self.t = t

    @staticmethod
    def button(text, action_id, payload=None, *, style=None):
        if callable(action_id):
            import hashlib
            qname = getattr(action_id, "__qualname__", getattr(action_id, "__name__", "handler"))
            action_key = hashlib.sha256(qname.encode()).hexdigest()[:16]
            _sandbox_callbacks[action_key] = action_id
            action_id = action_key
        res = {"text": text, "action_id": action_id, "payload": payload}
        if style is not None:
            res["style"] = style
        return res

    @staticmethod
    def primary(text, callback, payload=None):
        return _UiProxy.button(text, callback, payload, style="primary")

    @staticmethod
    def success(text, callback, payload=None):
        return _UiProxy.button(text, callback, payload, style="success")

    @staticmethod
    def danger(text, callback, payload=None):
        return _UiProxy.button(text, callback, payload, style="danger")

    @staticmethod
    def url(text, url):
        return {"text": text, "url": url}

    @staticmethod
    def webapp(text, url):
        return {"text": text, "web_app": {"url": url}}

    def on(self, callback):
        import hashlib
        qname = getattr(callback, "__qualname__", getattr(callback, "__name__", "handler"))
        action_id = hashlib.sha256(qname.encode()).hexdigest()[:16]
        _sandbox_callbacks[action_id] = callback
        return action_id

    def close(self, text=None):
        if not text or text in {"Close", "✕ Close"}:
            text = self.t("common.close", "✕ Close")
        return {"text": text, "action_id": "close", "style": "danger"}

    @staticmethod
    def grid(*buttons, columns=2):
        rows = []
        row = []
        for b in buttons:
            row.append(b)
            if len(row) == columns:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        return rows

    @staticmethod
    def row(*buttons):
        return list(buttons)

    @staticmethod
    def rows(*rows):
        return [list(r) for r in rows]

    @staticmethod
    def back(text, handler, payload=None):
        return _UiProxy.button(text, handler, payload)

    @staticmethod
    def confirm(text, handler, payload=None):
        return _UiProxy.button(text, handler, payload, style="success")

    @staticmethod
    def cancel(text, handler, payload=None):
        return _UiProxy.button(text, handler, payload, style="danger")

    @staticmethod
    def callback(text, handler, payload=None, *, style=None):
        return _UiProxy.button(text, handler, payload, style=style)


class _TgProxy:
    async def call(self, method, kwargs=None):
        return _mt_call(method, **(kwargs or {}))

    async def send(self, method, **kwargs):
        return await self.call(method, kwargs)

    async def get(self, method, **kwargs):
        return await self.call(method, kwargs)

    async def send_message(self, text, **kwargs):
        return await self.call("messages.sendMessage", {"message": text, **kwargs})

    async def send_media(self, media, caption="", **kwargs):
        return await self.call("messages.sendMedia", {"media": media, "message": caption, **kwargs})

    async def send_rich(self, html_text, **kwargs):
        rich = {"_": "inputRichMessageHTML", **rich_html(html_text)} if isinstance(html_text, str) else html_text
        return await self.call("messages.sendMessage", {"rich_message": rich, **kwargs})

    async def edit_message(self, message_id, text, **kwargs):
        return await self.call("messages.editMessage", {"id": message_id, "message": text, **kwargs})

    async def edit_rich(self, message_id, html_text, **kwargs):
        rich = {"_": "inputRichMessageHTML", **rich_html(html_text)} if isinstance(html_text, str) else html_text
        return await self.call("messages.editMessage", {"id": message_id, "rich_message": rich, **kwargs})

    async def delete_message(self, message_id, **kwargs):
        return await self.call("messages.deleteMessages", {"id": [message_id], **kwargs})

    def __getattr__(self, name):
        async def _call(**kwargs):
            return await self.call(name, kwargs)
        return _call


class _HtmlHelper:
    @staticmethod
    def escape(value):
        import html as _html
        return _html.escape(str(value), quote=False)

    @staticmethod
    def bold(value):
        import html as _html
        return f"<b>{_html.escape(str(value), quote=False)}</b>"

    @staticmethod
    def italic(value):
        import html as _html
        return f"<i>{_html.escape(str(value), quote=False)}</i>"

    @staticmethod
    def code(value):
        import html as _html
        return f"<code>{_html.escape(str(value), quote=False)}</code>"

    @staticmethod
    def underline(value):
        import html as _html
        return f"<u>{_html.escape(str(value), quote=False)}</u>"

    @staticmethod
    def quote(value):
        import html as _html
        return f"<blockquote>{_html.escape(str(value), quote=False)}</blockquote>"

    @staticmethod
    def link(label, url):
        import html as _html
        return f'<a href="{_html.escape(str(url), quote=True)}">{_html.escape(str(label), quote=False)}</a>'

    @staticmethod
    def pre(value, language=None):
        import html as _html
        safe = _html.escape(str(value), quote=False)
        if language:
            return f'<pre class="language-{_html.escape(str(language), quote=True)}">{safe}</pre>'
        return f"<pre>{safe}</pre>"


class _InlineProxy:
    async def query(self, text, **kwargs):
        return _cap_call("inline", {"op": "query", "text": text, "kwargs": kwargs})

    async def send(self, peer, text, **kwargs):
        return _cap_call("inline", {"op": "send", "peer": peer, "text": text, "kwargs": kwargs})

    async def form(self, text, buttons=None, **kwargs):
        return _cap_call("inline", {"op": "form", "text": text, "buttons": buttons, "kwargs": kwargs})


class SandboxInlineQuery:
    def __init__(self, payload):
        payload = payload or {}
        self.query = str(payload.get("query", ""))
        self.args = list(payload.get("args") or [])
        self._answered = False

    @property
    def from_id(self):
        return None

    async def respond(self, results=None, **kwargs):
        self._answered = True
        return {"ok": True, "results": results or []}


def _invoke_lifecycle(handler, ctx):
    import inspect
    try:
        params = inspect.signature(handler).parameters
    except (TypeError, ValueError):
        params = {}
    if len(params) == 0:
        return handler()
    return handler(ctx)


class _ModulesProxy:
    async def list(self):
        return _cap_call("modules", {"op": "list"})

    async def info(self, module_id):
        return _cap_call("modules", {"op": "info", "module_id": module_id})

    async def hashes(self):
        return _cap_call("modules", {"op": "hashes"})

    async def load(self, source=None, *, url=None, text=None, package=None, expected_id=None, chat_id=None, message_id=None, edit=False, reply_to=None, notice=None, form_id=None):
        payload = {"op": "load"}
        if package is not None:
            import base64
            payload["package"] = base64.b64encode(package).decode("ascii")
        if expected_id is not None:
            payload["expected_id"] = expected_id
        if url is not None:
            payload["url"] = url
        if text is not None:
            payload["text"] = text
        if source is not None:
            payload["source"] = source
        if chat_id is not None:
            payload["chat_id"] = chat_id
        if message_id is not None:
            payload["message_id"] = message_id
        if edit:
            payload["edit"] = True
        if reply_to is not None:
            payload["reply_to"] = reply_to
        if notice is not None:
            payload["notice"] = notice
        if form_id is not None:
            payload["form_id"] = form_id
        return _cap_call("modules", payload)

    async def load_many(self, urls, *, edit=False, form_id=None):
        return _cap_call("modules", {"op": "load_many", "urls": list(urls), "edit": edit, "form_id": form_id})

    async def unload(self, module_id, purge=False):
        return _cap_call("modules", {"op": "unload", "module_id": module_id, "purge": purge})

    async def reload(self, module_id):
        return _cap_call("modules", {"op": "reload", "module_id": module_id})

    async def reset(self, module_id):
        return _cap_call("modules", {"op": "reset", "module_id": module_id})


def _build_tools(source):
    ns = {}
    exec(compile(source, "hotaru_toolkit", "exec"), ns, ns)
    func_map = ns.get("TOOLKIT_FUNCS") or {}
    return dict(func_map)


class _LogSink(io.TextIOBase):
    def __init__(self, stream_name):
        self.stream_name = stream_name

    def write(self, data):
        if not isinstance(data, str):
            data = str(data)
        buffers = getattr(_LOCAL, "logs", None)
        if buffers is None:
            buffers = _LOCAL.logs = {}
        buf = buffers.get(self.stream_name, "") + data
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            if line.strip():
                try:
                    _host_raw(json.dumps({"log": line[:2000], "stream": self.stream_name}) + "\n")
                except Exception:
                    pass
        buffers[self.stream_name] = buf
        return len(data)

    def flush(self):
        pass

    def isatty(self):
        return False


def install_output_capture():
    _LOCAL.logs = {}
    sys.stdout = _LogSink("stdout")
    sys.stderr = _LogSink("stderr")


def install_secure_random():
    import secrets as _sec
    import random as _rnd
    sysrand = _sec.SystemRandom()
    for name in dir(sysrand):
        if not name.startswith("_") and callable(getattr(sysrand, name)):
            fn = getattr(sysrand, name)
            if not hasattr(_sec, name) or name == "choice":
                setattr(_sec, name, fn)
            setattr(_rnd, name, fn)
    setattr(_sec, "Random", _sec.SystemRandom)
    setattr(_rnd, "Random", _sec.SystemRandom)
    setattr(_sec, "seed", lambda *a, **kw: None)
    setattr(_rnd, "seed", lambda *a, **kw: None)
    for sec_name in ("token_bytes", "token_hex", "token_urlsafe", "randbelow", "randbits", "compare_digest"):
        if hasattr(_sec, sec_name):
            setattr(_rnd, sec_name, getattr(_sec, sec_name))
    sys.modules["random"] = _sec
    sys.modules["secrets"] = _sec
    return _sec


def main():
    cfg = _proto_loads(sys.stdin.readline())
    policy = cfg.get("seccomp") or {}
    SECCOMP_CFG["allow"] = set(policy.get("allow", []))
    SECCOMP_CFG["errno"] = set(policy.get("errno", []))
    SECCOMP_CFG["kill"] = set(policy.get("kill", []))
    import errno as _errno
    try:
        install_seccomp()
    except Exception as _seccomp_exc:
        if cfg.get("seccomp_required", True):
            sys.stderr.write(f"seccomp unavailable: {_seccomp_exc}\n")
            sys.exit(1)
        sys.stderr.write(f"seccomp skipped: {_seccomp_exc}\n")
    else:
        try:
            os.splice(-1, -1, 0)
            sys.stderr.write("seccomp self-test failed: splice succeeded\n")
            sys.exit(1)
        except OSError as _exc:
            if _exc.errno != _errno.EPERM:
                sys.stderr.write(f"seccomp self-test failed: splice errno={_exc.errno}\n")
                sys.exit(1)
    install_firewall(cfg.get("protected", []), cfg.get("namespaces", False), cfg.get("deps_root", ""), cfg.get("workspace", ""))
    apply_policy(cfg.get("net_blocked", True))
    install_output_capture()
    import types as _types
    package = _types.ModuleType("_hotaru_shared")
    package.__path__ = []
    denylist = _types.ModuleType("_hotaru_shared.denylist")
    sys.modules[package.__name__] = package
    sys.modules[denylist.__name__] = denylist
    exec(compile(cfg.get("denylist_source", ""), "hotaru_denylist", "exec"), denylist.__dict__, denylist.__dict__)
    context_ns = {"__name__": "_hotaru_shared.context", "__package__": package.__name__}
    exec(compile(cfg["context_source"], "hotaru_context", "exec"), context_ns, context_ns)
    _ScreensProxy.icons = cfg["screen_icons"]
    SandboxContext.__bases__ = (context_ns["ContextOperations"],)
    translation_ns = {}
    exec(compile(cfg["translation_source"], "hotaru_translation", "exec"), translation_ns, translation_ns)
    SandboxContext._ctx_translate_text = staticmethod(translation_ns["translate"])
    sec_rand = install_secure_random()
    tools = _build_tools(cfg.get("toolkit_source", ""))
    ns = {"__name__": cfg.get("module_id", "sandbox"), "cap": _cap_call, "mt": _mt_call, "net": _net_call, "tools": SimpleNamespace(**tools), "logs": _WorkerLogs(), "random": sec_rand, "secrets": sec_rand}
    functions = cfg.get("kernel_functions", [])
    if functions:
        if cfg.get("deps_root"):
            sys.path.append(cfg["deps_root"])
        ns = {"__name__": cfg["module_id"]}
    try:
        if cfg.get("sdk"):
            root = Path(cfg["deps_root"])
            sys.dont_write_bytecode = True
            sys.path.extend(str(root / part) for part in ("api", "src", "lib", "."))
            from hotaru_sdk import _boot
            ns.update(_boot(cfg["sdk"]["entrypoint"], str(root), cfg["sdk"]["manifest"]))
        else:
            code = compile(cfg["source"], cfg.get("module_id", "sandbox"), "exec", flags=__future__.annotations.compiler_flag, dont_inherit=True)
            exec(code, ns, ns)
        if functions and not all(callable(ns.get(fn)) for fn in functions):
            raise ValueError("Missing kernel function")
        for name, definition in ns.get("HOTARU", {}).get("template_fields", {}).items():
            if "provider" in definition:
                _template_providers[cfg["module_id"] + "/" + name] = ns["template_" + definition["provider"]]
    except BaseException as exc:
        trace = exc.__traceback__
        while trace is not None and trace.tb_next is not None:
            trace = trace.tb_next
        failure = _fail(exc)
        failure["detail"] = str(exc)[:400]
        failure["line"] = trace.tb_lineno if trace is not None else 0
        _host_emit(failure)
        sys.exit(1)
    _host_emit({"ok": True, "commands": list(cfg.get("commands", []))})
    threading.Thread(target=_heartbeat_loop, daemon=True).start()
    threading.Thread(target=_cpu_watch_loop, daemon=True).start()

    def _execute(req):
        if functions:
            try:
                target = req["target"]
                if target not in functions:
                    raise PermissionError("Unknown function")
                result = ns[target](req["payload"])
                if asyncio.iscoroutine(result):
                    result = asyncio.run(result)
                if len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode()) > 32768:
                    raise ValueError("Kernel output too large")
                return {"ok": True, "result": result}
            except BaseException as exc:
                return {"ok": False, "error": type(exc).__name__}
        if "cb" in req:
            cb_data = req["cb"]
            action_id = cb_data.get("action_id")
            cb_handler = _sandbox_callbacks.get(action_id)
            if cb_handler is None:
                if action_id == "close" or str(action_id).startswith("close_"):
                    cb_proxy = SandboxCallbackProxy(cb_data)
                    try:
                        asyncio.run(cb_proxy.delete())
                        out = {"ok": True, "result": None}
                    except BaseException as exc:
                        out = _fail(exc)
                    return out
                import hashlib as _hashlib
                import types as _types
                mod_name = str(cb_data.get("module_id", ""))
                for item_name, item_fn in ns.items():
                    if callable(item_fn):
                        qn = getattr(item_fn, "__qualname__", getattr(item_fn, "__name__", str(item_name)))
                        cands = (
                            _hashlib.sha256((mod_name + ":" + qn).encode()).hexdigest()[:24],
                            _hashlib.sha256((mod_name + ":" + str(item_name)).encode()).hexdigest()[:24],
                            _hashlib.sha256(qn.encode()).hexdigest()[:16],
                            _hashlib.sha256(str(item_name).encode()).hexdigest()[:16],
                            str(item_name),
                        )
                        if action_id in cands:
                            cb_handler = item_fn
                            _sandbox_callbacks[action_id] = item_fn
                            break
                if cb_handler is None:
                    def _find_c(code, parent=None):
                        for c in getattr(code, "co_consts", ()):
                            if isinstance(c, _types.CodeType):
                                qn = getattr(c, "co_qualname", getattr(c, "co_name", ""))
                                cands = (
                                    _hashlib.sha256((mod_name + ":" + qn).encode()).hexdigest()[:24],
                                    _hashlib.sha256((mod_name + ":" + c.co_name).encode()).hexdigest()[:24],
                                    _hashlib.sha256(qn.encode()).hexdigest()[:16],
                                    _hashlib.sha256(c.co_name.encode()).hexdigest()[:16],
                                    c.co_name,
                                )
                                if action_id in cands:
                                    return c, parent or code
                                sub, p = _find_c(c, code)
                                if sub is not None:
                                    return sub, p
                        return None, None
                    found_code, parent_code = None, None
                    for fn in ns.values():
                        if callable(fn) and hasattr(fn, "__code__"):
                            found_code, parent_code = _find_c(fn.__code__)
                            if found_code is not None:
                                break
                    if found_code is not None:
                        ctx = SandboxContext(tools, {**cb_data, "args": ()})
                        payload_val = cb_data.get("payload")
                        def _make_cell(val):
                            return (lambda: val).__closure__[0]
                        memo = {}
                        def _resolve(c, p):
                            if c in memo:
                                return memo[c]
                            cells = []
                            for var in getattr(c, "co_freevars", ()):
                                if var == "ctx":
                                    cells.append(_make_cell(ctx))
                                elif var == "tools":
                                    cells.append(_make_cell(tools))
                                elif isinstance(payload_val, dict) and var in payload_val:
                                    cells.append(_make_cell(payload_val[var]))
                                else:
                                    sibling = None
                                    search_in = [p] if p else []
                                    for sc in search_in:
                                        for inner in getattr(sc, "co_consts", ()):
                                            if isinstance(inner, _types.CodeType) and inner.co_name == var:
                                                sibling = inner
                                                break
                                        if sibling is not None:
                                            break
                                    if sibling is not None:
                                        cells.append(_make_cell(_resolve(sibling, p)))
                                    elif payload_val is not None and not isinstance(payload_val, dict) and var not in ("ctx", "tools"):
                                        cells.append(_make_cell(payload_val))
                                    elif var in ns:
                                        cells.append(_make_cell(ns[var]))
                                    else:
                                        cells.append(_make_cell(None))
                            fn = _types.FunctionType(c, ns, c.co_name, None, tuple(cells))
                            memo[c] = fn
                            return fn
                        try:
                            cb_handler = _resolve(found_code, parent_code)
                            _sandbox_callbacks[action_id] = cb_handler
                        except Exception:
                            pass
            if cb_handler is None:
                out = {"ok": False, "error": "no_callback_handler"}
            else:
                cb_proxy = SandboxCallbackProxy(cb_data)
                try:
                    import inspect as _inspect
                    try:
                        sig = _inspect.signature(cb_handler)
                    except (TypeError, ValueError):
                        sig = None
                    if sig is not None and len(sig.parameters) == 1:
                        result = cb_handler(cb_proxy)
                    else:
                        result = cb_handler(cb_proxy, cb_data.get("payload"))
                    if asyncio.iscoroutine(result):
                        result = asyncio.run(result)
                    out = {"ok": True, "result": result}
                except BaseException as exc:
                    out = _fail(exc)
            return out
        try:
            target = req.get("target") or ("command_" + req["command"])
            handler = ns.get(target)
            if handler is None:
                out = {"ok": False, "error": f"unknown_target:{target}"}
            else:
                payload = req.get("payload") or {}
                args = req.get("args") or []
                ctx = SandboxContext(tools, {**payload, "args": args})
                if str(target).startswith("inline_"):
                    query = SandboxInlineQuery(payload)
                    result = handler(query, tuple(args))
                    if asyncio.iscoroutine(result):
                        result = asyncio.run(result)
                    out = {"ok": True, "result": result}
                else:
                    invocation = SimpleNamespace(
                        name=req.get("command"),
                        args=tuple(args),
                        raw_args=payload.get("raw_args", ""),
                        source=payload.get("source", "command"),
                        message_id=payload.get("message_id"),
                        chat_id=payload.get("chat_id"),
                    )
                    if "screen_nav" in req:
                        result = handler(ctx, SandboxNav(req["screen_nav"]))
                    elif payload.get("source") in ("lifecycle", "template", "task"):
                        result = _invoke_lifecycle(handler, ctx)
                    else:
                        result = handler(ctx, invocation)
                    if asyncio.iscoroutine(result):
                        result = asyncio.run(result)
                    out = {"ok": True, "result": result}
        except BaseException as exc:
            out = _fail(exc)
        return out

    def _task(req):
        _LOCAL.rid = req.get("rid") or 0
        _busy(1)
        tid = threading.get_native_id()
        with _cpu_lock:
            _active_cpu[_LOCAL.rid] = (tid, _thread_cpu(tid))
        try:
            out = _execute(req)
        finally:
            _busy(-1)
            with _cpu_lock:
                _active_cpu.pop(_LOCAL.rid, None)
            try:
                import gc as _gc
                _gc.collect()
                import ctypes as _ctypes
                _ctypes.CDLL(None).malloc_trim(0)
            except Exception:
                pass
        out["rid"] = _LOCAL.rid
        try:
            _host_emit(out)
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=(cfg.get("sdk") or {}).get("concurrency")) as pool:
        while True:
            line = sys.stdin.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            message = _proto_loads(line)
            cid = message.get("cid")
            if cid is not None:
                waiter = _reply_wait.get(cid)
                if waiter is not None:
                    waiter.put(message)
                continue
            pool.submit(_task, message)


main()
'''


def _mt_layer_payload(runtime: Any) -> dict[str, int]:
    mt = getattr(getattr(runtime, "app", None), "mt", None)
    layer = getattr(mt, "layer", None)
    if layer is not None and hasattr(layer, "to_dict"):
        return cast(dict[str, int], layer.to_dict())
    return _context.MTLayerInfo.from_value(layer).to_dict()


SYSCALL_NUMBERS = {
    "read": 0, "write": 1, "open": 2, "close": 3, "stat": 4, "fstat": 5,
    "lstat": 6, "poll": 7, "lseek": 8, "mmap": 9, "mprotect": 10, "munmap": 11,
    "brk": 12, "rt_sigaction": 13, "rt_sigprocmask": 14, "rt_sigreturn": 15,
    "ioctl": 16, "pread64": 17, "pwrite64": 18, "readv": 19, "writev": 20,
    "access": 21, "pipe": 22, "select": 23, "sched_yield": 24, "mremap": 25,
    "msync": 26, "mincore": 27, "madvise": 28, "dup": 32, "dup2": 33,
    "nanosleep": 35, "getpid": 39, "socket": 41, "connect": 42, "accept": 43,
    "sendto": 44, "recvfrom": 45, "sendmsg": 46, "recvmsg": 47, "shutdown": 48,
    "bind": 49, "listen": 50, "getsockname": 51, "getpeername": 52,
    "socketpair": 53, "setsockopt": 54, "getsockopt": 55, "clone": 56, "fork": 57,
    "vfork": 58, "execve": 59, "exit": 60, "wait4": 61, "kill": 62, "uname": 63,
    "fcntl": 72, "flock": 73, "fsync": 74, "fdatasync": 75, "truncate": 76,
    "ftruncate": 77, "getcwd": 79, "chdir": 80, "fchdir": 81, "rename": 82,
    "mkdir": 83, "rmdir": 84, "creat": 85, "link": 86, "unlink": 87,
    "symlink": 88, "readlink": 89, "chmod": 90, "fchmod": 91, "chown": 92,
    "fchown": 93, "lchown": 94, "umask": 95, "gettimeofday": 96,
    "getrlimit": 97, "getrusage": 98, "sysinfo": 99, "times": 100,
    "ptrace": 101, "getuid": 102, "syslog": 103, "getgid": 104, "setuid": 105,
    "setgid": 106, "geteuid": 107, "getegid": 108, "setpriority": 141,
    "getppid": 110, "getpgrp": 111, "setsid": 112, "setreuid": 113,
    "setregid": 114, "setgroups": 116, "setresuid": 117, "setresgid": 119,
    "getsid": 124, "sigaltstack": 131, "utime": 132, "mknod": 133,
    "uselib": 134, "personality": 135, "statfs": 137, "fstatfs": 138,
    "getpriority": 140, "mlock": 149, "munlock": 150, "mlockall": 151,
    "munlockall": 152, "modify_ldt": 154, "pivot_root": 155, "prctl": 157,
    "arch_prctl": 158, "adjtimex": 159, "setrlimit": 160, "chroot": 161,
    "sync": 162, "acct": 163, "settimeofday": 164, "mount": 165,
    "umount2": 166, "swapon": 167, "swapoff": 168, "reboot": 169,
    "sethostname": 170, "setdomainname": 171, "iopl": 172, "ioperm": 173,
    "init_module": 175, "delete_module": 176, "quotactl": 179, "gettid": 186,
    "tkill": 200, "futex": 202, "sched_setaffinity": 203,
    "sched_getaffinity": 204, "set_tid_address": 218, "epoll_create": 213,
    "epoll_ctl": 233, "epoll_wait": 232, "tgkill": 234, "exit_group": 231,
    "fadvise64": 221, "clock_gettime": 228, "clock_getres": 229,
    "clock_nanosleep": 230, "clock_settime": 227, "mbind": 237,
    "set_mempolicy": 238, "mq_open": 240, "mq_unlink": 241,
    "mq_timedsend": 242, "mq_timedreceive": 243, "mq_notify": 244,
    "mq_getsetattr": 245, "kexec_load": 246, "waitid": 247, "add_key": 248,
    "request_key": 249, "keyctl": 250, "ioprio_set": 251, "ioprio_get": 252,
    "inotify_init": 253, "inotify_add_watch": 254, "inotify_rm_watch": 255,
    "migrate_pages": 256, "openat": 257, "mkdirat": 258, "mknodat": 259,
    "fchownat": 260, "futimesat": 261, "newfstatat": 262, "unlinkat": 263,
    "renameat": 264, "linkat": 265, "symlinkat": 266, "readlinkat": 267,
    "fchmodat": 268, "faccessat": 269, "pselect6": 270, "ppoll": 271,
    "unshare": 272, "set_robust_list": 273, "get_robust_list": 274,
    "splice": 275, "tee": 276, "sync_file_range": 277, "vmsplice": 278,
    "move_pages": 279, "utimensat": 280, "epoll_pwait": 281, "signalfd": 282,
    "timerfd_create": 283, "eventfd": 284, "fallocate": 285,
    "timerfd_settime": 286, "timerfd_gettime": 287, "accept4": 288,
    "signalfd4": 289, "eventfd2": 290, "epoll_create1": 291, "dup3": 292,
    "pipe2": 293, "inotify_init1": 294, "preadv": 295, "pwritev": 296,
    "perf_event_open": 298, "recvmmsg": 299, "fanotify_init": 300,
    "fanotify_mark": 301, "prlimit64": 302, "name_to_handle_at": 303,
    "open_by_handle_at": 304, "clock_adjtime": 305, "syncfs": 306,
    "sendmmsg": 307, "setns": 308, "getcpu": 309, "process_vm_readv": 310,
    "process_vm_writev": 311, "kcmp": 312, "finit_module": 313,
    "sched_setattr": 314, "sched_getattr": 315, "renameat2": 316,
    "seccomp": 317, "getrandom": 318, "memfd_create": 319,
    "kexec_file_load": 320, "bpf": 321, "execveat": 322, "userfaultfd": 323,
    "membarrier": 324, "mlock2": 325, "copy_file_range": 326, "preadv2": 327,
    "pwritev2": 328, "pkey_mprotect": 329, "pkey_alloc": 330, "pkey_free": 331,
    "statx": 332, "io_pgetevents": 333, "rseq": 334, "io_uring_setup": 425,
    "io_uring_enter": 426, "io_uring_register": 427, "open_tree": 428,
    "move_mount": 429, "fsopen": 430, "fsconfig": 431, "fsmount": 432,
    "fspick": 433, "pidfd_open": 434, "clone3": 435, "close_range": 436,
    "openat2": 437, "pidfd_getfd": 438, "faccessat2": 439,
    "process_madvise": 440, "epoll_pwait2": 441, "mount_setattr": 442,
    "quotactl_fd": 443, "landlock_create_ruleset": 444, "landlock_add_rule": 445,
    "landlock_restrict_self": 446, "memfd_secret": 447, "process_mrelease": 448,
    "futex_waitv": 449, "cachestat": 451, "fchmodat2": 452,
    "map_shadow_stack": 453, "statmount": 457, "listmount": 458,
    "getdents": 78, "getdents64": 217,
}

_ALLOW_NAMES = {
    "read", "write", "open", "close", "stat", "fstat", "lstat", "poll",
    "lseek", "mmap", "mprotect", "munmap", "brk", "rt_sigaction",
    "rt_sigprocmask", "rt_sigreturn", "ioctl", "pread64", "pwrite64", "readv",
    "writev", "access", "pipe", "select", "sched_yield", "mremap", "msync",
    "mincore", "madvise", "dup", "dup2", "dup3", "pipe2", "nanosleep",
    "getpid", "exit", "exit_group", "wait4", "uname", "fcntl", "flock",
    "fsync", "fdatasync", "truncate", "ftruncate", "getcwd", "chdir",
    "fchdir", "rename", "mkdir", "rmdir", "creat", "unlink", "symlink",
    "link", "mknod", "readlink", "chmod", "fchmod", "chown", "fchown",
    "lchown", "umask", "gettimeofday", "getrlimit", "getrusage", "sysinfo",
    "times", "getuid", "getgid", "geteuid", "getegid", "getppid", "getpgrp",
    "setsid", "getsid", "sigaltstack", "utime", "statfs", "fstatfs",
    "getpriority", "prctl", "arch_prctl", "set_tid_address",
    "set_robust_list", "get_robust_list", "futex", "sched_getaffinity",
    "sched_setaffinity", "gettid", "epoll_create", "epoll_ctl", "epoll_wait",
    "epoll_create1", "epoll_pwait", "epoll_pwait2", "getdents", "getdents64",
    "openat", "newfstatat", "mkdirat", "mknodat", "unlinkat", "renameat",
    "renameat2", "linkat", "symlinkat", "readlinkat", "fchmodat", "faccessat",
    "faccessat2", "fchownat", "pselect6", "ppoll", "preadv", "pwritev",
    "preadv2", "pwritev2", "prlimit64", "clock_gettime", "clock_getres",
    "clock_nanosleep", "utimensat", "futimesat", "fallocate", "fadvise64",
    "statx", "close_range", "getrandom", "memfd_create", "rseq",
    "membarrier", "mlock", "munlock", "mlockall", "munlockall", "mlock2",
    "tkill", "tgkill", "copy_file_range", "eventfd2", "sync", "syncfs",
    "signalfd4", "inotify_init1", "socket", "socketpair",
}

_ERRNO_NAMES = {
    "connect", "accept", "accept4", "sendto", "recvfrom", "sendmsg",
    "recvmsg", "shutdown", "bind", "listen", "getsockname", "getpeername",
    "socketpair", "setsockopt", "getsockopt", "sendmmsg", "recvmmsg",
    "inotify_init", "inotify_add_watch", "inotify_rm_watch", "eventfd",
    "timerfd_create", "timerfd_settime", "timerfd_gettime", "signalfd",
    "splice", "tee", "vmsplice", "sync_file_range", "mq_open", "mq_unlink",
    "mq_timedsend", "mq_timedreceive", "mq_notify", "mq_getsetattr",
    "setpriority", "waitid", "sched_setattr", "sched_getattr", "io_pgetevents",
    "pkey_mprotect", "pkey_alloc", "pkey_free", "futex_waitv",
    "landlock_create_ruleset", "landlock_add_rule", "landlock_restrict_self",
    "ioprio_set", "ioprio_get", "getcpu", "name_to_handle_at",
    "open_by_handle_at", "openat2", "pidfd_getfd", "process_madvise",
    "quotactl_fd", "process_mrelease", "fchmodat2", "pidfd_open",
}

_KILL_NAMES = {
    "fork", "vfork", "clone", "execve", "execveat", "clone3", "kill", "ptrace",
    "mount", "umount2", "pivot_root", "chroot", "sethostname",
    "setdomainname", "setuid", "setgid", "setreuid", "setregid", "setresuid",
    "setresgid", "setgroups", "setrlimit", "reboot", "acct", "swapon",
    "swapoff", "init_module", "delete_module", "finit_module", "quotactl",
    "ioperm", "iopl", "modify_ldt", "syslog", "settimeofday", "clock_settime",
    "clock_adjtime", "adjtimex", "personality", "uselib", "kexec_load",
    "kexec_file_load", "bpf", "setns", "unshare", "userfaultfd",
    "io_uring_setup", "io_uring_enter", "io_uring_register",
    "process_vm_readv", "process_vm_writev", "kcmp", "perf_event_open",
    "add_key", "request_key", "keyctl", "mbind", "set_mempolicy",
    "migrate_pages", "move_pages", "open_tree", "move_mount", "fsopen",
    "fsconfig", "fsmount", "fspick", "mount_setattr",
    "memfd_secret", "map_shadow_stack", "statmount", "listmount", "cachestat",
    "seccomp", "fanotify_init", "fanotify_mark",
}

SECCOMP_POLICY = {
    "allow": sorted(SYSCALL_NUMBERS[name] for name in _ALLOW_NAMES),
    "errno": sorted(SYSCALL_NUMBERS[name] for name in _ERRNO_NAMES),
    "kill": sorted(SYSCALL_NUMBERS[name] for name in _KILL_NAMES),
}





class SandboxError(RuntimeError):
    def __init__(self, message: str, trace: str = "") -> None:
        super().__init__(message)
        self.worker_trace = trace


def apply_tree_pids_cap(limit: int = 512) -> str:
    try:
        with open("/proc/self/cgroup", "r", encoding="utf-8") as handle:
            relative = handle.read().strip().splitlines()[-1].split("::", 1)[-1]
        base = os.path.join("/sys/fs/cgroup", relative.lstrip("/"))
        with open(os.path.join(base, "pids.current"), "r", encoding="utf-8") as handle:
            current = int(handle.read().strip())
        target = os.path.join(base, "pids.max")
        with open(target, "r", encoding="utf-8") as handle:
            existing = handle.read().strip()
        value = max(limit, current + 256)
        try:
            already = int(existing)
        except ValueError:
            already = 0
        if already and already <= value:
            return "already %s" % existing
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(str(value))
        return "pids.max=%d" % value
    except Exception as exc:
        return "unavailable (%s)" % type(exc).__name__


def _json_dict(text: str) -> dict[str, Any]:
    value = cast(object, _proto_loads(text))
    return cast('dict[str, Any]', value) if isinstance(value, dict) else {}


class ModuleSandbox:
    def __init__(
        self,
        runtime: Any,
        *,
        nproc: int = int(os.environ.get("HOTARU_SANDBOX_NPROC", "512")),
        spawn_timeout: float = 60.0,
        idle_timeout: float = 300.0,
        kernel_functions: tuple[str, ...] = (),
    ) -> None:
        self.kernel_functions = kernel_functions
        self.runtime = runtime
        self.nproc = nproc
        self.spawn_timeout = spawn_timeout
        self.idle_timeout = idle_timeout
        self._workers: dict[str, subprocess.Popen[bytes]] = {}
        self._persistent_modules: set[str] = set()
        self._booted: dict[str, bool] = {}
        self._last_use: dict[str, float] = {}
        self._activity: dict[str, float] = {}
        self._module_defs: dict[str, tuple[str, list[str]]] = {}
        self._module_deps: dict[str, str] = {}
        self._sdk: dict[str, Any] = {}
        self._module_requires: dict[str, Sequence[str]] = {}
        self._ensure_locks: dict[str, asyncio.Lock] = {}
        self._respond_sources: dict[Any, Any] = {}
        self._respond_contexts: dict[Any, Any] = {}
        self._screen_calls: dict[tuple[str, int], Any] = {}
        self._updates: dict[tuple[str, int], tuple[Any, Any, Any, Any]] = {}
        self._cb_waiters: dict[tuple[str, str], asyncio.Future[Any]] = {}
        self._active_callback: dict[Any, Any] = {}
        self._cb_respond_pending: dict[str, list[dict[str, Any]]] = {}
        self._pending_caps: dict[str, list[dict[str, Any]]] = {}
        self._op_pending: dict[str, list[dict[str, Any]]] = {}
        self._respond_pending: dict[str, list[dict[str, Any]]] = {}
        self._roundtrip_locks: dict[str, asyncio.Lock] = {}
        self._waiters: dict[str, dict[int, asyncio.Future[Any]]] = {}
        self._readers: dict[str, threading.Thread] = {}
        self._pumps: dict[str, asyncio.Task[None]] = {}
        self._queues: dict[str, asyncio.Queue[Any]] = {}
        self._pump_tasks: set[asyncio.Task[Any]] = set()
        self._rids = itertools.count(1)
        self._stdin_lock: asyncio.Lock | None = None
        self._python = os.path.realpath(sys.executable)
        self._stdlib = sysconfig.get_paths()["stdlib"]
        self._stdlib_dst = f"/opt/py/lib/python{sys.version_info.major}.{sys.version_info.minor}"
        self._rootless = os.geteuid() != 0
        requested = str(getattr(runtime.config, "sandbox", "auto") or "auto").strip().lower()
        if requested in {"portable", "none", "off", "inprocess"}:
            self._namespaces = False
        elif requested in {"namespaces", "ns", "strict"}:
            self._namespaces = True
        else:
            self._namespaces = (not self._rootless) or userns_supported()
        if self._rootless:
            self._sandbox_base = os.path.join(tempfile.gettempdir(), f"hotaru-sandbox-{os.getuid()}")
        else:
            self._sandbox_base = SANDBOX_BASE_ROOT
        os.makedirs(self._sandbox_base, exist_ok=True)
        os.chmod(self._sandbox_base, 0o700)
        try:
            for entry in os.listdir(self._sandbox_base):
                candidate = os.path.join(self._sandbox_base, entry)
                if os.path.isdir(candidate) and not os.listdir(candidate):
                    try:
                        os.rmdir(candidate)
                    except OSError:
                        pass
        except OSError:
            pass
        self._proc_readers: dict[str, tuple[subprocess.Popen[bytes], threading.Thread]] = {}
        self._pids_cap = apply_tree_pids_cap()
        observatory = getattr(runtime, "observatory", None)
        if observatory is not None:
            observatory.emit("sandbox", "pids_cap", status=self._pids_cap)

    def _make_preexec(self, namespaces: bool = True, deps: str | None = None, workspace: str | None = None) -> Any:
        if not namespaces:
            nproc = self.nproc

            def portable() -> None:
                import os as _os
                import resource as _resource

                try:
                    _os.setsid()
                except Exception:
                    pass
                for what, value in ((_resource.RLIMIT_NPROC, (nproc, nproc)), (_resource.RLIMIT_CORE, (0, 0))):
                    try:
                        _resource.setrlimit(what, value)
                    except Exception:
                        pass

            return portable
        python_path = self._python
        stdlib_path = self._stdlib
        stdlib_dst = self._stdlib_dst
        sandbox_base = self._sandbox_base
        nproc = self.nproc
        deps_path = deps
        media = media_tools()

        def preexec() -> None:
            import ctypes
            import os
            import resource
            import tempfile

            libc = ctypes.CDLL(None, use_errno=True)
            CLONE_NEWUSER = 0x10000000
            CLONE_NEWNS = 0x00020000
            CLONE_NEWIPC = 0x08000000
            CLONE_NEWUTS = 0x04000000
            CLONE_NEWNET = 0x40000000
            MS_RDONLY = 1
            MS_NOSUID = 2
            MS_NODEV = 4
            MS_BIND = 4096
            MS_REC = 16384
            MS_PRIVATE = 262144
            MS_REMOUNT = 32
            MNT_DETACH = 2

            def mount(src: bytes, dst: bytes, fstype: bytes | None, flags: int, data: bytes | None = None) -> None:
                if libc.mount(src, dst, fstype, flags, data) != 0:
                    raise OSError(ctypes.get_errno(), f"mount failed: {src!r} -> {dst!r}")

            try:
                os.setsid()
            except Exception:
                pass
            outer_uid = os.getuid()
            outer_gid = os.getgid()
            rootless = outer_uid != 0
            if rootless:
                if libc.unshare(CLONE_NEWUSER) != 0:
                    raise OSError(ctypes.get_errno(), "unshare user namespace failed")
                with open("/proc/self/setgroups", "w") as _f:
                    _f.write("deny")
                with open("/proc/self/uid_map", "w") as _f:
                    _f.write(f"0 {outer_uid} 1")
                with open("/proc/self/gid_map", "w") as _f:
                    _f.write(f"0 {outer_gid} 1")
            if libc.unshare(CLONE_NEWNS | CLONE_NEWIPC | CLONE_NEWUTS | CLONE_NEWNET) != 0:
                raise OSError(ctypes.get_errno(), "unshare failed")
            mount(b"none", b"/", None, MS_REC | MS_PRIVATE)
            os.makedirs(sandbox_base, exist_ok=True)
            newroot = tempfile.mkdtemp(prefix="root.", dir=sandbox_base)
            mount(b"tmpfs", newroot.encode(), b"tmpfs", MS_NOSUID | MS_NODEV, b"mode=0755")

            def bind_ro(src: str, dst: str, is_dir: bool, dev: bool = False) -> None:
                dst_abs = os.path.join(newroot, dst.lstrip("/"))
                if not os.path.exists(dst_abs):
                    if is_dir:
                        os.makedirs(dst_abs, exist_ok=True)
                    else:
                        os.makedirs(os.path.dirname(dst_abs), exist_ok=True)
                        with open(dst_abs, "wb"):
                            pass
                remount_flags = MS_BIND | MS_REC | MS_REMOUNT | MS_RDONLY | MS_NOSUID
                if not dev:
                    remount_flags |= MS_NODEV
                mount(src.encode(), dst_abs.encode(), None, MS_BIND | MS_REC)
                mount(src.encode(), dst_abs.encode(), None, remount_flags)

            bind_ro(python_path, "/usr/bin/python3", False)
            # Match the system tools exposed to module shell jobs.
            for target, path in media.items():
                bind_ro(path, target, False)
            bind_ro(stdlib_path, stdlib_dst, True)
            if deps_path:
                bind_ro(deps_path, "/opt/pkgs", True)
            bind_ro("/usr/lib", "/usr/lib", True)
            if os.path.isdir("/usr/lib64"):
                bind_ro("/usr/lib64", "/usr/lib64", True)
            if os.path.isdir("/usr/local/lib"):
                bind_ro("/usr/local/lib", "/usr/local/lib", True)
            if os.path.isdir("/usr/local/lib64"):
                bind_ro("/usr/local/lib64", "/usr/local/lib64", True)
            if os.path.exists("/etc/ld.so.cache"):
                bind_ro("/etc/ld.so.cache", "/etc/ld.so.cache", False)
            for link_name in ("/lib", "/lib64"):
                if os.path.islink(link_name):
                    target = os.readlink(link_name)
                    dst = os.path.join(newroot, link_name.lstrip("/"))
                    if not os.path.lexists(dst):
                        os.symlink(target, dst)
                elif os.path.isdir(link_name):
                    bind_ro(link_name, link_name, True)
            for dev in ("/dev/null", "/dev/zero", "/dev/urandom"):
                bind_ro(dev, dev, False, dev=True)
            tmp_dir = os.path.join(newroot, "tmp")
            os.makedirs(tmp_dir, exist_ok=True)
            mount(b"tmpfs", tmp_dir.encode(), b"tmpfs", MS_NOSUID | MS_NODEV, b"mode=1777,size=64m")
            if workspace:
                target = os.path.join(newroot, workspace.lstrip("/"))
                os.makedirs(target, exist_ok=True)
                mount(workspace.encode(), target.encode(), None, MS_BIND | MS_REC)
                mount(workspace.encode(), target.encode(), None, MS_BIND | MS_REC | MS_REMOUNT | MS_NOSUID | MS_NODEV)
            os.makedirs(os.path.join(newroot, "old_root"), exist_ok=True)
            os.chdir(newroot)
            if libc.pivot_root(b".", b"./old_root") != 0:
                raise OSError(ctypes.get_errno(), "pivot_root failed")
            os.chdir("/")
            if libc.umount2(b"/old_root", MNT_DETACH) != 0:
                raise OSError(ctypes.get_errno(), "old root detach failed")
            os.rmdir("/old_root")
            if workspace:
                os.chdir(workspace)
            os.umask(0o077)
            resource.setrlimit(resource.RLIMIT_NPROC, (nproc, nproc))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            if not rootless:
                os.setgroups([])
                os.setgid(SANDBOX_GID)
                os.setuid(SANDBOX_UID)

        return preexec

    def workspace(self, module_id: str, *, namespaces: bool | None = None) -> Path:
        if namespaces is None:
            namespaces = self._namespaces
        workspace_root = self.runtime.config.state_path.parent.resolve()
        if self.kernel_functions:
            workspace_root = workspace_root / "kernels"
        workspace_root = workspace_root / "workspaces"
        if not module_id or Path(module_id).name != module_id or module_id in {".", ".."}:
            raise PermissionError("invalid module workspace")
        workspace = workspace_root / module_id
        if workspace.is_symlink():
            raise PermissionError("invalid module workspace")
        workspace.mkdir(parents=True, exist_ok=True)
        os.chmod(workspace, 0o700)
        if namespaces and not self._rootless:
            os.chown(workspace, SANDBOX_UID, SANDBOX_GID)
        return workspace

    def _spawn(self, module_id: str, source: str, commands: list[str], *, namespaces: bool | None = None) -> subprocess.Popen[bytes]:
        if namespaces is None:
            namespaces = self._namespaces
        deps = self._module_deps.get(module_id)
        workspace = self.workspace(module_id, namespaces=namespaces)
        from hotaru.screens import SCREEN_ICONS

        hello: dict[str, Any] = {
            "screen_icons": {**SCREEN_ICONS, "help": SCREEN_ICONS["book"], "cross": SCREEN_ICONS["close"], "shield": SCREEN_ICONS["lock"]},
            "kernel_functions": self.kernel_functions,
            "sdk": self._sdk[module_id].info if module_id in self._sdk else None,
            "module_id": module_id,
            "source": source,
            "commands": commands,
            "toolkit_source": _TOOLKIT_SOURCE,
            "context_source": Path(_context.__file__).read_text(encoding="utf-8") if _context.__file__ else _CONTEXT_SOURCE,
            "denylist_source": _DENYLIST_SOURCE,
            "translation_source": _TRANSLATION_SOURCE,
            "net_blocked": True,
            "seccomp": SECCOMP_POLICY,
            "seccomp_required": namespaces,
            "namespaces": namespaces,
            "deps_root": "/opt/pkgs" if namespaces and deps else deps or "",
            "workspace": str(workspace),
            "protected": [
                str(self.runtime.config.state_path.parent.resolve() / "kernels"),
                str(Path(self.runtime.config.session_dir).resolve()),
                str((Path(self.runtime.config.session_dir) / f"{self.runtime.config.session_name}.vault").resolve()),
                str((Path(self.runtime.config.session_dir) / f"{self.runtime.config.session_name}.session").resolve()),
                os.path.join(os.environ.get("HOME") or os.path.expanduser("~"), ".ssh"),
                os.path.join(os.environ.get("HOME") or os.path.expanduser("~"), ".config", "gh"),
                os.path.join(os.environ.get("HOME") or os.path.expanduser("~"), ".gitconfig"),
                os.path.join(os.environ.get("HOME") or os.path.expanduser("~"), ".cache", "hotaru", "module-deps"),
                str(Path(__file__).resolve().parent.parent),
                str(Path(__file__).resolve().parent.parent / ".env"),
            ],
        }
        home = os.environ.get("HOME") or os.path.expanduser("~")
        cli_config = {
            "GH_CONFIG_DIR": os.path.join(home, ".config", "gh"),
            "GIT_CONFIG_GLOBAL": os.path.join(home, ".gitconfig"),
        }
        if namespaces:
            argv = ["/usr/bin/python3", "-s", "-c", WORKER_SOURCE]
            env = {"PATH": f"/usr/bin:/bin:{MEDIA_BIN}", "HOME": str(workspace), "TMPDIR": str(workspace), "PYTHONPATH": "/opt/pkgs" if deps else "", "PYTHONHOME": "/opt/py", **cli_config}
            cwd = "/"
        else:
            argv = [self._python, "-s", "-S", "-c", WORKER_SOURCE]
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(workspace),
                "PYTHONPATH": deps or "",
                "PYTHONDONTWRITEBYTECODE": "1",
                "TMPDIR": str(workspace),
                "LANG": "C.UTF-8",
                **cli_config,
            }
            cwd = str(workspace)
        if self.kernel_functions or module_id in self._sdk:
            env.pop("PYTHONPATH", None)
            env.pop("GH_CONFIG_DIR", None)
            env.pop("GIT_CONFIG_GLOBAL", None)
            argv = [argv[0], "-s", "-S", "-P", "-c", WORKER_SOURCE]
        process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            preexec_fn=self._make_preexec(namespaces, deps, str(workspace)),
        )
        assert process.stdin is not None and process.stdout is not None
        watchdog = threading.Timer(self.spawn_timeout, process.kill) if self.kernel_functions or module_id in self._sdk else None
        if watchdog:
            watchdog.start()
        try:
            process.stdin.write((_proto_dumps(hello) + "\n").encode("utf-8"))
            process.stdin.flush()
            ready = self._readline(process)
            payload = _json_dict(ready) if ready else {}
        except BaseException:
            process.kill()
            process.wait()
            self._close_pipes(process)
            raise
        finally:
            if watchdog:
                watchdog.cancel()
        if not payload.get("ok"):
            stderr_tail = ""
            try:
                process.kill()
                _, stderr = process.communicate(timeout=5)
                stderr_tail = stderr.decode("utf-8", errors="replace")[-800:]
            except Exception:
                pass
            detail = str(payload.get("detail") or "")
            line = int(payload.get("line") or 0)
            location = f" line {line}" if line else ""
            raise SandboxError(f"sandbox worker failed to boot: {payload.get('error', 'no output')}{location}: {detail} {stderr_tail}".strip(), payload.get("trace") or "")
        self._workers[module_id] = process
        self._booted[module_id] = True
        self._last_use[module_id] = time.monotonic()
        return process

    def _spawn_worker(self, module_id: str, source: str, commands: list[str]) -> subprocess.Popen[bytes]:
        return self._spawn(module_id, source, commands)

    def _sink_worker_log(self, module_id: str, message: dict[str, Any]) -> None:
        observatory = getattr(self.runtime, "observatory", None)
        if observatory is None:
            return
        stream = str(message.get("stream") or "stdout")
        level = "error" if stream == "stderr" else "info"
        text = message.get("log")
        if not isinstance(text, str):
            return
        observatory.emit("module", "output", level=level, module=module_id, msg=scrub_text(text[:2048]))

    _MAX_LINE_BYTES = 1 << 20

    def _readline(self, process: subprocess.Popen[bytes]) -> str | None:
        assert process.stdout is not None
        line = process.stdout.readline(self._MAX_LINE_BYTES)
        if len(line) >= self._MAX_LINE_BYTES and not line.endswith(b"\n"):
            raise ValueError("worker output line size limit exceeded")
        return line.decode("utf-8", errors="replace").strip() if line else None

    def deps_root(self) -> Path:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
        return Path(base) / "hotaru" / "module-deps"

    async def prepare_sdk(self, module_id: str, bundle: Any) -> None:
        path = await asyncio.to_thread(bundle.prepare)
        self._module_deps[module_id] = path
        self._sdk[module_id] = bundle

    async def start_kernel(self, key: str, source: str, path: str) -> None:
        if not self.kernel_functions:
            raise ValueError("Kernel sandbox required")
        self._module_deps[key] = path
        await self.start_module(key, source, [])

    async def compute(self, key: str, fn: str, payload: Any) -> Any:
        if fn not in self.kernel_functions:
            raise PermissionError("Undeclared kernel function")
        result = await self._roundtrip(key, {"command": "compute", "target": fn, "payload": payload})
        if not result or result.get("ok") is not True:
            raise ValueError(f"Kernel function failed: {fn}")
        value = result.get("result")
        check_size = len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode())
        if check_size > 32768:
            raise ValueError("Kernel output too large")
        return value

    async def ensure_module_deps(self, module_id: str, source: str, extra: Sequence[str] = ()) -> str | None:
        from hotaru.deps import install_module_deps

        root = self.deps_root()
        loop = asyncio.get_running_loop()
        path = await loop.run_in_executor(None, lambda: install_module_deps(root, module_id, source, extra))
        if path:
            self._module_deps[module_id] = path
        else:
            self._module_deps.pop(module_id, None)
        return path

    async def start_module(self, module_id: str, source: str, commands: list[str], *, requires: Sequence[str] = (), lazy: bool = False, persistent: bool = False) -> bool:
        self._module_defs[module_id] = (source, commands)
        self._module_requires[module_id] = tuple(requires)
        if persistent:
            self._persistent_modules.add(module_id)
        else:
            self._persistent_modules.discard(module_id)
        if lazy:
            return True
        await self._ensure_worker(module_id)
        return True

    async def call(self, module_id: str, command: str, args: list[str], payload: dict[str, Any], source: Any = None, target: str | None = None, context: Any = None, nav: Any = None) -> Any:
        core = getattr(self.runtime, "microkernel", None)
        if core is not None and self.runtime.modules.get(module_id) is not None:
            manifest = core.manifest(module_id)
            payload = dict(payload)
            event = str(payload.get("source", "command"))
            if target and target.startswith("watcher_"):
                event = "watcher"
            if event == "new":
                event = "command"
            if nav is None and event in ("command", "edit", "watcher", "bot", "inline"):
                chat = payload.get("chat_id") or getattr(source, "from_id", None)
                async with core.enter(module_id, event, command, chat):
                    payload["extensions"] = core.graph.bind(core.manifest(module_id).extensions)
                    return await self.execute(module_id, command, args, payload, source, target, context, nav)
            payload["extensions"] = core.graph.bind(manifest.extensions)
        return await self.execute(module_id, command, args, payload, source, target, context, nav)

    async def execute(self, module_id: str, command: str, args: list[str], payload: dict[str, Any], source: Any = None, target: str | None = None, context: Any = None, nav: Any = None) -> Any:
        context = context or self.runtime.context_factory.create(module_id, source)
        config = context.config
        payload = dict(payload, version=context.version, started_at=self.runtime.started_at, mt_layer=_mt_layer_payload(self.runtime), config={
            key: config.get(key) for key in config.schema
        }, templates={
            key: {"value": config.get(key), "fields": field.template_fields, "legacy_braces": field.legacy_braces}
            for key, field in config.schema.items() if field.template_fields is not None
        })
        payload.setdefault("language", context.i18n.language)
        payload["from_id"] = getattr(source, "from_id", None)
        if module_id in self._sdk:
            owner = getattr(getattr(self.runtime, "kernel", None), "owner_id", None)
            payload["sdk_owner"] = bool(owner and payload["from_id"] == owner)
        payload["out"] = bool(getattr(source, "out", False))
        payload["prefix"] = self.runtime.config.prefix
        payload["memory"] = getattr(self.runtime, "get_memory_usage", lambda: 0)()
        rid = self._next_rid()
        self._respond_contexts[(module_id, rid)] = context
        if source is not None:
            self._respond_sources[(module_id, rid)] = source
        request: dict[str, Any] = {"command": command, "args": args, "payload": payload, "target": target}
        if nav is not None:
            self._screen_calls[(module_id, rid)] = (self.runtime.modules.get(module_id), nav, nav.form.gen)
            request["screen_nav"] = {"args": nav.args, "value": nav.value, "actor": nav.actor}
            self._active_callback[(module_id, rid)] = SimpleNamespace(respond=nav.answer)
        try:
            self._check_screen_call(module_id, rid)
            result = await self._roundtrip(module_id, request, rid)
            self._check_screen_call(module_id, rid)
        finally:
            update = self._updates.pop((module_id, rid), None)
            self._respond_contexts.pop((module_id, rid), None)
            self._respond_sources.pop((module_id, rid), None)
            self._screen_calls.pop((module_id, rid), None)
            if nav is not None:
                self._active_callback.pop((module_id, rid), None)
        if not isinstance(result, dict) or not result.get("ok"):
            detail = result.get("error", "malformed") if isinstance(result, dict) else "malformed"
            trace = (result.get("trace") or "") if isinstance(result, dict) else ""
            log.error("sandbox call error module=%s cmd=%s error=%s trace=%s", module_id, command, detail, trace)
            raise SandboxError(f"sandbox call failed: {detail}", trace)
        if update is not None:
            candidate, active, review_form, form_id = update
            runtime = self.runtime
            try:
                if runtime.modules.get(module_id) is not active:
                    raise RuntimeError("Active module changed during update")
                loaded, status = await runtime._load_candidate(candidate, approved=True)
                if status not in ("loaded", "updated"):
                    raise RuntimeError(status)
                message = runtime.t("runtime.loaded", module_id=module_id, version=loaded.manifest.version)
            except Exception as exc:
                message = runtime.t("runtime.load_error", error=type(exc).__name__, detail=str(exc)[:120])
                if nav is not None:
                    return {"text": message, "rows": []}
                if form_id and runtime.screens is not None:
                    form = runtime.screens.load(form_id)
                    if form is not None and form.module == module_id:
                        from hotaru.screens import Screen
                        await runtime.screens.render(form, Screen(message))
                elif review_form is None and context is not None and target and target.startswith("command_"):
                    await context.respond(message, output="edit")
            if review_form is not None and runtime.screens is not None:
                from hotaru.screens import Screen
                await runtime.screens.render(review_form, Screen(message))
        return result.get("result")

    def queue_update(self, module_id: str, rid: int, candidate: Any, review_form: Any, form_id: Any) -> None:
        key = (module_id, rid)
        active = self.runtime.modules.get(module_id)
        if key not in self._respond_contexts or active is None or key in self._updates:
            raise PermissionError("Invalid self-update request")
        self._updates[key] = (candidate, active, review_form, form_id)

    def refresh_screen_call(self, request: tuple[str, int], generation: int) -> None:
        binding = self._screen_calls.get(request)
        if binding is not None:
            self._screen_calls[request] = (binding[0], binding[1], generation)

    def _check_screen_call(self, module_id: str, rid: Any) -> None:
        binding = self._screen_calls.get((module_id, rid))
        if binding is None:
            return
        active, nav, generation = binding
        form = self.runtime.screens.load(nav.form.id)
        if active is None or self.runtime.modules.get(module_id) is not active or form is not nav.form or form.gen != generation or not self.runtime.screens._allowed(form, nav.actor, {"m": module_id}):
            raise PermissionError("screen invocation is no longer authorized")

    async def cap_call(self, module_id: str, capability: str, payload: dict[str, Any]) -> Any:
        result = await self._roundtrip(module_id, {"command": "$cap." + capability, "args": [], "payload": payload})
        if not isinstance(result, dict) or not result.get("ok"):
            detail = result.get("error", "malformed") if isinstance(result, dict) else "malformed"
            trace = (result.get("trace") or "") if isinstance(result, dict) else ""
            log.error("sandbox cap error module=%s cap=%s error=%s trace=%s", module_id, capability, detail, trace)
            raise SandboxError(f"sandbox capability failed: {detail}", trace)
        return result.get("result")

    async def roundtrip(self, module_id: str, request: dict[str, Any], rid: int | None = None) -> dict[str, Any] | None:
        return await self._roundtrip(module_id, request, rid)

    def _next_rid(self) -> int:
        return next(self._rids)

    def _roundtrip_lock(self, module_id: str) -> asyncio.Lock:
        lock = self._roundtrip_locks.get(module_id)
        if lock is None:
            lock = asyncio.Lock()
            self._roundtrip_locks[module_id] = lock
        return lock

    def _write_lock(self) -> asyncio.Lock:
        if self._stdin_lock is None:
            self._stdin_lock = asyncio.Lock()
        return self._stdin_lock

    async def _ensure_worker(self, module_id: str) -> subprocess.Popen[bytes]:
        async with self._ensure_locks.setdefault(module_id, asyncio.Lock()):
            process = self._workers.get(module_id)
            if process is not None and process.poll() is not None:
                self._workers.pop(module_id, None)
                old_pump = self._pumps.pop(module_id, None)
                if old_pump is not None:
                    old_pump.cancel()
                self._queues.pop(module_id, None)
                self._readers.pop(module_id, None)
                self._proc_readers.pop(module_id, None)
                process = None
            if process is None:
                if module_id not in self._module_defs:
                    raise SandboxError(f"sandbox worker is not running: {module_id}")
                source, commands = self._module_defs[module_id]
                if module_id not in self._module_deps:
                    requires = self._module_requires.get(module_id, ())
                    await self.ensure_module_deps(module_id, source, requires)
                loop = asyncio.get_running_loop()
                spawn = loop.run_in_executor(None, lambda: self._spawn_worker(module_id, source, commands))
                if self.kernel_functions or module_id in self._sdk:
                    try:
                        await asyncio.shield(spawn)
                    except asyncio.CancelledError:
                        spawn.add_done_callback(lambda task: self.stop_module(module_id) if not task.cancelled() and task.exception() is None else None)
                        raise
                else:
                    await spawn
                process = self._workers.get(module_id)
            if process is None or process.poll() is not None:
                raise SandboxError(f"sandbox worker is not running: {module_id}")
            self._start_reader(module_id, process)
            return process

    def _start_reader(self, module_id: str, process: subprocess.Popen[bytes]) -> None:
        proc_info = self._proc_readers.get(module_id)
        if proc_info is not None:
            proc, reader = proc_info
            if proc is process and reader.is_alive():
                return
        old_pump = self._pumps.pop(module_id, None)
        if old_pump is not None:
            old_pump.cancel()
        self._queues.pop(module_id, None)
        self._readers.pop(module_id, None)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._queues[module_id] = queue

        def read() -> None:
            while True:
                line = self._readline(process)
                if not line:
                    break
                try:
                    loop.call_soon_threadsafe(queue.put_nowait, _json_dict(line))
                except RuntimeError:
                    break
            try:
                loop.call_soon_threadsafe(queue.put_nowait, None)
            except RuntimeError:
                pass

        thread = threading.Thread(target=read, daemon=True)
        self._readers[module_id] = thread
        self._proc_readers[module_id] = (process, thread)
        thread.start()
        self._pumps[module_id] = loop.create_task(self._pump(module_id, process, queue))

    async def _pump(self, module_id: str, process: subprocess.Popen[bytes], queue: asyncio.Queue[dict[str, Any] | None]) -> None:
        try:
            while True:
                message = await queue.get()
                if message is None:
                    break
                self._activity[module_id] = time.monotonic()
                if self.kernel_functions:
                    if any(field in message for field in ("cap", "op_call", "respond", "cb_respond")):
                        self._kill_worker(module_id, SandboxError("Kernel workers cannot request host operations"))
                        return
                    if "log" in message:
                        continue
                if "cap" in message:
                    self._pending_caps.setdefault(module_id, []).append(message)
                    self._spawn_pump_task(self._serve_caps(module_id))
                    continue
                if "op_call" in message:
                    self._op_pending.setdefault(module_id, []).append(message)
                    self._spawn_pump_task(self._serve_op(module_id))
                    continue
                if "respond" in message:
                    self._respond_pending.setdefault(module_id, []).append(message)
                    self._spawn_pump_task(self._serve_respond(module_id))
                    continue
                if "cb_respond" in message:
                    self._cb_respond_pending.setdefault(module_id, []).append(message)
                    self._spawn_pump_task(self._serve_cb_respond(module_id))
                    continue
                if "log" in message:
                    self._sink_worker_log(module_id, message)
                    continue
                rid = message.get("rid")
                waiter = self._waiters.get(module_id, {}).pop(rid, None) if isinstance(rid, int) else None
                if waiter is not None and not waiter.done():
                    waiter.set_result(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("sandbox pump failed (module=%s): %s: %s\n%s", module_id, type(exc).__name__, exc, traceback.format_exc())
        finally:
            if self._workers.get(module_id) is process and self._queues.get(module_id) is queue:
                self._kill_worker(module_id, SandboxError(f"sandbox worker stopped: {module_id}"))

    def _spawn_pump_task(self, coro: Any) -> None:
        task: asyncio.Task[Any] = asyncio.create_task(coro)
        self._pump_tasks.add(task)
        task.add_done_callback(self._pump_tasks.discard)
        task.add_done_callback(self._pump_task_done)

    @staticmethod
    def _pump_task_done(done: asyncio.Task[Any]) -> None:
        if done.cancelled():
            return
        exc = done.exception()
        if exc is not None:
            log.error("sandbox serving task failed: %s: %s\n%s", type(exc).__name__, exc, "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))

    def _fail_waiters(self, module_id: str, error: Exception) -> None:
        for waiter in self._waiters.pop(module_id, {}).values():
            if not waiter.done():
                waiter.set_exception(error)

    def _kill_worker(self, module_id: str, error: Exception) -> None:
        process = self._workers.pop(module_id, None)
        self._proc_readers.pop(module_id, None)
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        if process is not None and self.kernel_functions:
            process.wait()
            self._close_pipes(process)
        self._fail_waiters(module_id, error)

    async def _roundtrip(self, module_id: str, request: dict[str, Any], rid: int | None = None) -> dict[str, Any] | None:
        self._last_use[module_id] = time.monotonic()
        process = await self._ensure_worker(module_id)
        rid = rid if rid is not None else self._next_rid()
        loop = asyncio.get_running_loop()
        started = self._activity[module_id] = time.monotonic()
        waiter: asyncio.Future[dict[str, Any]] = loop.create_future()
        waiter.add_done_callback(lambda done: done.cancelled() or done.exception())
        self._waiters.setdefault(module_id, {})[rid] = waiter
        try:
            async with self._roundtrip_lock(module_id):
                await self._write_reply(process, dict(request, rid=rid))
            while True:
                done, _ = await asyncio.wait({waiter}, timeout=0.2)
                if done:
                    res = waiter.result()
                    if not res.get("ok", True):
                        log.error("sandbox roundtrip failed module=%s rid=%s req=%s resp=%s", module_id, rid, request.get("command"), res)
                    return res
                last = self._activity.get(module_id, started)
                window = self.idle_timeout if last > started else self.spawn_timeout
                if time.monotonic() - last >= window:
                    detail = f"sandbox worker stalled: no activity for {time.monotonic() - last:.0f}s ({module_id})"
                    self._kill_worker(module_id, SandboxError(detail))
                    raise SandboxError(detail)
                if process.poll() is not None:
                    raise SandboxError(f"sandbox worker died during call: {module_id}")
        finally:
            self._waiters.get(module_id, {}).pop(rid, None)

    async def _write_reply(self, process: subprocess.Popen[bytes], reply: dict[str, Any]) -> None:
        from relay.denylist import kernel_private
        if kernel_private(reply):
            if "cid" not in reply:
                raise PermissionError("Private kernel channel")
            reply = {"kind": reply.get("kind"), "cid": reply["cid"], "ok": False, "error": "Private kernel channel"}
        async with self._write_lock():
            def write() -> None:
                if process.poll() is None and process.stdin is not None:
                    process.stdin.write((_proto_dumps(reply) + "\n").encode("utf-8"))
                    process.stdin.flush()

            await asyncio.get_running_loop().run_in_executor(None, write)

    async def _serve_caps(self, module_id: str) -> None:
        caps = self._pending_caps.pop(module_id, [])
        process = self._workers.get(module_id)
        cap_host = getattr(self.runtime, "cap_host", None)
        for message in caps:
            name = message.get("cap")
            payload_value = message.get("payload")
            payload = cast('dict[str, Any]', payload_value) if isinstance(payload_value, dict) else {}
            rid = message.get("rid")
            reply = {"kind": "cap_result", "cid": message.get("cid"), "ok": False, "error": "capability host is unavailable"}
            if cap_host is not None or name in ("$template", "$sys"):
                try:
                    self._check_screen_call(module_id, rid)
                    if name == "$extension":
                        core = self.runtime.microkernel
                        if core is None or (module_id, rid) not in self._respond_contexts:
                            raise PermissionError("Unbound extension call")
                        declared = core.manifest(module_id).extensions
                        result = await core.graph.invoke(declared, payload["name"], payload["method"], payload["value"])
                    elif name == "$sys":
                        op = payload.get("op")
                        if op in ("memory", "ram"):
                            result = getattr(self.runtime, "get_memory_usage", lambda: 0)()
                        elif op == "prefix":
                            result = getattr(self.runtime.config, "prefix", ".")
                        else:
                            result = None
                    elif name == "$template":
                        context = self._respond_contexts.get((module_id, rid))
                        if context is None:
                            context = self.runtime.context_factory.create(module_id, None)
                        if set(payload) - {"key", "values", "local"} or not isinstance(payload.get("key"), str) or not isinstance(payload.get("local", {}), dict):
                            raise ValueError("Invalid template request")
                        result = await self.runtime.modules.render_template(context, payload["key"], payload.get("values", {}), payload.get("local", {}))
                    elif name == "fetch" and payload.get("op") == "attachment_text":
                        if set(payload) - {"op", "reply", "max_bytes"}:
                            raise ValueError("Invalid attachment request")
                        source = self._respond_sources.get((module_id, rid))
                        if source is None:
                            raise PermissionError("attachment requires a bound message")
                        context = self.runtime.context_factory.create(module_id, source)
                        result = await context.read_attachment_text(reply=payload.get("reply", False), max_bytes=payload.get("max_bytes", 1048576))
                    else:
                        if cap_host is None:
                            raise RuntimeError("capability host is unavailable")
                        if name == "modules" and payload.get("op") in ("load", "load_many"):
                            result = await cap_host.call(module_id, name, payload, request_id=rid)
                        else:
                            result = await cap_host.call(module_id, name, payload)
                    reply = {"kind": "cap_result", "cid": message.get("cid"), "ok": True, "result": result}
                except Exception as exc:
                    reply = {"kind": "cap_result", "cid": message.get("cid"), "ok": False, "error_type": type(exc).__name__, "error": f"{type(exc).__name__}: {exc}"}
                    import goygram.errors as ge
                    if isinstance(exc, (ge.GoyGramError, asyncio.TimeoutError, TimeoutError, OSError)):
                        log.debug("sandbox capability %s failed (module=%s): %s: %s", name, module_id, type(exc).__name__, exc)
                    else:
                        log.error("sandbox capability failed (module=%s request=%r): %s: %s\n%s", module_id, message, type(exc).__name__, exc, traceback.format_exc())
            if process is self._workers.get(module_id) and process is not None and process.poll() is None and process.stdin is not None:
                await self._write_reply(process, reply)

    async def _serve_op(self, module_id: str) -> None:
        pending = self._op_pending.pop(module_id, [])
        process = self._workers.get(module_id)
        cap_host = getattr(self.runtime, "cap_host", None)
        for message in pending:
            payload = message.get("op_call")
            payload_dict = cast('dict[str, Any]', payload) if isinstance(payload, dict) else {}
            method = payload_dict.get("method")
            raw_kwargs = payload_dict.get("kwargs")
            kwargs = cast('dict[str, Any]', raw_kwargs) if isinstance(raw_kwargs, dict) else {}
            reply = {"kind": "op_result", "cid": message.get("cid"), "ok": False, "error": "capability host is unavailable"}
            if cap_host is not None:
                try:
                    self._check_screen_call(module_id, message.get("rid"))
                    with trusted_scope():
                        result = await cap_host._mt_call(module_id, {"method": method, "kwargs": kwargs}, {})
                    reply = {"kind": "op_result", "cid": message.get("cid"), "ok": True, "result": result}
                except Exception as exc:
                    reply = {"kind": "op_result", "cid": message.get("cid"), "ok": False, "error_type": type(exc).__name__, "error": f"{type(exc).__name__}: {exc}"}
                    import goygram.errors as ge
                    if isinstance(exc, (ge.GoyGramError, asyncio.TimeoutError, TimeoutError, OSError)):
                        log.debug("sandbox op %s failed (module=%s): %s: %s", method, module_id, type(exc).__name__, exc)
                    else:
                        log.error("sandbox op failed (module=%s request=%r): %s: %s\n%s", module_id, message, type(exc).__name__, exc, traceback.format_exc())
            if process is self._workers.get(module_id) and process is not None and process.poll() is None and process.stdin is not None:
                await self._write_reply(process, reply)

    async def _serve_respond(self, module_id: str) -> None:
        pending = self._respond_pending.pop(module_id, [])
        for message in pending:
            payload_value = message.get("respond")
            payload = cast('dict[str, Any]', payload_value) if isinstance(payload_value, dict) else {}
            source = self._respond_sources.get((module_id, message.get("rid")))
            reply = {"kind": "respond_result", "cid": message.get("cid"), "ok": False, "error": "respond failed"}
            try:
                self._check_screen_call(module_id, message.get("rid"))
                with module_scope(module_id):
                    result = await self._trusted_respond(module_id, source, payload, rid=message.get("rid"))
                reply = {"kind": "respond_result", "cid": message.get("cid"), "ok": True, "result": result}
            except Exception as exc:
                reply = {"kind": "respond_result", "cid": message.get("cid"), "ok": False, "error_type": type(exc).__name__, "error": f"{type(exc).__name__}: {exc}"}
                import goygram.errors as ge
                if isinstance(exc, (ge.GoyGramError, asyncio.TimeoutError, TimeoutError, OSError)):
                    log.debug("sandbox respond failed (module=%s): %s: %s", module_id, type(exc).__name__, exc)
                else:
                    log.error("sandbox respond failed (module=%s request=%r): %s: %s\n%s", module_id, payload, type(exc).__name__, exc, traceback.format_exc())
            process = self._workers.get(module_id)
            if process is not None and process.poll() is None and process.stdin is not None:
                await self._write_reply(process, reply)

    async def _serve_cb_respond(self, module_id: str) -> None:
        pending = self._cb_respond_pending.pop(module_id, [])
        process = self._workers.get(module_id)
        for message in pending:
            data_value = message.get("cb_respond")
            data = cast('dict[str, Any]', data_value) if isinstance(data_value, dict) else {}
            callback = self._active_callback.get((module_id, message.get("rid")))
            result = {"ok": False, "error": "callback context is unavailable"}
            try:
                self._check_screen_call(module_id, message.get("rid"))
                if callback is None:
                    raise PermissionError("callback context is unavailable")
                action = data.get("action")
                if action == "respond":
                    with module_scope(module_id), trusted_scope():
                        value = await callback.respond(str(data.get("text", "")), alert=bool(data.get("alert", False)))
                elif action == "edit":
                    kwargs: dict[str, Any] = {}
                    for k in ("parse_mode", "rich", "style"):
                        if k in data:
                            kwargs[k] = data[k]
                    markup = data.get("reply_markup")
                    if markup is not None:
                        if isinstance(markup, list):
                            with trusted_scope():
                                kwargs["buttons"] = self._sandbox_buttons(module_id, markup, getattr(callback, "chat_id", None), getattr(callback, "from_id", None))
                        elif isinstance(markup, dict) and "inline_keyboard" in markup:
                            with trusted_scope():
                                kwargs["buttons"] = self._sandbox_buttons(module_id, markup["inline_keyboard"], getattr(callback, "chat_id", None), getattr(callback, "from_id", None))
                        else:
                            kwargs["reply_markup"] = markup
                    with module_scope(module_id), trusted_scope():
                        value = await callback.edit(str(data.get("text", "")), **kwargs)
                elif action == "delete":
                    with module_scope(module_id), trusted_scope():
                        value = await callback.delete()
                else:
                    raise PermissionError("unknown callback action")
                result = {"ok": True, "result": value}
            except Exception as exc:
                result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                import goygram.errors as ge
                if isinstance(exc, (ge.GoyGramError, asyncio.TimeoutError, TimeoutError, OSError)):
                    log.debug("sandbox callback failed (module=%s): %s: %s", module_id, type(exc).__name__, exc)
                else:
                    log.error("sandbox callback failed (module=%s request=%r): %s: %s\n%s", module_id, message, type(exc).__name__, exc, traceback.format_exc())
            if process is not None and process.poll() is None and process.stdin is not None:
                await self._write_reply(process, {"cb_respond_result": result, "cid": message.get("cid")})

    async def _trusted_respond(self, module_id: str, source: Any, payload: dict[str, Any], rid: int | None = None) -> Any:
        from hotaru.response import FormHandle, Response
        from types import SimpleNamespace
        if "prepare" in payload:
            from hotaru.response import ModuleContext
            prepare = payload["prepare"]
            if not isinstance(prepare, dict):
                raise ValueError("context preparation requires a mapping")
            prepare = cast('dict[str, Any]', prepare)
            return await getattr(ModuleContext, "_ctx_prepare")(prepare.get("text"), prepare.get("parse_mode"), prepare.get("buttons"))
        if "form" in payload:
            from hotaru.runtime import Runtime
            runtime = cast(Runtime, self.runtime)
            entry = runtime.get_form(str(payload["form"]))
            if not entry or entry[4].get("module_id") != module_id:
                if payload.get("op") == "allowed":
                    return False
                raise PermissionError("module form is unavailable")
            handle, form_source, _, _, options = entry
            actor = options.get("callback_actor")
            command = str(options.get("command") or "")
            spec = self.runtime.kernel.registry.resolve_name(command)
            allowed = bool(spec and spec.module_id == module_id and actor and self.runtime.kernel.is_authorized(SimpleNamespace(from_id=actor, chat_id=form_source.chat_id), spec))
            if payload.get("op") == "allowed":
                return allowed
            if not allowed:
                raise PermissionError("form command is no longer authorized")
            if payload.get("op") != "edit":
                raise PermissionError("unknown form operation")
            buttons = payload.get("buttons")
            if buttons is not None:
                buttons = self._sandbox_buttons(module_id, buttons, form_source.chat_id, actor)
            with trusted_scope():
                await handle.edit(str(payload.get("content", "")), buttons=buttons)
            return True
        if "screen" in payload:
            spec = payload["screen"]
            if isinstance(spec, dict):
                spec = cast(dict[str, Any], spec)
                form_id = spec.get("form_id") or spec.get("id") or payload.get("form_id") or payload.get("id")
                form_id_str = str(form_id) if form_id is not None else ""
                if form_id_str.startswith("screen:"):
                    form_id_str = form_id_str.split(":", 1)[1]
                if form_id_str.isdigit() and (payload.get("op") == "edit" or spec.get("op") == "edit" or form_id):
                    screens = getattr(self.runtime, "screens", None)
                    if screens is not None:
                        form = screens.load(int(form_id_str))
                        if form is not None:
                            if form.module != module_id:
                                raise PermissionError("screen form belongs to another module")
                            text = spec.get("text")
                            if not isinstance(text, str) or not text:
                                raise ValueError("screen requires non-empty text")
                            rows = self._sandbox_buttons(module_id, spec.get("rows") or [], getattr(form, "chat", None), getattr(form, "actor", None))
                            from hotaru.screens import Screen
                            screen = Screen(
                                text=text,
                                rows=rows or [],
                                toast=spec.get("toast") if isinstance(spec.get("toast"), str) else None,
                                alert=bool(spec.get("alert", False)),
                                rich=bool(spec.get("rich", False)),
                                notice=spec.get("notice") if isinstance(spec.get("notice"), str) else None,
                                banner=str(spec.get("banner")) if isinstance(spec.get("banner"), str) else "",
                            )
                            with trusted_scope():
                                await screens.render(form, screen)
                            return form.id
        if source is None:
            raise PermissionError("no message source is bound to this call")
        context = self._respond_contexts.get((module_id, rid))
        if context is None:
            context = self.runtime.context_factory.create(module_id, source)
            self._respond_contexts[(module_id, rid)] = context
        context.retarget(source)
        if "screen" in payload:
            spec = payload["screen"]
            if not isinstance(spec, dict):
                raise ValueError("screen requires a mapping")
            spec = cast('dict[str, Any]', spec)
            text = spec.get("text")
            if not isinstance(text, str) or not text:
                raise ValueError("screen requires non-empty text")
            rows = self._sandbox_buttons(module_id, spec.get("rows") or [], getattr(source, "chat_id", None), getattr(source, "from_id", None))
            options = payload.get("screen_options")
            if options is not None and not isinstance(options, dict):
                raise ValueError("screen options require a mapping")
            options = cast('dict[str, Any]', options or {})
            from hotaru.screens import Screen
            screen = Screen(
                text=text,
                rows=rows or [],
                toast=spec.get("toast") if isinstance(spec.get("toast"), str) else None,
                alert=bool(spec.get("alert", False)),
                rich=bool(spec.get("rich", False)),
                notice=spec.get("notice") if isinstance(spec.get("notice"), str) else None,
                banner=str(spec.get("banner")) if isinstance(spec.get("banner"), str) else "",
            )
            form = await self.runtime.screens.show(context, screen, reply_to=options.get("reply_to"), fallback=bool(options.get("fallback", True)))
            return form.id if form is not None else None
        if "media_rpc" in payload:
            media_rpc = payload["media_rpc"]
            if not isinstance(media_rpc, dict):
                raise ValueError("file response requires a mapping")
            media_rpc = cast('dict[str, Any]', media_rpc)
            media_kwargs = media_rpc.get("kwargs")
            if not isinstance(media_kwargs, dict):
                raise ValueError("file response arguments require a mapping")
            return await context._ctx_media_rpc(str(media_rpc.get("method", "")), **cast('dict[str, Any]', media_kwargs))
        kwargs = dict(payload.get("kwargs") or {})
        if kwargs.get("media") is not None or kwargs.get("file") is not None or payload.get("content") is not None and not isinstance(payload["content"], str):
            raise PermissionError("sandbox respond media must go through files capability")
        if kwargs.get("buttons"):
            kwargs["buttons"] = self._sandbox_buttons(module_id, kwargs["buttons"], getattr(source, "chat_id", None), getattr(source, "from_id", None))
        for key in ("module_options", "module_id", "callback_actor", "chat_id", "peer", "bot"):
            kwargs.pop(key, None)
        with trusted_scope():
            result = await context.respond(payload.get("content"), **kwargs)
        if isinstance(result, Response):
            return result.message
        if isinstance(result, FormHandle):
            return result.key if payload.get("form_handle") else result.value
        if isinstance(result, list):
            return [item.message if isinstance(item, Response) else item for item in cast('list[object]', result)]
        return result

    def _sandbox_buttons(self, module_id: str, buttons: Any, chat_id: Any, actor: Any = None) -> Any:
        with trusted_scope():
            from hotaru.callbacks import CallbackBinding
            router = getattr(self.runtime, "callbacks", None)
            owner = actor or getattr(getattr(self.runtime, "kernel", None), "owner_id", None)
            normalized: list[list[dict[str, Any]]] = []
            button_values = cast('list[Any]', buttons) if isinstance(buttons, list) else []
            rows: list[Any] = button_values if button_values and isinstance(button_values[0], list) else [buttons]
            for row in rows:
                if not isinstance(row, list):
                    row = [row]
                out_row: list[dict[str, Any]] = []
                for btn in cast('list[Any]', row):
                    if not isinstance(btn, dict):
                        continue
                    button = cast('dict[str, Any]', btn)
                    item: dict[str, Any] = {"text": button.get("text", "")}
                    if button.get("style"):
                        item["style"] = button["style"]
                    if button.get("icon_custom_emoji_id"):
                        item["icon_custom_emoji_id"] = button["icon_custom_emoji_id"]
                    if button.get("url"):
                        item["url"] = button["url"]
                    elif button.get("action_id"):
                        action_id = str(button["action_id"])
                        if action_id == "close":
                            if router is not None:
                                if not router.module_action_exists(module_id, action_id):
                                    router.register_module_action_id(module_id, action_id, getattr(router, "_default_close_handler", None))
                                binding = CallbackBinding(int(owner or 0), None, 0)
                                item["callback_data"] = router.issue_module(module_id, action_id, binding, button.get("payload"))
                        elif router is not None:
                            if not router.module_action_exists(module_id, action_id):
                                router.register_module_action_id(module_id, action_id, self._make_sandbox_cb(module_id, action_id))
                            binding = CallbackBinding(int(owner or 0), None, 0)
                            item["callback_data"] = router.issue_module(module_id, action_id, binding, button.get("payload"))
                        else:
                            raise PermissionError("callback store is unavailable")
                        item["_action_id"] = action_id
                        item["_payload"] = button.get("payload")
                    else:
                        for k, v in button.items():
                            if k not in item and k != "callback_data":
                                item[k] = v
                    out_row.append(item)
                normalized.append(out_row)
            return normalized

    def has_module(self, module_id: str) -> bool:
        return module_id in self._workers

    def make_sandbox_cb(self, module_id: str, action_id: str) -> Any:
        return self._make_sandbox_cb(module_id, action_id)

    def _make_sandbox_cb(self, module_id: str, action_id: str) -> Any:
        async def handler(callback: Any, payload: Any) -> object:
            rid = self._next_rid()
            self._active_callback[(module_id, rid)] = callback
            request = {
                "cb": {
                    "module_id": module_id,
                    "action_id": action_id,
                    "payload": payload,
                    "chat_id": getattr(callback, "chat_id", None),
                    "message_id": getattr(callback, "msg_id", None),
                    "from_id": getattr(callback, "from_id", None),
                    "inline_message_id": getattr(callback, "inline_message_id", None),
                    "mt_layer": _mt_layer_payload(self.runtime),
                    "prefix": getattr(self.runtime.config, "prefix", "."),
                    "memory": getattr(self.runtime, "get_memory_usage", lambda: 0)(),
                }
            }
            try:
                with trusted_scope():
                    result = await self.roundtrip(module_id, request, rid)
                if result is None:
                    raise PermissionError("sandbox callback failed: malformed")
                if result.get("ok"):
                    return result.get("result")
                raise PermissionError(f"sandbox callback failed: {result.get('error', 'malformed')}")
            finally:
                self._active_callback.pop((module_id, rid), None)

        return handler

    @staticmethod
    def _close_pipes(process: subprocess.Popen[bytes]) -> None:
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def stop_module(self, module_id: str) -> bool:
        process = self._workers.get(module_id)
        pump = self._pumps.pop(module_id, None)
        if pump is not None:
            pump.cancel()
        self._readers.pop(module_id, None)
        self._proc_readers.pop(module_id, None)
        self._queues.pop(module_id, None)
        self._fail_waiters(module_id, SandboxError(f"sandbox worker stopped: {module_id}"))
        if process is not None and process.poll() is None:
            try:
                if self.kernel_functions:
                    process.kill()
                else:
                    process.terminate()
                process.wait(timeout=5)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=5)
                except Exception as exc:
                    log.error("sandbox stop failed for module %s: %s: %s", module_id, type(exc).__name__, exc)
                    return False
        if process is not None:
            self._close_pipes(process)
        core = getattr(self.runtime, "microkernel", None)
        if core is not None and not self.kernel_functions:
            core.events.forget(module_id)
        self._sdk.pop(module_id, None)
        self._module_defs.pop(module_id, None)
        self._module_deps.pop(module_id, None)
        self._module_requires.pop(module_id, None)
        self._ensure_locks.pop(module_id, None)
        self._op_pending.pop(module_id, None)
        self._workers.pop(module_id, None)
        self._persistent_modules.discard(module_id)
        self._booted.pop(module_id, None)
        self._last_use.pop(module_id, None)
        self._activity.pop(module_id, None)
        return process is not None

    def module_ids(self) -> tuple[str, ...]:
        return tuple(self._module_defs.keys())

    def live_worker_ids(self) -> tuple[str, ...]:
        return tuple(mid for mid, w in self._workers.items() if w.poll() is None)

    async def ensure_worker(self, module_id: str) -> None:
        await self._ensure_worker(module_id)

    def is_worker_protected(self, module_id: str) -> bool:
        if module_id in self._persistent_modules:
            return True
        if bool(self._waiters.get(module_id)):
            return True
        if bool(self._pending_caps.get(module_id)):
            return True
        if bool(self._op_pending.get(module_id)):
            return True
        if bool(self._respond_pending.get(module_id)):
            return True
        if bool(self._cb_respond_pending.get(module_id)):
            return True
        if any(m == module_id for (m, _) in self._active_callback):
            return True
        if any(m == module_id for (m, _) in self._cb_waiters):
            return True

        runtime = getattr(self, "runtime", None)
        if runtime is not None:
            modules_ctrl = getattr(runtime, "modules", None)
            if modules_ctrl is not None:
                tasks_supervisor = getattr(modules_ctrl, "tasks", None)
                if tasks_supervisor is not None and tasks_supervisor.active(module_id) > 0:
                    return True
                active_map = getattr(modules_ctrl, "_active", {})
                active = active_map.get(module_id)
                if active is not None:
                    manifest = getattr(active.loaded, "manifest", None)
                    if manifest is not None:
                        if getattr(manifest, "tasks", None):
                            return True
                        if getattr(manifest, "watchers", None):
                            return True
                        if getattr(manifest, "rise", None):
                            return True
                        if getattr(manifest, "fade", None):
                            return True
            kernel = getattr(runtime, "kernel", None)
            if kernel is not None:
                registry = getattr(kernel, "registry", None)
                if registry is not None and hasattr(registry, "get_watchers"):
                    for w in registry.get_watchers():
                        if getattr(w, "module_id", None) == module_id:
                            return True
        return False

    def hibernate_worker(self, module_id: str) -> bool:
        if self.is_worker_protected(module_id):
            return False

        process = self._workers.pop(module_id, None)
        if process is None:
            return False

        pump = self._pumps.pop(module_id, None)
        if pump is not None:
            pump.cancel()
        self._readers.pop(module_id, None)
        self._proc_readers.pop(module_id, None)
        self._queues.pop(module_id, None)
        self._booted.pop(module_id, None)
        self._last_use.pop(module_id, None)
        self._activity.pop(module_id, None)
        self._pending_caps.pop(module_id, None)
        self._op_pending.pop(module_id, None)
        self._respond_pending.pop(module_id, None)
        self._cb_respond_pending.pop(module_id, None)

        def _reap_proc(p: subprocess.Popen[bytes]) -> None:
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=1.0)
                except Exception:
                    try:
                        p.kill()
                        p.wait(timeout=1.0)
                    except Exception:
                        pass
            else:
                try:
                    p.wait(timeout=0.1)
                except Exception:
                    pass

            if p.poll() is not None:
                self._close_pipes(p)

        try:
            loop = asyncio.get_running_loop()
            loop.run_in_executor(None, _reap_proc, process)
        except RuntimeError:
            _reap_proc(process)

        return True

    def reap_idle(self, idle_seconds: float, *, max_active: int = 12) -> list[str]:
        now = time.monotonic()
        reaped: list[str] = []

        for module_id, process in list(self._workers.items()):
            if process.poll() is not None:
                if self.hibernate_worker(module_id):
                    reaped.append(module_id)

        for module_id, process in list(self._workers.items()):
            if self.is_worker_protected(module_id):
                continue
            if now - self._last_use.get(module_id, now) < idle_seconds:
                continue
            if now - self._activity.get(module_id, now) < idle_seconds:
                continue
            if self.hibernate_worker(module_id):
                reaped.append(module_id)

        unprotected: list[tuple[float, str]] = []
        for module_id in list(self._workers):
            if self.is_worker_protected(module_id):
                continue
            last = max(self._last_use.get(module_id, 0.0), self._activity.get(module_id, 0.0))
            if now - last >= 15.0:
                unprotected.append((last, module_id))

        if len(self._workers) > max_active and unprotected:
            unprotected.sort()
            to_evict = len(self._workers) - max_active
            for _, module_id in unprotected[:to_evict]:
                if self.hibernate_worker(module_id):
                    reaped.append(module_id)

        return reaped

    def stop_all(self) -> None:
        all_ids = set(self._workers) | set(self._module_defs)
        for module_id in all_ids:
            self.stop_module(module_id)
