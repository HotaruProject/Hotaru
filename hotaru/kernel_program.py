from __future__ import annotations

import base64
import json
from typing import Any

import wasmtime as wm


class Program:
    def __init__(self, encoded: str, methods: set[str]) -> None:
        data = base64.b64decode(encoded, validate=True)
        if not data.startswith(b"\0asm") or len(data) > 131072:
            raise ValueError("Invalid WebAssembly binary")
        config = wm.Config()
        config.consume_fuel = True
        config.wasm_threads = False
        config.wasm_multi_memory = False
        config.wasm_memory64 = False
        config.parallel_compilation = False
        self.engine = wm.Engine(config)
        self.module = wm.Module(self.engine, data)
        if self.module.imports:
            raise ValueError("Kernel programs cannot import host functions")
        exports = {item.name: item.type for item in self.module.exports}
        if not isinstance(exports.get("memory"), wm.MemoryType):
            raise ValueError("Missing memory")
        for name in methods:
            signature = exports.get(name)
            if not isinstance(signature, wm.FuncType) or [str(t) for t in signature.params] != ["i32", "i32"] or [str(t) for t in signature.results] != ["i64"]:
                raise ValueError(f"{name} must have signature (i32, i32) -> i64")
        with self.store() as store:
            self.instance(store)

    def store(self) -> wm.Store:
        store = wm.Store(self.engine)
        store.set_limits(memory_size=2097152, table_elements=1024, instances=1, tables=1, memories=1)
        store.set_fuel(500000)
        return store

    def instance(self, store: wm.Store) -> wm.Instance:
        return wm.Instance(store, self.module, [])

    def run(self, name: str, data: dict[str, Any]) -> str:
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        if len(raw) > 32768:
            raise ValueError("Kernel input too large")
        with self.store() as store:
            exports = self.instance(store).exports(store)
            memory = exports["memory"]
            fn = exports[name]
            if not isinstance(memory, wm.Memory) or not isinstance(fn, wm.Func):
                raise ValueError("Invalid kernel exports")
            position = memory.data_len(store) - len(raw)
            if position < 0:
                raise ValueError("Kernel input does not fit")
            memory.write(store, raw, position)
            result = fn(store, position, len(raw))
            if not isinstance(result, int):
                raise ValueError("Invalid kernel result")
            offset, size = result >> 32, result & 0xffffffff
            if offset < 0 or size > 8192 or offset + size > memory.data_len(store):
                raise ValueError("Invalid kernel output buffer")
            return memory.read(store, offset, offset + size).decode("utf-8")
