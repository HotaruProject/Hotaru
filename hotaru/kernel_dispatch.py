from __future__ import annotations

import asyncio
import hashlib
import math
import time
from collections import deque
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any

from .microkernel import check, mapping

if TYPE_CHECKING:
    from .microkernel import Graph, Package

ORDERS = ("parallel", "serial", "per_chat", "per_module", "per_command", "per_chat_module")
POLICIES = ("round_robin", "least_busy", "sticky_chat")


def limits(raw: object) -> dict[str, Any]:
    obj = mapping(raw, "limits", "concurrency capacity wait_ms rate burst")
    for key, value in obj.items():
        maximum = 60000 if key == "wait_ms" else 1024
        check(type(value) is int and 1 <= value <= maximum, f"Invalid limit {key}")
    check("burst" not in obj or "rate" in obj, "burst requires rate")
    check(obj.get("concurrency", 1) <= obj.get("capacity", 1024), "capacity below concurrency")
    return obj


def matches_rule(rule: dict[str, Any], meta: dict[str, str], services: list[str]) -> bool:
    for key in ("event", "format", "scope"):
        if key in rule and rule[key] != meta[key]:
            return False
    if "service" in rule and rule["service"] not in services:
        return False
    return all(fnmatchcase(meta[key], rule[key]) for key in ("module", "command") if key in rule)


class Lane:
    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.gate = asyncio.Semaphore(spec.get("concurrency", 1024))
        self.load = self.running = self.done = self.failed = self.rejected = self.fallbacks = 0
        self.rate: int = spec.get("rate", 0)
        self.burst: int = spec.get("burst", self.rate)
        self.tokens: float = self.burst
        self.stamp = time.monotonic()
        self.durations: deque[float] = deque(maxlen=256)

    def admit(self, now: float) -> None:
        if self.load >= self.spec.get("capacity", 1024):
            self.rejected += 1
            raise ValueError("Kernel queue full")
        if self.rate:
            self.tokens = min(self.burst, self.tokens + (now - self.stamp) * self.rate)
            self.stamp = now
            if self.tokens < 1:
                self.rejected += 1
                raise ValueError("Kernel rate limit")

    def stats(self) -> dict[str, int]:
        times = sorted(self.durations)
        return {
            "running": self.running, "waiting": self.load - self.running, "done": self.done,
            "failed": self.failed, "rejected": self.rejected, "fallbacks": self.fallbacks,
            "p95_ms": round(times[math.ceil(len(times) * .95) - 1] * 1000) if times else 0,
        }


class Dispatcher:
    def __init__(self, graph: Graph) -> None:
        self.graph = graph
        self.lanes = {name: Lane(pkg.data.get("limits", {})) for name, pkg in graph.packages.items()}
        self.positions: dict[str, int] = {}
        self.paths: dict[str, list[str]] = {}
        stack: list[str] = []
        self.dynamic = False
        for depth, name in graph.tree:
            stack[depth:] = [name]
            self.paths[name] = list(stack)
            data = graph.packages[name].data
            if any(k in data for k in ("decide", "fallback", "balance")) or any("scope" in rule or "service" in rule for rule in data.get("routes", [])):
                self.dynamic = True

    def balance(self, pkg: Package, chat: object, advance: bool) -> str:
        policy = pkg.data.get("balance")
        if not policy:
            return str(pkg.data["default"])
        if policy == "least_busy":
            return min(pkg.children, key=lambda name: self.lanes[name].load)
        if policy == "sticky_chat":
            if chat is None:
                return str(pkg.data["default"])
            n = int.from_bytes(hashlib.blake2b(str(chat).encode(), digest_size=8).digest(), "big")
        else:
            n = self.positions.get(pkg.name, 0)
            if advance:
                self.positions[pkg.name] = (n + 1) % len(pkg.children)
        return pkg.children[n % len(pkg.children)]

    async def decide(self, pkg: Package, meta: dict[str, str], chat: object, services: list[str], advance: bool) -> str:
        if "decide" in pkg.data:
            output = await self.graph.workers[pkg.name].call(pkg.data["decide"], {
                **meta, "services": services,
                "children": {key: self.lanes[key].stats() for key in pkg.children},
            })
            if not isinstance(output, str):
                raise ValueError("Expected a scheduling decision")
            return output
        if pkg.program:
            return pkg.program.run("route" if pkg.children else "schedule", meta)
        if not pkg.children:
            return str(pkg.data.get("order", "parallel"))
        for rule in pkg.data.get("routes", []):
            if matches_rule(rule, meta, services):
                return str(rule["to"])
        return self.balance(pkg, chat, advance)

    async def select(self, module: str, event: str, command: str, fmt: str, chat: object, services: list[str], *, advance: bool = True) -> tuple[list[str], str]:
        if not self.dynamic:
            name, order = self.graph.route(module, event, command, fmt)
            return self.paths[name], order
        meta = {"module": module, "event": event, "command": command, "format": fmt,
                "scope": "private" if isinstance(chat, int) and chat > 0 else "group" if isinstance(chat, int) and chat < 0 else "unknown"}

        async def visit(key: str) -> tuple[list[str], str]:
            pkg = self.graph.packages[key]
            result = ""
            try:
                result = await self.decide(pkg, meta, chat, services, advance)
                if not pkg.children:
                    check(result in ORDERS, "Invalid schedule")
                    return self.paths[key], result
                check(result in pkg.children, "Invalid route")
                return await visit(result)
            except Exception:
                recovery = pkg.data.get("fallback")
                if not recovery or recovery == result:
                    raise
                if advance:
                    self.lanes[key].fallbacks += 1
                return await visit(recovery)

        return await visit(self.graph.root)

    @asynccontextmanager
    async def slot(self, path: list[str], lock: asyncio.Lock | None) -> AsyncGenerator[None, None]:
        lanes = [self.lanes[k] for k in path]
        now = time.monotonic()
        for lane in lanes:
            lane.admit(now)
        for lane in lanes:
            lane.load += 1
            if lane.rate:
                lane.tokens -= 1
        gates: list[asyncio.Lock | asyncio.Semaphore] = [lane.gate for lane in reversed(lanes)]
        if lock:
            gates.insert(0, lock)
        acquired: list[asyncio.Lock | asyncio.Semaphore] = []
        waits = [lane.spec["wait_ms"] for lane in lanes if "wait_ms" in lane.spec]
        try:
            for gate in gates:
                if waits and gate.locked():
                    try:
                        await asyncio.wait_for(gate.acquire(), now + min(waits) / 1000 - time.monotonic())
                    except asyncio.TimeoutError as exc:
                        for lane in lanes:
                            lane.rejected += 1
                        raise ValueError("Kernel queue deadline exceeded") from exc
                else:
                    await gate.acquire()
                acquired.append(gate)
            for lane in lanes:
                lane.running += 1
            try:
                yield
            except BaseException:
                for lane in lanes:
                    lane.failed += 1
                raise
            else:
                for lane in lanes:
                    lane.done += 1
            finally:
                for lane in lanes:
                    lane.running -= 1
                    lane.durations.append(time.monotonic() - now)
        finally:
            for gate in reversed(acquired):
                gate.release()
            for lane in lanes:
                lane.load -= 1
