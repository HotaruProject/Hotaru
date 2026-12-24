from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock

from goygram.types.kbd import kbd_to_tl
from goygram.types.obj import Obj as Update

from hotaru import HmodLoader, ModuleManager
from hotaru.kernel_formats import convert
from hotaru.kernel_panel import KernelPanel
from hotaru.microkernel import Microkernel, Package
from hotaru.modules import ModuleStager
from hotaru.runtime import Runtime
from relay.inline import InlineManager
from relay.sandbox import ModuleSandbox

EXAMPLES = Path(__file__).resolve().parent.parent / "examples" / "kernels"


class Integration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.clock = 1.0
        self.messages = []
        self.state = {}

        async def send(peer, text, **kwargs):
            self.messages.append((peer, text, kwargs))
            return {"_": "updateShortSentMessage", "id": len(self.messages)}

        async def cap(module, key, data):
            self.assertEqual(key, "state")
            handle = module, data["key"]
            if data["op"] == "set":
                self.state[handle] = data["value"]
            return self.state.get(handle)

        self.bot = Obj(send_msg=send, edit_msg=AsyncMock(), mt=Obj(), bot=None, mt_req=AsyncMock())
        runtime = self.runtime = Obj(
            app=Obj(session=Obj(self_id=77)), inline=Obj(bot_app=self.bot),
            config=Obj(state_path=self.home / "db", session_dir=self.home, session_name="test", prefix=".", sandbox="portable"),
            kernel=Obj(parser=Obj(prefix=".")), cap_host=Obj(call=cap), started_at=time.monotonic(),
            language=lambda: "ru", modules=ModuleManager(), stager=ModuleStager(), state=Obj(), _unload_tasks={},
        )
        self.core = runtime.microkernel = Microkernel(runtime, self.home)
        self.panel = runtime.kernel_panel = KernelPanel(runtime, self.core, lambda: self.clock)
        self.addAsyncCleanup(self.panel.close)

    async def install(self, name):
        await self.core.switch(self.core.generation, "install", name, (EXAMPLES / (name + ".hkernel")).read_bytes())

    async def run_module(self, file, args, replies):
        async def capture(candidate, caller_id):
            self.assertEqual(caller_id, "catalyst")
            return candidate, "accepted"

        source = (EXAMPLES / file).read_text()
        self.runtime._load_candidate = capture
        module, _ = await Runtime.load_module(self.runtime, source, caller_id="catalyst")
        self.assertEqual(module.manifest.original_source, source)
        mid = module.manifest.module_id
        self.runtime.modules.get = lambda _: Obj(loaded=module)
        context = Obj(config=Obj(schema={}), version="1", i18n=Obj(language="ru"), respond=AsyncMock(return_value=None), retarget=Mock())
        sandbox = ModuleSandbox(self.runtime)
        command = module.manifest.commands[0]
        try:
            await sandbox.start_module(mid, module.source, list(module.manifest.commands))
            for expected in replies:
                await asyncio.wait_for(sandbox.call(
                    mid, command, args.split(), {"source": "new", "chat_id": 1, "raw_args": args},
                    target="command_" + command, source=Obj(from_id=77), context=context,
                ), 10)
                self.assertEqual(context.respond.await_args.args[0], expected)
            self.assertEqual(context.respond.await_count, len(replies))
        finally:
            sandbox.stop_all()
        return module.manifest

    async def test_loader_modules(self):
        with self.assertRaisesRegex(ValueError, "compat"):
            await Runtime.load_module(self.runtime, (EXAMPLES / "greet.py").read_text())
        await self.install("compat")
        manifest = await self.run_module("greet.py", "A & B", ["Привет, A &amp; B!"])
        self.assertEqual(manifest.aliases, {"hi": "greet"})
        self.assertEqual(manifest.version, "1.1.0")
        self.assertEqual(self.core.graph.route("greet", "command", "greet", manifest.source_format), ("xray", "per_chat"))
        counter = await self.run_module("counter.py", "", ["1", "2"])
        self.assertEqual(counter.capabilities, ("state",))

    async def test_flow_and_pack(self):
        await self.install("studio")
        await self.run_module("badge.flow", "17", ["case #17"])
        await self.run_module("echo.hpack", "Hello!", ["Hello!"])

    async def test_validation(self):
        await self.install("compat")
        greet = (EXAMPLES / "greet.py").read_text()
        for source in (greet.replace("loader.command", "loader.unrestricted"), greet.replace("utils.answer", "self.client.send_message"), greet.replace("async def greet", "async def kernel"), "import sys\n" + greet):
            with self.assertRaises(ValueError):
                convert(self.core.graph, source)
        pack = json.loads((EXAMPLES / "echo.hpack").read_text())
        with self.assertRaises(ValueError):
            convert(self.core.graph, json.dumps(dict(pack, kernel_api=2)))
        await self.install("studio")
        flow = (EXAMPLES / "badge.flow").read_text()
        for invalid in (flow.replace("lab.badge.render", "other.api.render"), flow.replace("say", "post")):
            with self.assertRaises(ValueError):
                convert(self.core.graph, invalid)

    async def press(self, keyboard, label, msg=1, owner=77):
        self.assertIsNotNone(kbd_to_tl(keyboard))
        data = next(b["callback_data"] for row in keyboard["inline_keyboard"] for b in row if label in b["text"])
        update = Update("mt", dict(kind="cb", data=data, from_id=owner, chat_id=77, msg_id=msg, query_id=5), self.bot)
        await InlineManager._dispatch_callback(Obj(runtime=self.runtime), update)

    async def test_menu_to_approval(self):
        await self.panel.command(None, "kernel", "")
        menu = self.messages[-1][2]
        self.assertTrue(menu["noforwards"])
        await self.press(menu["kbd"], "xray", owner=99)
        self.bot.edit_msg.assert_not_awaited()
        await self.press(menu["kbd"], "xray")
        await self.press(self.bot.edit_msg.await_args.kwargs["kbd"], "Включить")
        self.assertEqual(self.panel.request.action, "use")
        self.assertEqual(self.core.graph.root, "photo")
        await self.press(self.messages[-1][2]["kbd"], "Подождите", msg=2)
        self.assertEqual(self.core.generation, 0)
        self.clock += 15
        await asyncio.sleep(0.32)
        await self.press(self.bot.edit_msg.await_args.kwargs["kbd"], "Подтвердить", msg=2)
        self.assertEqual(self.core.graph.root, "xray")

    async def test_rollback_and_removal(self):
        await self.install("studio")
        original = self.core.graph.packages["studio"].raw
        changed = original.replace(b"1.0.0", b"1.1.0", 1)
        await self.core.switch(1, "install", "studio", changed)
        restored = Microkernel(self.runtime, self.home)
        self.assertEqual(restored.previous["studio"], original)
        with self.assertRaises(ValueError):
            await restored.switch(0, "rollback", "studio", changed)
        await self.panel.command(None, "kernel", "rollback studio")
        self.assertEqual(self.panel.request.package.raw, original)
        self.assertEqual(self.core.graph.packages["studio"].raw, changed)
        self.clock += 15
        await asyncio.sleep(0.32)
        await self.press(self.bot.edit_msg.await_args.kwargs["kbd"], "Подтвердить")
        self.assertEqual(self.core.graph.packages["studio"].raw, original)
        await self.core.switch(3, "remove", "studio", b"")
        self.assertFalse(Microkernel(self.runtime, self.home).previous)

    async def test_active_dependency_blocks_removal(self):
        await self.install("studio")
        path = self.home / "badge.hmod"
        path.write_text(convert(self.core.graph, (EXAMPLES / "badge.flow").read_text()))
        loaded = HmodLoader().load(path)
        self.runtime.modules.items = lambda: [Obj(loaded=loaded)]
        with self.assertRaisesRegex(ValueError, "lab.badge"):
            await self.panel.open("remove", Package.parse((EXAMPLES / "studio.hkernel").read_bytes()))
        self.assertFalse(self.messages)
        self.assertIsNone(self.panel.request)

    async def test_account_event_bus(self):
        from relay.caps import CapabilityHost
        await self.install("desk")
        active = {name: Obj(loaded=HmodLoader().load(EXAMPLES / (name + ".hmod"))) for name in ("closer", "inbox")}
        self.runtime.modules = Obj(get=active.get, items=active.values)
        self.runtime._is_kernel_module = lambda _: False
        self.runtime._caps_consented = lambda *args: False
        host = self.runtime.cap_host = CapabilityHost(self.runtime)
        event = {"name": "lab.tickets", "event": "closed", "op": "emit", "data": {"ticket": 12, "resolved": True}}
        with self.assertRaises(PermissionError):
            await host.call("closer", "events", event)
        self.runtime._caps_consented = lambda *args: True
        with self.assertRaises(ValueError):
            await host.call("inbox", "events", event)
        with self.assertRaises(ValueError):
            await host.call("closer", "events", dict(event, data={"ticket": True, "resolved": True}))
        context = Obj(config=Obj(schema={}), version="1", i18n=Obj(language="ru"), respond=AsyncMock(return_value=None), retarget=Mock())
        sandbox = ModuleSandbox(self.runtime)
        try:
            for mid, module in active.items():
                await sandbox.start_module(mid, module.loaded.source, list(module.loaded.manifest.commands))
            for mid, expected in (("closer", "Event 1"), ("inbox", "closer · 12"), ("inbox", "Empty")):
                command = active[mid].loaded.manifest.commands[0]
                await asyncio.wait_for(sandbox.call(mid, command, ["12"], {"source": "new", "chat_id": 1, "raw_args": "12"}, target="command_" + command, source=Obj(from_id=77), context=context), 10)
                self.assertEqual(context.respond.await_args.args[0], expected)
            for _ in range(32):
                await host.call("closer", "events", event)
            with self.assertRaisesRegex(ValueError, "full"):
                await host.call("closer", "events", event)
            await self.core.switch(1, "use", "photo", b"")
            self.assertFalse(self.core.events.queues)
        finally:
            sandbox.stop_all()

    async def test_event_consent_bound_to_digest(self):
        namespace = Obj(get=lambda _: {"capabilities": ["events"], "digest": "a"})
        self.runtime.state = Obj(namespace=lambda _: namespace, module_ids=lambda: ["inbox"])
        self.runtime._approved_caps = Runtime._approved_caps.__get__(self.runtime)
        manifest = HmodLoader().load(EXAMPLES / "inbox.hmod").manifest
        self.assertTrue(Runtime._caps_consented(self.runtime, "inbox", manifest, "a"))
        self.assertFalse(Runtime._caps_consented(self.runtime, "inbox", manifest, "b"))

    async def test_countdown_retries_and_cancels(self):
        await self.install("studio")
        await self.panel.command(None, "ulk", "studio")
        self.bot.edit_msg.side_effect = [TimeoutError(), None, None]
        self.clock += 15
        await asyncio.sleep(1.75)
        self.assertGreaterEqual(self.bot.edit_msg.await_count, 2)
        await self.press(self.bot.edit_msg.await_args.kwargs["kbd"], "Отмена")
        self.assertIsNone(self.panel.request)
        self.assertEqual(self.core.graph.root, "studio")

    async def test_route_fault_survives_restart(self):
        await self.install("studio")
        loaded = HmodLoader().load(EXAMPLES / "tickets.hmod")
        self.runtime.modules.get = lambda _: Obj(loaded=loaded)
        self.core.graph.route = Mock(side_effect=ValueError("schedule"))
        async with self.core.enter("tickets", "command", "ticket", 5):
            self.assertEqual(self.core.graph.root, "photo")
        self.assertEqual(Microkernel(self.runtime, self.home).graph.root, "photo")
        self.assertIn("studio", self.core.graph.packages)

    async def test_document_install_and_export(self):
        source = (EXAMPLES / "desk.hkernel").read_bytes()
        async def download(msg, path):
            path.write_bytes(source)
        self.runtime.kernel.provenance = Obj(generated=AsyncMock(return_value=False))
        self.runtime._download_module_message = download
        self.bot.send_doc = AsyncMock()
        msg = Update("mt", dict(text=".ldk", chat_id=77, from_id=77, reply_to_message={"id": 2, "media": {"document": {"size": len(source)}}}), self.runtime.app)
        self.assertTrue(await self.panel.intercept(msg))
        self.assertEqual(self.panel.request.package.raw, source)
        self.assertEqual(self.core.graph.root, "photo")
        self.clock += 15
        await asyncio.sleep(0.32)
        await self.press(self.bot.edit_msg.await_args.kwargs["kbd"], "Подтвердить")
        self.assertEqual(self.core.graph.root, "desk")
        await self.panel.command(None, "exk", "desk")
        self.bot.send_doc.assert_awaited_once_with(77, source, file_name="desk.hkernel", caption="HOTARU · KERNEL")

    async def test_catalyst_consent_includes_event_names(self):
        from relay.caps import CapabilityHost
        await self.install("desk")
        loaded = HmodLoader().load(EXAMPLES / "inbox.hmod")
        self.runtime.load_module = AsyncMock(return_value=(loaded, "confirm"))
        self.runtime._approved_caps = lambda _: set()
        self.runtime.t = lambda key, default="": default or key
        self.runtime.screens = Obj(kernel_button=Mock())
        self.runtime.kernel.owner_id = 77
        self.runtime._render_caps_screen = Runtime._render_caps_screen.__get__(self.runtime)
        host = CapabilityHost(self.runtime)
        screens = Obj(show=AsyncMock(), screen=lambda text, buttons: text)

        async def load(source):
            return await host._modules_load("catalyst", {"source": source})

        ctx = Obj(runtime=self.runtime, load_module=load, screens=screens, respond=AsyncMock(), t=self.runtime.t)
        namespace = {}
        exec((EXAMPLES.parent.parent / "constellations" / "catalyst.hmod").read_text(), namespace)
        await namespace["command_ld"](ctx, Obj(raw_args=loaded.source, args=tuple(loaded.source.split()), message=Obj(), chat_id=77, message_id=1))
        self.assertIn("subscribe lab.tickets.closed", screens.show.await_args.args[0])

    async def test_export_original_files(self):
        await self.install("compat")
        await self.install("studio")
        for name in ("echo.hpack", "badge.flow", "greet.py"):
            original = (EXAMPLES / name).read_bytes()
            path = self.home / "saved.hmod"
            path.write_text(convert(self.core.graph, original.decode()))
            module = HmodLoader().load(path)
            self.runtime.find_module = lambda mid: mid
            self.runtime.t = lambda *args, **kwargs: "Export"
            self.runtime.modules.get = lambda _: Obj(loaded=module)
            async def receive(file, **kwargs):
                self.assertEqual(kwargs["file_name"], name)
                self.assertEqual(Path(file).read_bytes(), original)
            await Runtime._command_ex(self.runtime, Obj(args=(module.manifest.module_id,)), Obj(respond_file=receive))

    async def test_independent_accounts_and_stale_request(self):
        await self.install("desk")
        other = Microkernel(self.runtime, self.home / "other")
        self.assertNotIn("desk", other.graph.packages)
        await other.switch(0, "use", "xray", b"")
        self.assertEqual(Microkernel(self.runtime, self.home).graph.root, "desk")
        self.assertEqual(Microkernel(self.runtime, self.home / "other").graph.root, "xray")
        await self.panel.command(None, "kernel", "use xray")
        await self.core.switch(1, "use", "router", b"")
        self.clock += 15
        await asyncio.sleep(0.32)
        await self.press(self.bot.edit_msg.await_args.kwargs["kbd"], "Подтвердить")
        self.assertEqual(self.core.graph.root, "router")

    async def test_bounded_queue_and_failed_save(self):
        from unittest.mock import patch
        loaded = HmodLoader().load(EXAMPLES / "tickets.hmod")
        self.runtime.modules.get = lambda _: Obj(loaded=loaded)
        self.core.active = 1024
        with self.assertRaisesRegex(ValueError, "queue full"):
            async with self.core.enter("tickets", "command", "ticket", 1):
                self.fail("Queue overflow")
        self.core.active = 0
        await self.install("studio")
        before = self.core.path.read_bytes()
        with patch("hotaru.microkernel.os.replace", side_effect=OSError("storage unavailable")):
            with self.assertRaises(OSError):
                await self.core.switch(1, "remove", "studio", b"")
        self.assertEqual(self.core.path.read_bytes(), before)
        self.assertEqual(self.core.graph.root, "studio")
        self.assertTrue(self.core.ready.is_set())
        self.assertFalse(self.core.changing)
