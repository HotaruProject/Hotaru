from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

from goygram.types.kbd import kbd_to_tl
from wasmtime import wat2wasm

from hotaru import HmodLoader, Kernel, ModuleManager
from hotaru.kernel_formats import convert
from hotaru.kernel_panel import KernelPanel, PREFIX, WAIT
from hotaru.microkernel import Graph, Microkernel, Package, builtins, matches
from relay.denylist import kernel_private, kernel_target
from relay.inline import InlineManager
from relay.sandbox import ModuleSandbox

EXAMPLES = Path(__file__).resolve().parent.parent / "examples" / "kernels"


def package(name, **kwargs):
    return json.dumps(dict(id=name, version="1.0.0", kernel_api=1, **kwargs)).encode()


def wasm(source):
    return base64.b64encode(wat2wasm(source)).decode()


class Kernels(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.now = 1000.0
        self.bot = Obj(send_msg=AsyncMock(return_value={"_": "updateShortSentMessage", "id": 23}), edit_msg=AsyncMock())
        self.runtime = Obj(
            language=lambda: "ru",
            modules=ModuleManager(),
            kernel=Kernel(owner_id=71),
            inline=Obj(bot_app=self.bot, info=Obj(bot_id=95, username="mybot")),
            app=Obj(session=Obj(self_id=71)),
        )
        self.core = self.runtime.microkernel = Microkernel(self.runtime, self.home)
        self.panel = self.runtime.kernel_panel = KernelPanel(self.runtime, self.core, lambda: self.now)
        self.runtime.kernel.panel = self.panel
        self.addAsyncCleanup(self.panel.close)
        self.studio = Package.parse((EXAMPLES / "studio.hkernel").read_bytes())

    def callback(self, data, **args):
        values = dict(data=data, app=self.bot, from_id=71, chat_id=71, msg_id=23, answer=AsyncMock())
        return Obj(**{**values, **args})

    async def unlock(self):
        self.now += WAIT
        await asyncio.sleep(0.32)
        btn = self.bot.edit_msg.await_args.kwargs["kbd"]["inline_keyboard"][0][0]
        self.assertTrue(btn["callback_data"].startswith(PREFIX + "ok:"))
        self.assertLessEqual(len(btn["callback_data"]), 64)
        return btn["callback_data"]

    async def test_consent_is_bound_single_use_and_private(self):
        await self.panel.open("install", self.studio)
        first = self.bot.send_msg.await_args.kwargs["kbd"]
        self.assertIsNotNone(kbd_to_tl(first))
        wait = first["inline_keyboard"][0][0]["callback_data"]
        self.now += 14.99
        await self.panel.callback(self.callback(wait))
        self.assertFalse(self.core.path.exists())
        self.assertFalse(self.panel.unlocked)
        self.now -= 14.99
        confirm = await self.unlock()
        for wrong in (dict(from_id=42), dict(chat_id=-1), dict(msg_id=1), dict(app=None), dict(inline_message_id="inline")):
            await self.panel.callback(self.callback(confirm, **wrong))
        self.assertFalse(self.core.path.exists())
        self.now -= 0.01
        await self.panel.callback(self.callback(confirm))
        self.assertFalse(self.core.path.exists())
        self.now += 1
        await self.panel.callback(self.callback(wait))
        self.assertFalse(self.core.path.exists())
        relay = Obj(runtime=self.runtime, _cb_handlers=[AsyncMock()])
        await asyncio.gather(*(InlineManager._dispatch_callback(relay, self.callback(confirm.encode())) for _ in range(2)))
        relay._cb_handlers[0].assert_not_awaited()
        self.assertEqual(self.core.generation, 1)
        self.assertEqual(self.core.graph.root, "studio")
        self.assertEqual(Microkernel(self.runtime, self.home).graph.root, "studio")
        self.assertEqual(self.core.path.stat().st_mode & 0o777, 0o600)
        await self.panel.open("remove", self.studio)
        await self.panel.callback(self.callback(confirm))
        self.assertEqual(self.core.graph.root, "studio")
        await self.panel.callback(self.callback(await self.unlock()))
        self.assertEqual(self.core.graph.root, "photo")
        self.assertNotIn("studio", self.core.graph.packages)

    async def test_cancel_and_expire(self):
        await self.panel.open("install", self.studio)
        nonce = self.panel.request.nonce
        await self.panel.callback(self.callback(PREFIX + "cancel:" + nonce))
        self.assertIsNone(self.panel.request)
        await self.panel.open("install", self.studio)
        ok = await self.unlock()
        self.now += 121
        await self.panel.callback(self.callback(ok))
        self.assertIsNone(self.panel.request)
        self.assertFalse(self.core.path.exists())

    async def test_no_shared_dispatch(self):
        kernel = self.runtime.kernel
        kernel.dispatch_watchers = AsyncMock()
        kernel.dispatch = AsyncMock()
        kernel.provenance = Obj(generated=AsyncMock(return_value=True))
        for text, actor in (("!ldk", 71), ("!kernel reset", 9), ("HOTARU · KERNEL", 95)):
            m = Obj(text=text, chat_id=actor, from_id=actor)
            await kernel._on_msg(m)
            await kernel._on_edit(m)
        kernel.dispatch.assert_not_awaited()
        kernel.dispatch_watchers.assert_not_awaited()
        self.bot.send_msg.assert_not_awaited()
        self.assertTrue(kernel_private({"updates": [{"data": b"hk1:wait:abc"}]}))
        self.assertTrue(kernel_target({"peer": {"user_id": 95}}, self.runtime.inline.info))
        self.assertTrue(kernel_target({"peer": "@MYBOT"}, self.runtime.inline.info))
        self.assertFalse(kernel_private({"text": "hello"}))

    async def test_per_chat_and_drain(self):
        await self.core.switch(0, "use", "xray", b"")
        self.runtime.modules.get = lambda mid: Obj(loaded=Obj(manifest=Obj(extensions={}, source_format="")))
        gate = asyncio.Event()
        started = []
        async def job(i, chat):
            async with self.core.enter("test", "command", "sample", chat):
                started.append(i)
                if i == 1:
                    await gate.wait()
        tasks = [asyncio.create_task(job(i, c)) for i, c in ((1, 7), (2, 7), (3, 8))]
        await asyncio.sleep(0)
        self.assertEqual(started, [1, 3])
        switch = asyncio.create_task(self.core.switch(1, "use", "photo", b""))
        await asyncio.sleep(0.04)
        self.assertFalse(switch.done())
        gate.set()
        await asyncio.gather(*tasks, switch)
        self.assertEqual(started, [1, 3, 2])
        self.assertEqual(self.core.active, 0)
        self.assertFalse(self.core.queues)
        self.assertEqual(self.core.graph.root, "photo")

    async def test_adapter_and_extension(self):
        await self.core.switch(0, "install", "studio", self.studio.raw)
        graph = self.core.graph
        raw = (EXAMPLES / "welcome.flow").read_text()
        path = self.home / "welcome.hmod"
        path.write_text(convert(graph, raw))
        loaded = HmodLoader().load(path)
        self.assertEqual(loaded.manifest.original_source, raw)
        self.assertEqual(graph.route("welcome", "command", "hello", loaded.manifest.source_format), ("xray", "per_chat"))
        ticket = HmodLoader().load(EXAMPLES / "tickets.hmod")
        ext = ticket.manifest.extensions
        self.assertEqual(graph.call(ext, "lab.badge", "render", "42"), "ticket #42")
        self.assertEqual(Graph(builtins(), "photo").bind(ext), [])
        self.assertTrue(matches("1.9.0", "^1.0.0"))
        self.assertFalse(matches("2.0.0", "^1.0.0"))
        ext["lab.badge"]["required"] = True
        with self.assertRaises(ValueError):
            Graph(builtins(), "photo").bind(ext)
        ext["lab.badge"]["config"]["prefix"] = "none"
        with self.assertRaisesRegex(ValueError, "prefix"):
            graph.bind(ext)

    async def test_wasm_and_fallback(self):
        await self.core.switch(0, "install", "queue", (EXAMPLES / "queue.hkernel").read_bytes())
        self.assertEqual(self.core.graph.route("a", "command", "b"), ("queue", "per_chat"))
        old = self.core.path.read_bytes()
        bad = wasm('(module (memory (export "memory") 1) (func (export "schedule") (param i32 i32) (result i64) (loop br 0) i64.const 0))')
        with self.assertRaises(Exception):
            await self.core.switch(1, "install", "bad", package("bad", wasm=bad))
        self.assertEqual(self.core.path.read_bytes(), old)
        self.assertEqual(self.core.graph.root, "queue")
        self.core.path.write_text("{")
        self.assertEqual(Microkernel(self.runtime, self.home).graph.root, "photo")

    async def test_tree_and_reserved_ids(self):
        for source in (package("photo"), package("p", children=["p"], default="p"), package("p", children=["unknown"], default="unknown"), package("p", order="bogus")):
            with self.assertRaises(ValueError):
                await self.core.switch(0, "install", json.loads(source)["id"], source)
        self.assertFalse(self.core.path.exists())
        with self.assertRaises(ValueError):
            self.runtime.kernel.registry.register_alias("LDK", "test")
        with self.assertRaises(ValueError):
            Package.parse(b'{"id":"x","id":"y"}')
        await self.core.switch(0, "install", "studio", self.studio.raw)
        nested = package("top", children=["studio"], default="studio")
        await self.core.switch(1, "install", "top", nested)
        self.assertEqual(self.core.graph.route("tickets", "command", "ticket"), ("xray", "per_chat"))
        with self.assertRaises(ValueError):
            await self.core.switch(2, "remove", "studio", b"")
        with self.assertRaises(ValueError):
            await self.core.switch(2, "install", "studio", package("studio", children=["top"], default="top"))

    async def test_sandbox_entry(self):
        await self.core.switch(0, "install", "studio", self.studio.raw)
        module = HmodLoader().load(EXAMPLES / "tickets.hmod")
        self.runtime.modules.get = lambda mid: Obj(loaded=module)
        sandbox = Obj(runtime=self.runtime, execute=AsyncMock(return_value="ok"))
        result = await ModuleSandbox.call(sandbox, "tickets", "ticket", [], {"source":"new","chat_id":12})
        self.assertEqual(result, "ok")
        self.assertEqual(sandbox.execute.await_args.args[3]["extensions"], ["lab.badge"])
