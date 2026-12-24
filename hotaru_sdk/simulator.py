from __future__ import annotations

import asyncio
import shlex
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace as Obj
from typing import Any

from .bundle import build, files


class Simulator:
    def __init__(self, home: Path, language: str, chat: int):
        from hotaru.callbacks import CallbackRouter
        from relay.sandbox import ModuleSandbox

        self.home = home
        self.chat = chat
        self.language = language
        self.state: dict[str, Any] = {}
        self.output: list[str] = []
        config = Obj(
            state_path=home / "db",
            session_name="simulator",
            session_dir=home,
            sandbox="portable",
            prefix=".",
        )
        self.runtime = Obj(
            config=config,
            kernel=Obj(owner_id=42),
            cap_host=self,
            started_at=time.monotonic(),
        )
        self.runtime.callbacks = CallbackRouter()
        self.sandbox = ModuleSandbox(self.runtime)
        self.loaded: Any = None
        self.buttons: list[dict[str, Any]] = []
        self.context = Obj(
            config=Obj(schema={}),
            version="1",
            i18n=Obj(language=language),
            respond=self.respond,
            retarget=lambda *_: None,
        )

    async def call(self, module: str, capability: str, data: dict[str, Any]) -> Any:
        if (
            not self.loaded
            or capability != "state"
            or capability not in self.loaded.manifest.capabilities
        ):
            raise PermissionError(f"Simulator does not provide {capability}")
        op, key = data["op"], data.get("key", "")
        if op == "get":
            return self.state.get(key)
        if op == "set":
            self.state[key] = data["value"]
        elif op == "delete":
            self.state.pop(key, None)
        elif op == "keys":
            return list(self.state)
        return None

    async def respond(self, text: str, **kwargs: Any) -> None:
        self.output.append(str(text))
        self.buttons = [btn for row in kwargs.get("buttons", []) for btn in row]
        print(text)
        if self.buttons:
            print(" · ".join(f"{n} {b['text']}" for n, b in enumerate(self.buttons, 1)))

    async def start(self, path: Path) -> None:
        from hotaru.modules import HmodLoader
        from hotaru.config import ConfigSchema
        from relay.sandbox import ModuleSandbox

        module = HmodLoader().load(path)
        manifest = module.manifest
        staged = ModuleSandbox(self.runtime)
        try:
            await staged.prepare_sdk(manifest.module_id, module.bundle)
            await staged.start_module(
                manifest.module_id, module.source, list(manifest.commands)
            )
        except BaseException:
            staged.stop_all()
            raise
        await self.close()
        self.sandbox, self.loaded = staged, module
        schema = ConfigSchema.from_manifest(manifest.config_schema)
        self.context.config = Obj(schema=schema, get=lambda k: schema[k].default)
        self.context.version = manifest.version
        if manifest.rise:
            await self.invoke(manifest.rise, "lifecycle", manifest.rise, "")

    async def invoke(self, name: str, event: str, target: str, raw: str) -> Any:
        payload = {
            "source": event,
            "chat_id": self.chat,
            "message_id": 1,
            "raw_args": raw,
            "text": raw,
            "query": raw,
        }
        return await self.sandbox.call(
            self.loaded.manifest.module_id,
            name,
            shlex.split(raw),
            payload,
            source=Obj(from_id=42, chat_id=self.chat, out=True),
            target=target,
            context=self.context,
        )

    async def execute(self, line: str) -> None:
        name, _, raw = line.strip().partition(" ")
        name = name.removeprefix(".")
        m = self.loaded.manifest
        if name == ":message":
            for watcher in m.watchers:
                await self.invoke(watcher, "new", "watcher_" + watcher, raw)
            return
        if name == ":press":
            if not raw.isdecimal() or not 1 <= int(raw) <= len(self.buttons):
                raise ValueError("Unknown button")
            btn = self.buttons[int(raw) - 1]
            cb = Obj(
                actor=42,
                chat_id=self.chat,
                message_id=1,
                respond=self.respond,
                edit=self.respond,
            )
            await self.sandbox.make_sandbox_cb(m.module_id, btn["_action_id"])(
                cb, btn.get("_payload")
            )
            return
        if name in (":task", ":inline", ":bot"):
            event = name[1:]
            key, _, text = raw.partition(" ")
            if key not in getattr(
                m,
                {"task": "tasks", "inline": "inline_commands", "bot": "bot_commands"}[
                    event
                ],
            ):
                raise ValueError("Unknown handler")
            result = await self.invoke(key, event, event + "_" + key, text)
        else:
            key = m.aliases.get(name, name)
            if key not in m.commands:
                raise ValueError("Commands: " + ", ".join(m.commands))
            result = await self.invoke(key, "new", "command_" + key, raw)
        if result is not None:
            print(result)

    async def close(self) -> None:
        try:
            if self.loaded and self.loaded.manifest.fade:
                await self.invoke(
                    self.loaded.manifest.fade,
                    "lifecycle",
                    self.loaded.manifest.fade,
                    "",
                )
        finally:
            self.sandbox.stop_all()
            self.loaded = None


async def simulate(
    root: Path, command: str | None, language: str, chat: int, dev: bool
) -> None:
    def signature():
        return [(rel, path.stat().st_mtime_ns, size) for path, rel, size in files(root)]

    with tempfile.TemporaryDirectory() as home:
        sim = Simulator(Path(home), language, chat)
        try:
            await sim.start(build(root))
            stamp = signature()
            if command:
                await sim.execute(command)
                return
            print("Simulator · :quit to exit")
            while True:
                try:
                    line = await asyncio.to_thread(input, "> ")
                except EOFError:
                    break
                if line == ":quit":
                    break
                try:
                    if dev and signature() != stamp:
                        await sim.start(build(root))
                        stamp = signature()
                        print("Reloaded")
                    if line:
                        await sim.execute(line)
                except Exception as exc:
                    print(str(exc), file=sys.stderr)
        finally:
            await sim.close()
