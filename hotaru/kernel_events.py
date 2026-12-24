from __future__ import annotations

from collections import deque
from typing import Any

from .microkernel import SERVICE, check, mapping, token


class EventBus:
    def __init__(self, core: Any) -> None:
        self.core = core
        self.sequence = 0
        self.queues: dict[tuple[str, str, str], deque[dict[str, Any]]] = {}

    def forget(self, module: str) -> None:
        for key in list(self.queues):
            if key[0] == module:
                del self.queues[key]

    def dispatch(self, module: str, request: dict[str, Any]) -> Any:
        from relay.denylist import kernel_private

        service = token(request.get("name"), SERVICE)
        event = token(request.get("event"))
        op = request.get("op")
        check(op in ("emit", "receive", "peek", "ack"), "Invalid event operation")
        graph = self.core.graph
        manifest = self.core.manifest(module)
        check(service in graph.bind(manifest.extensions), "Service unavailable")
        need = manifest.extensions[service]
        schema = graph.services[service][1].get("events", {}).get(event)
        check(schema is not None, "Unknown event")
        if op in ("receive", "peek", "ack"):
            check(event in need.get("subscribe", []), "Subscription unavailable")
            queue = self.queues.get((module, service, event))
            if op == "ack":
                ident = request.get("id")
                if type(ident) is not int or not queue or queue[0]["id"] != ident:
                    raise ValueError("Stale event acknowledgement")
                queue.popleft()
                return True
            if not queue:
                return None
            entry = queue[0] if op == "peek" else queue.popleft()
            return {**entry, "data": dict(entry["data"])}
        check(event in need.get("publish", []), "Publication unavailable")
        fields = mapping(request.get("data"), "data")
        check(set(fields) == set(schema) and not kernel_private(fields), "Invalid event payload")
        for key, kind in schema.items():
            value = fields[key]
            if kind == "text":
                check(isinstance(value, str) and len(value) <= 256, key)
            elif kind == "int":
                check(type(value) is int and abs(value) < 2 ** 53, key)
            else:
                check(type(value) is bool, key)
        targets: list[tuple[str, str, str]] = []
        for active in self.core.runtime.modules.items():
            target = active.loaded.manifest
            declaration = target.extensions.get(service)
            if declaration and event in declaration.get("subscribe", []) and service in graph.bind(target.extensions):
                targets.append((target.module_id, service, event))
        check(sum(map(len, self.queues.values())) + len(targets) <= 512, "Event capacity reached")
        check(all(len(self.queues.get(k, ())) < 32 for k in targets), "Subscriber queue full")
        self.sequence += 1
        for k in targets:
            self.queues.setdefault(k, deque()).append({"id": self.sequence, "sender": module, "data": dict(fields)})
        return self.sequence


class Extensions:
    def __init__(self, runtime: Any, module: str) -> None:
        self.runtime = runtime
        self.module = module

    def has(self, name: str) -> bool:
        core = self.runtime.microkernel
        return bool(core and name in core.graph.bind(core.manifest(self.module).extensions))

    async def call(self, name: str, method: str, value: str) -> str:
        core = self.runtime.microkernel
        return await core.graph.invoke(core.manifest(self.module).extensions, name, method, value)

    async def emit(self, name: str, event: str, data: dict[str, Any]) -> int:
        return await self.runtime.cap_host.call(self.module, "events", {"op": "emit", "name": name, "event": event, "data": data})

    async def receive(self, name: str, event: str) -> dict[str, Any] | None:
        return await self.runtime.cap_host.call(self.module, "events", {"op": "receive", "name": name, "event": event})

    async def peek(self, name: str, event: str) -> dict[str, Any] | None:
        return await self.runtime.cap_host.call(self.module, "events", {"op": "peek", "name": name, "event": event})

    async def ack(self, name: str, event: str, ident: int) -> bool:
        return await self.runtime.cap_host.call(self.module, "events", {"op": "ack", "name": name, "event": event, "id": ident})
