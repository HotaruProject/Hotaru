import asyncio
import json
import os
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from singularity.kernel import SingularityKernel
from singularity.observatory import _scrub
from singularity.setup import PROJECT, CredentialRejected, SetupError, _botfather_url, _check_destination, deploy_dashboard


class SingularityTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.runtime = SimpleNamespace(
            inline=SimpleNamespace(info=SimpleNamespace(bot_id=1234, username="HotaruTestBot")),
            owner_id=9234567890,
            state=TestState(),
            app=object(),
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
        patch("singularity.kernel.serverless_cli", new=AsyncMock(return_value="/usr/bin/test-tgcloud")).start()
        self.deploy = patch("singularity.kernel.deploy_dashboard", new_callable=AsyncMock).start()
        self.acquire = patch("singularity.kernel.acquire_token", new_callable=AsyncMock).start()
        self.acquire.return_value = "app5678:test_only"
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

    async def test_without_token_acquires_and_saves_verified_token(self):
        with patch.dict(os.environ, {"HOTARU_DASHBOARD_TGCLOUD_TOKEN": ""}):
            status = await self.kernel.ensure_ready()
        self.assertTrue(status["registered"])
        self.acquire.assert_awaited_once_with(self.runtime.app, "HotaruTestBot")
        self.deploy.assert_awaited_once_with("/usr/bin/test-tgcloud", "app5678:test_only")
        self.assertEqual(self.runtime.state.get_setting("singularity-serverless-token:1234"), "app5678:test_only")

    async def test_reuses_encrypted_setting_for_same_bot(self):
        self.runtime.state.set_setting("singularity-serverless-token:1234", "app5678:cached")
        with patch.dict(os.environ, {"HOTARU_DASHBOARD_TGCLOUD_TOKEN": ""}):
            self.assertTrue((await self.kernel.ensure_ready())["registered"])
        self.acquire.assert_not_awaited()
        self.deploy.assert_awaited_once_with("/usr/bin/test-tgcloud", "app5678:cached")

    async def test_revoked_cache_is_automatically_replaced(self):
        self.runtime.state.set_setting("singularity-serverless-token:1234", "app5678:revoked")

        async def reject_revoked(cli, token, *args):
            if token.endswith(":revoked"):
                raise CredentialRejected("serverless_token_rejected")
            return await self.run_cloud(cli, token, *args)

        self.kernel._run_cloud.side_effect = reject_revoked
        with patch.dict(os.environ, {"HOTARU_DASHBOARD_TGCLOUD_TOKEN": ""}):
            self.assertEqual((await self.kernel.ensure_ready())["detail"], "serverless_token_rejected")
            for _ in range(50):
                if self.kernel.is_running:
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(self.kernel.is_running)
        self.acquire.assert_awaited_once_with(self.runtime.app, "HotaruTestBot")
        self.assertEqual(self.runtime.state.get_setting("singularity-serverless-token:1234"), "app5678:test_only")

    async def test_unavailable_token_never_deploys(self):
        self.acquire.side_effect = SetupError("botfather_serverless_unavailable")
        with patch.dict(os.environ, {"HOTARU_DASHBOARD_TGCLOUD_TOKEN": ""}):
            status = await self.kernel.ensure_ready()
        self.assertEqual(status["detail"], "botfather_serverless_unavailable")
        self.deploy.assert_not_awaited()
        self.kernel._run_cloud.assert_not_awaited()

    def test_serverless_credentials_are_scrubbed(self):
        self.assertEqual(_scrub("key=app5678:test_only"), "key=[redacted]")


class TestState:
    def __init__(self):
        self.settings = {}

    def get_setting(self, key):
        return self.settings.get(key)

    def set_setting(self, key, value):
        self.settings[key] = value


class ProvisioningTest(unittest.IsolatedAsyncioTestCase):
    async def test_uses_only_the_official_botfather_account(self):
        resolved = {"id": 93372553, "access_hash": 11, "username": "BotFather", "bot": True}
        app = SimpleNamespace(
            mt_contacts_resolve_username=AsyncMock(return_value={"result": {"users": [resolved]}}),
            mt_messages_request_main_web_view=AsyncMock(
                return_value={"result": {"url": "https://example.test/#tgWebAppData=fake-signed-data"}}
            ),
        )
        self.assertEqual(await _botfather_url(app), "https://example.test/#tgWebAppData=fake-signed-data")
        self.assertEqual(app.mt_messages_request_main_web_view.call_args.kwargs["bot"]["user_id"], 93372553)
        resolved["id"] = 93372554
        app.mt_messages_request_main_web_view.reset_mock()
        with self.assertRaisesRegex(SetupError, "botfather_unverified"):
            await _botfather_url(app)
        app.mt_messages_request_main_web_view.assert_not_awaited()

    def test_does_not_replace_an_existing_unrelated_mini_app(self):
        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            remote = workspace / ".tgcloud" / "remote"
            remote.mkdir(parents=True)
            _check_destination(workspace)
            (workspace / ".tgcloud/static.json").write_text("{}")
            with self.assertRaisesRegex(SetupError, "serverless_site_in_use"):
                _check_destination(workspace)
            (remote / "endpoints").mkdir()
            (remote / "endpoints/readMetrics.js").write_bytes((PROJECT / "tgcloud/endpoints/readMetrics.js").read_bytes())
            (remote / "schema.js").write_text("export const foreignTable = null;")
            with self.assertRaisesRegex(SetupError, "serverless_schema_in_use"):
                _check_destination(workspace)
            (remote / "schema.js").write_bytes((PROJECT / "tgcloud/schema.js").read_bytes())
            _check_destination(workspace)

    async def test_deploy_uploads_only_dashboard_files_without_syncing_webhook(self):
        calls = []

        async def run(command, cwd, error, **options):
            calls.append(command[1:])
            if command[1:] == ["run", "build"]:
                (cwd / "dist").mkdir()
                (cwd / "dist" / "index.html").write_text("<html></html>")
                self.assertNotIn("token", options)
            else:
                self.assertEqual(options["token"], "app1234:synthetic")
                self.assertEqual(
                    sorted(path.relative_to(cwd).as_posix() for path in cwd.rglob("*.js")),
                    ["tgcloud/endpoints/readMetrics.js", "tgcloud/schema.js"],
                )
            return b""

        with TemporaryDirectory() as directory:
            fake_project = Path(directory)
            (fake_project / "frontend").mkdir()
            (fake_project / "tgcloud/endpoints").mkdir(parents=True)
            for relative in ("tgcloud.json", "tgcloud/schema.js", "tgcloud/endpoints/readMetrics.js"):
                (fake_project / relative).write_bytes((PROJECT / relative).read_bytes())
            with patch("singularity.setup.PROJECT", fake_project), \
                    patch("singularity.setup._install_dependencies", new_callable=AsyncMock), \
                    patch("singularity.setup.run_process", side_effect=run), \
                    patch("singularity.setup.shutil.which", return_value="/usr/bin/npm"):
                await deploy_dashboard("/usr/bin/tgcloud", "app1234:synthetic")

        self.assertEqual(calls, [
            ["run", "build"], ["fetch"],
            ["push", "tgcloud/schema.js", "tgcloud/endpoints/readMetrics.js", "frontend/dist"],
            ["migrate", "--safe"],
        ])
