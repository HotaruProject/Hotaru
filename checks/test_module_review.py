import asyncio
import base64
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

from hotaru.modules import ModuleStager
from hotaru.runtime import Runtime
from hotaru.screens import Screen, ScreenEngine
from hotaru_sdk.bundle import lock, pack
from relay.caps import CapabilityHost
from relay.sandbox import ModuleSandbox


class State(dict):
    def set(self, key, value):
        self[key] = value

    def all(self):
        return self.copy()


class ReviewTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        state = {}
        self.rt = rt = Runtime(Obj(state_path=self.root / "state", language="en"))
        rt.state = Obj(
            connection=self.db,
            module_ids=lambda: list(state),
            namespace=lambda key: state.setdefault(key, State()),
        )
        rt.t = lambda key, default=None, **params: default or key
        rt.kernel = Obj(owner_id=11)
        rt.stager = ModuleStager()
        rt.screens = self.engine = engine = ScreenEngine(rt, "local-test")
        engine.register("caps_confirm", rt._caps_confirm)
        engine.register("caps_cancel", rt._caps_cancel)
        engine._edit = AsyncMock()
        self.form = engine._create("catalog", 11, "catalog", 11, bot=True)
        self.form.message_id = 100
        rt.activate_module = AsyncMock()
        self.active = Obj(context=Obj(namespace={"__sandbox__": True}))
        rt.modules = Obj(
            get=lambda key: self.active if key == "catalog" else None, _bindings={}
        )
        rt.context_factory = Obj(create=lambda *args: None)
        sandbox = object.__new__(ModuleSandbox)
        sandbox.runtime = rt
        sandbox._screen_calls = {}
        sandbox._respond_sources = {}
        sandbox._respond_contexts = {("catalog", 7): object()}
        sandbox.call = self.invoke
        rt.sandbox = sandbox
        self.host = CapabilityHost(rt)
        self.request = {
            "text": "HOTARU={'id':'demo','version':'1.0.0','commands':['ping'],'capabilities':['state']}\nasync def command_ping(ctx, invocation): pass\n"
        }

    async def invoke(self, *args, nav, **kwargs):
        sandbox = self.rt.sandbox
        sandbox._screen_calls["catalog", 7] = (self.active, nav, nav.form.gen)
        self.result = await self.host._modules_load(
            "catalog", {"edit": True, **self.request}, request_id=7
        )
        sandbox._check_screen_call("catalog", 7)
        return {"text": "catalog " + self.result["action"], "rows": []}

    def press(self, index, actor=11):
        return Obj(
            data=self.engine.encode(self.form.id, self.form.gen, index),
            from_id=actor,
            chat_id=11,
            msg_id=100,
            answer=AsyncMock(),
        )

    async def run_review(self, approve):
        await self.engine.render(
            self.form,
            Screen("catalog", [[{"text": "install", "k": "go", "f": "install"}]]),
        )
        async with asyncio.timeout(4):
            await self.engine.dispatch_transport(self.press(0))
            (caller,) = self.engine.interactions
            await self.engine.dispatch_transport(self.press(0, actor=12))
            self.assertFalse(caller.done())
            decision = self.press(0 if approve else 1)
            await self.engine.dispatch_transport(decision)
            await caller
            await self.engine.dispatch_transport(decision)
        self.assertEqual(
            self.form.text, "catalog loaded" if approve else "catalog cancelled"
        )
        self.assertEqual(self.rt.activate_module.await_count, int(approve))
        self.assertFalse(self.rt._module_reviews)
        self.assertFalse(self.rt._sdk_requests)
        self.assertEqual((self.rt.relay_dir / "demo.hmod").exists(), approve)

    def sdk(self):
        folder = self.root / "module"
        src = folder / "src/demo"
        src.mkdir(parents=True)
        (src / "main.py").write_text(
            "from hotaru_sdk import Module\nclass App(Module): pass\n"
        )
        (folder / "hotaru.toml").write_text(
            '[package]\nid="demo"\nversion="1.0.0"\nentrypoint="demo.main:App"\n[permissions]\nstate=true\n'
        )
        lock(folder, [])
        data = pack(folder, self.root / "demo.hmod").read_bytes()
        self.request = {"package": base64.b64encode(data).decode()}
        return data

    async def test_text_confirm(self):
        await self.run_review(True)

    async def test_text_cancel(self):
        await self.run_review(False)

    async def test_sdk_confirm(self):
        data = self.sdk()
        await self.run_review(True)
        self.assertEqual((self.rt.relay_dir / "demo.hmod").read_bytes(), data)

    async def test_sdk_cancel(self):
        self.sdk()
        await self.run_review(False)

    async def test_wrong_identity(self):
        self.sdk()
        with self.assertRaisesRegex(ValueError, "identity"):
            await self.host._modules_load(
                "catalog", {**self.request, "expected_id": "different"}
            )
        self.rt.activate_module.assert_not_awaited()
        self.assertFalse(self.rt._sdk_requests)

    async def test_batch(self):
        from unittest.mock import patch
        from hotaru_sdk.bundle import MAGIC
        package = self.sdk()
        self.assertTrue(package.startswith(MAGIC))
        source = b"HOTARU={'id':'other','version':'1.0.0','commands':['other'],'capabilities':['state']}\nasync def command_other(ctx, invocation): pass\n"
        urls = ["https://example.org/a", "https://example.org/b"]
        def fetch(url, *, max_bytes, package_path):
            if url == urls[0]:
                package_path.write_bytes(package)
                return b""
            return source
        async def invoke(*args, nav, **kwargs):
            self.rt.sandbox._screen_calls["catalog", 7] = (self.active, nav, nav.form.gen)
            self.result = await self.host._modules_op("catalog", {"op":"load_many", "urls":urls, "edit":True}, {}, request_id=7)
            return {"text":"done","rows":[]}
        self.rt.sandbox.call = invoke
        with patch("hotaru.modules.fetch_url_content", fetch):
            for choice in (1, 0):
                await self.engine.render(self.form, Screen("catalog", [[{"text":"all","k":"go","f":"install"}]]))
                async with asyncio.timeout(5):
                    await self.engine.dispatch_transport(self.press(0))
                    self.assertIn("demo",self.form.text)
                    self.assertIn("other",self.form.text)
                    self.assertIn("state",self.form.text)
                    self.rt.activate_module.assert_not_awaited()
                    job, = self.engine.interactions
                    await self.engine.dispatch_transport(self.press(0, actor=12))
                    button = self.press(choice)
                    await self.engine.dispatch_transport(button)
                    await job
                    await self.engine.dispatch_transport(button)
                    self.assertEqual(self.rt.activate_module.await_count, 0 if choice else 2)
                    self.assertEqual(self.result["action"], "cancelled" if choice else "loaded")
                    self.assertFalse(self.rt._module_reviews)
            with self.assertRaises(ValueError):
                await self.host._modules_many("catalog", {"urls":[urls[1],"https://example.org/same"]},7)
            self.assertEqual(self.rt.activate_module.await_count,2)

    async def test_hundred(self):
        from unittest.mock import patch
        from threading import Barrier
        urls = [f"https://example.org/{i}" for i in range(100)]
        barrier = Barrier(100, timeout=8)
        def fetch(url, **kwargs):
            n = urls.index(url)
            barrier.wait()
            return ("HOTARU={'id':'module_number_%s','version':'1.0.0','commands':['command%s'],'capabilities':['state','net']}\nasync def command_command%s(ctx, invocation): pass\n" % (n,n,n)).encode()
        async def invoke(*args, nav, **kwargs):
            self.rt.sandbox._screen_calls["catalog", 7] = (self.active, nav, nav.form.gen)
            self.result = await self.host._modules_many("catalog", {"urls":urls,"edit":True},7)
            self.rt.sandbox._check_screen_call("catalog",7)
            return {"text":"done","rows":[]}
        self.rt.sandbox.call = invoke
        self.engine.register("caps_page", self.rt._caps_page)
        with self.assertRaises(ValueError):
            await self.host._modules_many("catalog", {"urls":urls+["https://example.org/100"]},7)
        with patch("hotaru.modules.fetch_url_content",fetch):
            await self.engine.render(self.form, Screen("catalog", [[{"text":"all","k":"go","f":"install"}]]))
            async with asyncio.timeout(15):
                await self.engine.dispatch_transport(self.press(0))
                self.assertIn("module_number_0",self.form.text)
                job, = self.engine.interactions
                original = self.press(0)
                await self.engine.dispatch_transport(self.press(2))
                self.assertNotIn("module_number_0",self.form.text)
                await self.engine.dispatch_transport(original)
                self.rt.activate_module.assert_not_awaited()
                await self.engine.dispatch_transport(self.press(0))
                await job
                self.assertEqual(self.rt.activate_module.await_count,100)
                self.assertEqual(self.result["action"],"loaded")

    async def test_self_update_waits_for_worker_reply(self):
        rt = self.rt
        rt.config.prefix = "."
        worker = rt.sandbox = ModuleSandbox(rt)
        rt._reload_module = AsyncMock(return_value="runtime.reloaded")
        context = Obj(config=Obj(schema={}), version="1", i18n=Obj(language="en"))
        rt._mark_caps_consent("catalog", ["state"], "old")
        self.active.loaded = Obj(source="", digest="old", path=rt.relay_dir / "catalog.hmod")
        async def reply(module_id, request, rid):
            payload = {"text": self.request["text"].replace("demo", "catalog")}
            result = await self.host._modules_load(module_id, payload, request_id=rid)
            self.assertEqual(result["action"], "updated")
            rt._reload_module.assert_not_awaited()
            return {"ok": True, "result": "done"}
        worker._roundtrip = reply
        result = await worker.execute("catalog", "update", [], {}, context=context)
        self.assertEqual(result, "done")
        rt._reload_module.assert_awaited_once()
        self.assertFalse(worker._updates)
