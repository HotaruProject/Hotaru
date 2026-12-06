import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from singularity.kernel import SingularityKernel
from singularity.observatory import _scrub


class SingularityTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.runtime = SimpleNamespace(
            inline=SimpleNamespace(info=SimpleNamespace(bot_id=1234, username="HotaruTestBot")),
            owner_id=9234567890,
            state=None,
        )
        self.kernel = SingularityKernel(self.runtime)
        self.addAsyncCleanup(self.kernel.stop)
        self.snapshot = None
        self.workspace = None
        self.calls = []
        self.metrics = {"timestamp": 10, "system": {"cpuPercent": 32}}
        self.patch = patch.multiple(
            "singularity.kernel", PUBLISH_INTERVAL=0.01, RETRY_INTERVAL=0.01
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"HOTARU_DASHBOARD_TGCLOUD_TOKEN": "app5678:test_only"}).start()
        patch.object(self.kernel.collector, "collect", return_value=self.metrics).start()
        self.menu = patch("singularity.kernel.update_bot_menu_button", new_callable=AsyncMock).start()
        self.menu.return_value = True
        patch.object(self.kernel, "_run_cloud", side_effect=self.run_cloud).start()
        patch("singularity.kernel.shutil.which", return_value="/usr/bin/test-tgcloud").start()
        patch("singularity.kernel.load_dotenv", return_value={}).start()

    async def run_cloud(self, _cli, _token, workspace, endpoint, *args):
        self.workspace = workspace
        self.calls.append((endpoint, args))
        if endpoint == "publishMetrics":
            source = (workspace / "tgcloud/lib/snapshot.js").read_text()
            self.snapshot = json.loads(source.removeprefix("export default ").removesuffix(";\n"))

    async def test_same_bot_uses_generated_url_and_owner(self):
        first, second = await asyncio.gather(self.kernel.ensure_ready(), self.kernel.ensure_ready())
        self.assertEqual(self.calls[:2], [
            ("verifyBot", ('{"botId": 1234}',)),
            ("publishMetrics", ()),
        ])
        self.assertEqual(self.snapshot, {"ownerId": self.runtime.owner_id, "metrics": self.metrics})
        self.assertEqual(self.workspace.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.workspace / "tgcloud/lib/snapshot.js").read_text(), "export default null;\n")
        self.menu.assert_awaited_once_with(self.runtime, self.runtime.owner_id, "https://app5678.tgcloud.ai/")
        self.assertEqual(first["app_link"], "https://t.me/HotaruTestBot")
        self.assertEqual(first, second)
        await self.kernel.stop()
        self.assertFalse(self.workspace.exists())
        self.assertFalse(self.kernel.is_running)

    async def test_mismatched_bot_cannot_publish(self):
        self.kernel._run_cloud.side_effect = RuntimeError("mismatch")
        status = await self.kernel.ensure_ready()
        self.assertEqual(status["detail"], "publish_failed")
        self.assertFalse(status["running"])
        self.assertEqual(self.kernel._run_cloud.await_args.args[3], "verifyBot")
        self.menu.assert_not_awaited()

    async def test_publish_failure_retries_without_reverifying_the_bot(self):
        async def fail_once(*args):
            if args[3] == "publishMetrics" and not any(call[0] == "publishMetrics" for call in self.calls):
                self.calls.append(("publishMetrics", ()))
                raise RuntimeError("temporary")
            await self.run_cloud(*args)

        self.kernel._run_cloud.side_effect = fail_once
        self.assertFalse((await self.kernel.ensure_ready())["running"])
        for _ in range(50):
            if self.kernel.is_running:
                break
            await asyncio.sleep(0.01)
        self.assertTrue(self.kernel.is_running)
        self.assertEqual([call[0] for call in self.calls].count("verifyBot"), 1)

    async def test_without_token_runtime_does_not_contact_cloud(self):
        with patch.dict(os.environ, {"HOTARU_DASHBOARD_TGCLOUD_TOKEN": ""}):
            status = await self.kernel.ensure_ready()
        self.assertEqual(status["detail"], "configuration_required")
        self.assertFalse(status["registered"])
        self.kernel._run_cloud.assert_not_awaited()

    def test_serverless_credentials_are_scrubbed(self):
        self.assertEqual(_scrub("key=app5678:test_only"), "key=[redacted]")
