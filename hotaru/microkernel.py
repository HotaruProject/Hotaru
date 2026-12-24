from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from .kernel_program import Program
    from .kernel_python import Recipe, Worker


log = logging.getLogger(__name__)
LIMIT = 196608
STORE_LIMIT = 8 << 20
PROFILE_FORMAT = "hotaru.kernels@1"
ID = r"[a-z][a-z0-9_]{0,47}"
SERVICE = ID + r"(?:\." + ID + r"){1,3}"
VERSION = r"(?:0|[1-9]\d{0,4})(?:\.(?:0|[1-9]\d{0,4})){2}"
EVENTS = ("command", "edit", "watcher", "bot", "inline")
BUILTINS = ("photo", "xray", "router")
CONTROL = frozenset(("ldk", "ulk", "rlk", "exk", "kernel"))


def check(ok: object, detail: str) -> None:
    if not ok:
        raise ValueError(detail)


def mapping(raw: object, path: str, fields: str = "") -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(path)
    obj = cast(dict[str, Any], raw)
    check(all(isinstance(k, str) for k in cast(dict[object, object], raw)), path)
    if fields:
        check(not set(obj).difference(fields.split()), path + ": unknown field")
    return obj


def unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    check(len(items) == len(result), "Duplicate field")
    return result


def document(raw: bytes, size: int = LIMIT) -> dict[str, Any]:
    check(0 < len(raw) <= size, "Invalid size")
    try:
        return mapping(json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique), "Expected JSON object")
    except RecursionError as exc:
        raise ValueError("JSON nesting limit") from exc


def token(value: object, pattern: str = ID) -> str:
    if not isinstance(value, str) or not re.fullmatch(pattern, value, re.ASCII):
        raise ValueError("Invalid name or version")
    return value


def strings(value: object, path: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(path)
    return [token(i) for i in cast(list[object], value)]


def requirements(raw: object) -> dict[str, Any]:
    items = mapping(raw, "extensions")
    check(len(items) <= 32, "Too many extensions")
    for name, value in items.items():
        token(name, SERVICE)
        item = mapping(value, name, "api required config publish subscribe")
        for direction in ("publish", "subscribe"):
            topics = strings(item.get(direction, []), direction)
            check(len(topics) == len(set(topics)) <= 16, direction)
        token(item.get("api"), r"\^?" + VERSION)
        check(type(item.get("required", True)) is bool, name)
        config = mapping(item.get("config", {}), name)
        for field, setting in config.items():
            token(field)
            check((isinstance(setting, str) and len(setting) <= 256) or type(setting) in (int, bool), name)
    return items


def field_valid(spec: dict[str, Any], value: object) -> bool:
    if spec["type"] == "bool":
        return type(value) is bool
    if spec["type"] == "int":
        return type(value) is int and spec.get("min", -(2**53 - 1)) <= value <= spec.get("max", 2**53 - 1)
    return isinstance(value, str) and spec.get("min", 0) <= len(value) <= spec.get("max", 256)


def validate_field(field: str, options: object) -> None:
    if isinstance(options, list):
        check(strings(cast(list[object], options), field), "Expected at least one choice")
        return
    spec = mapping(options, field, "type min max default")
    kind = spec.get("type")
    check(kind in ("bool", "int", "text"), field)
    low, high = (0, 256) if kind == "text" else (-(2**53 - 1), 2**53 - 1)
    lower, upper = spec.get("min", low), spec.get("max", high)
    if "min" in spec or "max" in spec:
        check(kind != "bool" and type(lower) is int and type(upper) is int and low <= lower <= upper <= high, field)
    if "default" in spec:
        check(field_valid(spec, spec["default"]), field)


def settings(key: str, spec: dict[str, Any], need: dict[str, Any]) -> dict[str, Any]:
    fields = spec.get("fields", {})
    config: dict[str, Any] = dict(need.get("config", {}))
    check(set(config) <= set(fields), f"extensions.{key}.config")
    for field, rule in fields.items():
        if isinstance(rule, list):
            valid = config.get(field) in rule
        else:
            if field not in config and "default" in rule:
                config[field] = rule["default"]
            valid = field_valid(rule, config.get(field))
        check(valid, f"extensions.{key}.config.{field}")
    return config


def matches(actual: str, api: str) -> bool:
    if not api.startswith("^"):
        return api == actual
    want = tuple(map(int, api[1:].split(".")))
    have = tuple(map(int, actual.split(".")))
    n = 1 if want[0] else 2 if want[1] else 3
    return have[:n] == want[:n] and have >= want


@dataclass(frozen=True)
class Package:
    name: str
    version: str
    raw: bytes
    data: dict[str, Any]
    children: tuple[str, ...]
    program: Program | None
    recipe: Recipe | None = None

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.raw).hexdigest()

    @classmethod
    def parse(cls, raw: bytes, *, compile_program: bool = False) -> Package:
        from .kernel_python import Recipe, manifest
        from .kernel_dispatch import ORDERS, POLICIES, limits
        obj = mapping(manifest(raw), "kernel", "id version kernel_api order children routes default wasm provides formats adapters python requires imports checks timeout_ms decide needs limits fallback balance")
        limits(obj.get("limits", {}))
        hooks: set[str] = set()
        if "decide" in obj:
            hooks.add(token(obj["decide"]))
        for dependency, api in mapping(obj.get("needs", {}), "needs").items():
            token(dependency)
            token(api, r"\^?" + VERSION)
        name = token(obj.get("id"))
        version = token(obj.get("version"), VERSION)
        check(type(obj.get("kernel_api")) is int and obj["kernel_api"] == 1, "Expected kernel_api 1")
        children = tuple(strings(obj.get("children", []), "children"))
        check(len(children) == len(set(children)) <= 16 and name not in children, "Invalid children")
        check(obj.get("order", "parallel") in ORDERS, "order")
        if "balance" in obj:
            check(children and obj["balance"] in POLICIES and "decide" not in obj and "wasm" not in obj, "Invalid balance policy")
        routes = obj.get("routes", [])
        check(isinstance(routes, list) and len(cast(list[Any], routes)) <= 64, "routes")
        if children:
            check(obj.get("default") in children and "order" not in obj, "Controller needs a default child")
        else:
            check(not routes and "default" not in obj, "Routes require children")
        for entry in cast(list[object], routes):
            rule = mapping(entry, "route", "module event command format scope service to")
            check(rule.get("scope", "private") in ("private", "group", "unknown"), "scope")
            if "service" in rule:
                token(rule["service"], SERVICE)
            check(rule.get("to") in children and len(rule) > 1, "Invalid route")
            for key, arg in rule.items():
                check(isinstance(arg, str) and 0 < len(arg) <= 128, key)
            check(rule.get("event", "command") in EVENTS, "Invalid event")
        if "fallback" in obj:
            check(obj["fallback"] in children, "Fallback must be a child")
        exports: set[str] = set()
        if "wasm" in obj:
            check(isinstance(obj["wasm"], str), "wasm")
            check("decide" not in obj, "Choose one decision function")
            exports.add("route" if children else "schedule")
        adapters = strings(obj.get("adapters", []), "adapters")
        check(not adapters or adapters == ["loader"], "Expected loader adapter")
        services = mapping(obj.get("provides", {}), "provides")
        check(len(services) <= 24, "Too many services")
        for service, payload in services.items():
            token(service, SERVICE)
            check(not service.startswith("hotaru."), "Reserved namespace")
            spec = mapping(payload, service, "version fields methods events pipelines")
            token(spec.get("version"), VERSION)
            for field, options in mapping(spec.get("fields", {}), "fields").items():
                token(field)
                validate_field(field, options)
            events = mapping(spec.get("events", {}), "events")
            check(len(events) <= 16, "Too many events")
            for event, shape in events.items():
                token(event)
                schema = mapping(shape, event)
                check(0 < len(schema) <= 8, "Expected 1–8 event fields")
                for key, kind in schema.items():
                    token(key)
                    check(kind in ("text", "int", "bool"), "Unknown event field type")
            methods = mapping(spec.get("methods", {}), "methods")
            check((events or methods) and len(methods) <= 32, "methods")
            for method, operation in methods.items():
                token(method)
                check(isinstance(operation, str) and len(operation) <= 512, "method")
                if operation.startswith("py:"):
                    hooks.add(token(operation[3:]))
                elif operation.startswith("wasm:"):
                    exports.add(token(operation[5:]))
                else:
                    keys = set(re.findall(r"\{([a-z][a-z0-9_]*)\}", operation))
                    check(keys <= set(spec.get("fields", {})) | {"value"}, "Unknown template field")
            for pipeline, steps in mapping(spec.get("pipelines", {}), "pipelines").items():
                token(pipeline)
                check(isinstance(steps, list) and 1 <= len(cast(list[object], steps)) <= 12 and pipeline not in methods, "Invalid service pipeline")
                for step in cast(list[object], steps):
                    if isinstance(step, str) and step in methods:
                        continue
                    token(step, SERVICE + r"\." + ID)
        for fmt, payload in mapping(obj.get("formats", {}), "formats").items():
            token(fmt, SERVICE + r"@[1-9][0-9]{0,3}")
            adapter = mapping(payload, fmt, "suffix commands reply decode")
            check(fmt not in ("compat.loader@1", "hotaru.pack@1"), "Reserved format")
            token(adapter.get("suffix"), r"\.[a-z][a-z0-9]{0,15}")
            check(adapter["suffix"] not in (".hmod", ".hkernel", ".py", ".hpack"), "Reserved suffix")
            token(adapter.get("commands", "commands"))
            token(adapter.get("reply", "reply"))
            if "decode" in adapter:
                decoder = adapter["decode"]
                if isinstance(decoder, str) and decoder.startswith("py:"):
                    hooks.add(token(decoder[3:]))
                else:
                    exports.add(token(decoder))
        check(not exports or "wasm" in obj, "Missing program")
        program = None
        if exports and compile_program:
            from .kernel_program import Program
            program = Program(obj["wasm"], exports)
        return cls(name, version, raw, obj, children, program, Recipe.parse(obj, hooks))


class Graph:
    def __init__(self, packages: dict[str, Package], root: str) -> None:
        from .kernel_dispatch import Dispatcher
        self.workers: dict[str, Worker] = {}
        self.packages = packages
        self.root = root
        self.services: dict[str, tuple[Package, dict[str, Any]]] = {}
        self.adapters: dict[str, Package] = {}
        self.formats: dict[str, tuple[Package, dict[str, Any]]] = {}
        self.tree: list[tuple[int, str]] = []

        def add(name: str, depth: int, seen: set[str], active: bool) -> None:
            check(depth <= 6 and name not in seen, "Cycle, shared child or excessive depth")
            check(name in packages, f"Missing kernel {name}")
            seen.add(name)
            if active:
                self.tree.append((depth, name))
            for child in packages[name].children:
                add(child, depth + 1, seen, active)

        checked: set[str] = set()
        def dependencies(key: str, stack: set[str]) -> None:
            check(key not in stack, f"Cyclic dependency {key}")
            if key in checked:
                return
            pkg = packages[key]
            for dep, api in pkg.data.get("needs", {}).items():
                check(dep in packages and matches(packages[dep].version, api), f"{key} needs {dep} {api}")
                dependencies(dep, stack | {key})
            for child in pkg.children:
                dependencies(child, stack | {key})
            checked.add(key)

        for key in packages:
            add(key, 0, set(), False)
            dependencies(key, set())
        add(root, 0, set(), True)
        for pkg in packages.values():
            for adapter in pkg.data.get("adapters", []):
                check(adapter not in self.adapters, f"Conflicting adapter {adapter}")
                self.adapters[adapter] = pkg
            for field, registry in (("provides", self.services), ("formats", self.formats)):
                for key, value in mapping(pkg.data.get(field, {}), field).items():
                    check(key not in registry, f"Conflicting provider {key}")
                    registry[key] = (pkg, value)

        self.pipelines: dict[tuple[str, str], tuple[tuple[str, str], ...]] = {}

        def resolve(service: str, method: str) -> tuple[tuple[str, str], ...]:
            pair = service, method
            if pair in self.pipelines:
                return self.pipelines[pair]
            owner, spec = self.services[service]
            if method in spec.get("methods", {}):
                return (pair,)
            chain = spec.get("pipelines", {}).get(method)
            check(chain, f"Missing method {service}.{method}")
            steps: list[tuple[str, str]] = []
            for step in chain:
                target, _, fn = step.rpartition(".")
                if target:
                    check(target in self.services, f"Missing service {target}")
                    provider = self.services[target][0]
                    check(provider.name in owner.data.get("needs", {}), f"{owner.name} must declare needs.{provider.name}")
                    steps.extend(resolve(target, fn))
                else:
                    steps.append((service, fn))
                check(len(steps) <= 32, "Service pipeline exceeds 32 calls")
            self.pipelines[pair] = tuple(steps)
            return self.pipelines[pair]

        for name, (_, spec) in self.services.items():
            for method in spec.get("pipelines", {}):
                resolve(name, method)
        self.dispatcher = Dispatcher(self)

    def bind(self, extensions: dict[str, Any]) -> list[str]:
        bound: list[str] = []
        for key, need in extensions.items():
            pair = self.services.get(key)
            if pair is None or not matches(pair[1]["version"], need["api"]):
                check(not need.get("required", True), f"Missing {key} {need['api']}")
                continue
            settings(key, pair[1], need)
            for direction in ("publish", "subscribe"):
                check(set(need.get(direction, [])) <= set(pair[1].get("events", {})), f"Unknown {key} event")
            bound.append(key)
        return bound

    def call(self, extensions: dict[str, Any], name: str, method: str, value: object) -> str:
        check(name in self.bind(extensions), "Extension unavailable")
        pkg, spec = self.services[name]
        op = spec.get("methods", {}).get(method)
        if not isinstance(op, str) or not isinstance(value, str) or len(value) > 4096:
            raise ValueError("Invalid extension call")
        config = settings(name, spec, extensions[name])
        if op.startswith("py:"):
            raise ValueError("Python service requires asynchronous invocation")
        if op.startswith("wasm:"):
            if pkg.program is None:
                raise ValueError("Service not ready")
            return pkg.program.run(op[5:], {"value": value, "config": config})
        fields = {**config, "value": value}
        output = re.sub(r"\{([a-z][a-z0-9_]*)\}", lambda m: str(fields[m[1]]), op)
        check(len(output) <= 8192, "Result too large")
        return output

    def attach(self, runtime: Any, folder: Path, old: Graph | None = None) -> None:
        from .kernel_python import Worker
        for key, package in self.packages.items():
            if package.recipe:
                existing = old.workers.get(key) if old else None
                self.workers[key] = existing if existing and existing.package is package else Worker(runtime, folder, package)

    def retire(self, current: Graph | None = None) -> None:
        for key, worker in self.workers.items():
            if not current or current.workers.get(key) is not worker:
                worker.close()

    async def invoke(self, extensions: dict[str, Any], name: str, method: str, value: object) -> str:
        bound = self.bind(extensions)
        check(name in bound, "Extension unavailable")
        if not isinstance(value, str) or len(value) > 4096:
            raise ValueError("Invalid service input")
        chain = self.pipelines.get((name, method), ((name, method),))
        check(all(target in bound for target, _ in chain), "Undeclared pipeline extension")
        current = value
        for target, step in chain:
            check(len(current) <= 4096, "Pipeline input too large")
            pkg, spec = self.services[target]
            op = spec.get("methods", {}).get(step)
            if isinstance(op, str) and op.startswith("py:"):
                config = settings(target, spec, extensions[target])
                result = await self.workers[pkg.name].call(op[3:], {"value": current, "config": config})
                if not isinstance(result, str) or len(result) > 8192:
                    raise ValueError("Invalid service output")
                current = result
            else:
                current = self.call(extensions, target, step, current)
        return current

    def route(self, module: str, event: str, command: str, fmt: str = "") -> tuple[str, str]:
        path, order = self.trace(module, event, command, fmt)
        return path[-1], order

    def trace(self, module: str, event: str, command: str, fmt: str = "") -> tuple[list[str], str]:
        from .kernel_dispatch import ORDERS, matches_rule
        path = [self.root]
        meta = {"module": module, "event": event, "command": command, "format": fmt, "scope": "unknown"}
        pkg = self.packages[self.root]
        while pkg.children:
            choice = pkg.data["default"]
            if pkg.program:
                choice = pkg.program.run("route", meta)
            else:
                for rule in pkg.data.get("routes", []):
                    if matches_rule(rule, meta, []):
                        choice = rule["to"]
                        break
            check(choice in pkg.children, "Invalid route result")
            path.append(choice)
            pkg = self.packages[choice]
        order = pkg.program.run("schedule", meta) if pkg.program else pkg.data.get("order", "parallel")
        check(order in ORDERS, "Invalid schedule")
        return path, order


def bundled(name: str) -> Package:
    check(name in (*BUILTINS, "compat"), "Unknown bundled kernel")
    root = Path(__file__).resolve().parent
    folder = root / "kernels" if (root / "kernels").is_dir() else root.parent / "kernels"
    package = Package.parse((folder / name / (name + ".hkernel")).read_bytes())
    check(package.name == name, "Bundled kernel ID mismatch")
    return package


def builtins() -> dict[str, Package]:
    return {name: bundled(name) for name in BUILTINS}


def unpack(raw: object, *, compile_program: bool) -> dict[str, Package]:
    items = mapping(raw, "packages")
    check(len(items) <= 24, "Too many packages")
    result: dict[str, Package] = {}
    for name, content in items.items():
        if not isinstance(content, str) or name in BUILTINS:
            raise ValueError("Invalid kernel package")
        pkg = Package.parse(content.encode(), compile_program=compile_program)
        check(name == pkg.name, "Kernel ID mismatch")
        result[name] = pkg
    return result


def sources(graph: Graph) -> dict[str, str]:
    return {name: pkg.raw.decode() for name, pkg in graph.packages.items() if name not in BUILTINS}


@dataclass(frozen=True)
class Profile:
    name: str
    raw: bytes
    members: dict[str, Package]

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.raw).hexdigest()

    @classmethod
    def parse(cls, raw: bytes, *, compile_program: bool = False) -> Profile:
        obj = mapping(document(raw, STORE_LIMIT), "profile", "format root packages")
        check(obj.get("format") == PROFILE_FORMAT, "Expected hotaru.kernels@1")
        members = unpack(obj.get("packages"), compile_program=compile_program)
        root = token(obj.get("root"))
        Graph({**builtins(), **members}, root)
        return cls(root, raw, members)

    @staticmethod
    def export(graph: Graph) -> bytes:
        raw = json.dumps({"format": PROFILE_FORMAT, "root": graph.root, "packages": sources(graph)}, ensure_ascii=False, separators=(",", ":")).encode()
        check(len(raw) <= STORE_LIMIT, "Profile too large")
        return raw


class Microkernel:
    def __init__(self, runtime: Any, home: Path) -> None:
        from .kernel_events import EventBus
        self.events = EventBus(self)
        self.runtime = runtime
        self.path = home / "kernels" / "installed.json"
        self.graph = Graph(builtins(), "photo")
        self.previous: dict[str, bytes] = {}
        self.generation = 0
        self.active = 0
        self.changing = False
        self.idle = asyncio.Event()
        self.idle.set()
        self.ready = asyncio.Event()
        self.ready.set()
        self.queues: dict[tuple[str, str, object], tuple[asyncio.Lock, int]] = {}
        self.fault = ""
        self.closed = False
        legacy = home / "cores" / "installed.json"
        source = self.path if self.path.exists() else legacy
        if source.exists():
            try:
                check(source.stat().st_size <= STORE_LIMIT, "Storage limit")
                data = document(source.read_bytes(), STORE_LIMIT)
                packages = dict(self.graph.packages)
                stored = unpack(data["packages"], compile_program=True)
                packages.update(stored)
                graph = Graph(packages, token(data["root"]))
                previous: dict[str, bytes] = {}
                for key, content in mapping(data.get("previous", {}), "previous").items():
                    check(key in stored and Package.parse(content.encode()).name == key, "Invalid rollback package")
                    previous[key] = content.encode()
                self.graph = graph
                self.previous = previous
            except Exception:
                self.fault = "Recovery · Photo"
                log.error("Invalid kernel store. Using Photo.")
            else:
                if source == legacy:
                    try:
                        self.save(graph, previous)
                    except (OSError, ValueError):
                        self.fault = "Kernel migration pending"
                        log.warning("Using previous kernel storage until migration succeeds.")
                    else:
                        try:
                            legacy.unlink()
                            legacy.parent.rmdir()
                        except OSError:
                            pass

        self.graph.attach(runtime, self.path.parent)

    def close(self) -> None:
        self.closed = True
        self.graph.retire()

    def plan(self, action: str, name: str, raw: bytes = b"", *, compile_program: bool = False) -> Graph:
        packages = dict(self.graph.packages)
        root = self.graph.root
        token(name)
        if action in ("install", "reload", "rollback"):
            if action == "rollback":
                check(name in packages and raw == self.previous.get(name), "No previous version")
            if action == "reload":
                check(name in packages and raw == packages[name].raw, "Package changed")
            check(name not in BUILTINS, "Built-in kernel")
            pkg = Package.parse(raw, compile_program=compile_program)
            check(pkg.name == name, "Package changed")
            packages[name] = pkg
            check(len(packages) <= 24 + len(BUILTINS), "Too many packages")
            if action == "install":
                root = name
        elif action == "import":
            profile = Profile.parse(raw, compile_program=compile_program)
            check(name == profile.name, "Profile changed")
            packages.update(profile.members)
            check(len(packages) <= 24 + len(BUILTINS), "Too many packages")
            root = name
        elif action == "remove":
            check(name not in BUILTINS and name in packages, "Cannot remove kernel")
            parents = [key for key, entry in packages.items() if name in entry.children]
            check(not parents, f"{name} ← {', '.join(parents)}")
            del packages[name]
            if root == name:
                root = "photo"
        elif action == "use":
            root = name
        else:
            raise ValueError("Invalid action")
        return Graph(packages, root)

    def revisions(self, graph: Graph) -> dict[str, bytes]:
        previous = {k: data for k, data in self.previous.items() if k in graph.packages}
        for key, package in graph.packages.items():
            old = self.graph.packages.get(key)
            if old and key not in BUILTINS and old.raw != package.raw:
                previous[key] = old.raw
        return previous

    def validate_modules(self, graph: Graph) -> list[str]:
        affected: list[str] = []
        for active in self.runtime.modules.items():
            manifest = active.loaded.manifest
            module_id = str(manifest.module_id)
            try:
                after = graph.bind(manifest.extensions)
            except ValueError as exc:
                raise ValueError(f"{module_id} · {exc}") from exc
            before = self.graph.bind(manifest.extensions)
            if before != after or any(self.graph.services[k][0].raw != graph.services[k][0].raw for k in before):
                affected.append(module_id)
        return affected

    @staticmethod
    def encode(graph: Graph, previous: dict[str, bytes]) -> bytes:
        raw = json.dumps({"root": graph.root, "packages": sources(graph), "previous": {key: data.decode() for key, data in previous.items()}}, ensure_ascii=False, separators=(",", ":")).encode()
        check(len(raw) <= STORE_LIMIT, "Storage limit")
        return raw

    def save(self, graph: Graph, previous: dict[str, bytes]) -> None:
        raw = self.encode(graph, previous)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, path = tempfile.mkstemp(dir=self.path.parent)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(raw)
                file.flush()
                os.fsync(file.fileno())
            os.replace(path, self.path)
        finally:
            Path(path).unlink(missing_ok=True)

    async def switch(self, generation: int, action: str, name: str, raw: bytes) -> None:
        check(not self.closed and generation == self.generation and not self.changing, "Stale request")
        self.changing = True
        graph = None
        try:
            graph = await asyncio.to_thread(self.plan, action, name, raw, compile_program=True)
            graph.attach(self.runtime, self.path.parent, self.graph)
            for key, worker in graph.workers.items():
                if self.graph.workers.get(key) is worker:
                    continue
                await worker.start()
                for case in graph.packages[key].data.get("checks", []):
                    actual = await worker.call(case["function"], case["input"])
                    check(type(actual) is type(case["expect"]) and actual == case["expect"], f"{key} check failed")
                pkg = graph.packages[key]
                if "decide" in pkg.data:
                    from .kernel_dispatch import ORDERS
                    decision = await graph.dispatcher.decide(pkg, {"module": "probe", "command": "probe", "event": "command", "format": "", "scope": "unknown"}, None, [], False)
                    check(decision in (pkg.children or ORDERS), f"{key} invalid decision")
            selected = {k for _, k in graph.tree}
            for key, pkg in graph.packages.items():
                if pkg.program and (key in selected or pkg is not self.graph.packages.get(key)):
                    trial = Graph(graph.packages, key)
                    trial.route("probe", "command", "probe")
            check(not self.closed and generation == self.generation, "Stale request")
            self.ready.clear()
            await asyncio.wait_for(self.idle.wait(), 8)
            self.validate_modules(graph)
            check(not self.closed and generation == self.generation, "Stale request")
            previous = self.revisions(graph)
            self.save(graph, previous)
            self.previous = previous
            self.events.queues.clear()
            old = self.graph
            self.graph = graph
            old.retire(graph)
            self.generation += 1
            self.fault = ""
        finally:
            if graph is not None and graph is not self.graph:
                graph.retire(self.graph)
            self.ready.set()
            self.changing = False

    def manifest(self, module: str) -> Any:
        active = self.runtime.modules.get(module)
        if active is None:
            raise ValueError("Module not active")
        return active.loaded.manifest

    @asynccontextmanager
    async def enter(self, module: str, event: str, command: str, chat: object) -> AsyncGenerator[None, None]:
        await self.ready.wait()
        check(not self.closed, "Kernel is stopped")
        check(self.active < 1024, "Kernel queue full")
        graph = self.graph
        manifest = self.manifest(module)
        services = graph.bind(manifest.extensions)
        self.active += 1
        self.idle.clear()
        try:
            try:
                path, order = await graph.dispatcher.select(module, event, command, manifest.source_format, chat, services)
            except Exception:
                if self.graph is graph:
                    self.fault = f"{graph.root} → Photo"
                    self.graph = Graph(graph.packages, "photo")
                    self.graph.attach(self.runtime, self.path.parent, graph)
                    self.events.queues.clear()
                    self.generation += 1
                    try:
                        self.save(self.graph, self.previous)
                    except (OSError, ValueError):
                        log.error("Could not persist fallback to Photo.")
                graph = self.graph
                path, order = ["photo"], "parallel"
            if order == "parallel":
                async with graph.dispatcher.slot(path, None):
                    yield
                return
            scope = {"per_chat": chat, "per_module": module, "serial": None,
                     "per_chat_module": (chat, module), "per_command": (module, command)}[order]
            key = (path[-1], order, scope)
            lock, count = self.queues.get(key, (asyncio.Lock(), 0))
            self.queues[key] = (lock, count + 1)
            try:
                async with graph.dispatcher.slot(path, lock):
                    yield
            finally:
                count = self.queues[key][1] - 1
                if count:
                    self.queues[key] = (lock, count)
                else:
                    del self.queues[key]
        finally:
            self.active -= 1
            if not self.active:
                self.idle.set()
