import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from hotaru import InlineBotInfo, InlineError, InlineManager


class MemoryState:
    def __init__(self, values=None):
        self.values = values or {}

    def get_setting(self, key):
        return self.values.get(key)

    def set_setting(self, key, value):
        self.values[key] = value


class InlineProvisioningTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.state = MemoryState()
        self.runtime = SimpleNamespace(
            state=self.state,
            app=SimpleNamespace(session=SimpleNamespace(self_id=800)),
            config=SimpleNamespace(owner_id=800),
        )
        self.manager = InlineManager(self.runtime)
        self.bot = InlineBotInfo("123456789:synthetic", "HotaruFixtureBot", 123456789)
        self.inspect = AsyncMock(return_value=self.bot)
        self.tune = AsyncMock(return_value={"inline_ready": True, "banner_ready": True, "about_ready": True, "desc_ready": True})
        self.patch_inspect = patch.object(self.manager, "_inspect_bot", new=self.inspect)
        self.patch_tune = patch.object(self.manager, "_tune_bot", new=self.tune)
        self.patch_inspect.start()
        self.patch_tune.start()
        self.addCleanup(self.patch_inspect.stop)
        self.addCleanup(self.patch_tune.stop)

    async def test_creation_and_inline_settings_use_mini_app(self):
        self.state.set_setting("inline-bot-username-wanted", self.bot.username)
        response = {"username": self.bot.username, "token": self.bot.token}
        with patch("singularity.setup.run_botfather", new=AsyncMock(side_effect=[None, response, True])) as browser:
            info = await self.manager.ensure_bot()
        self.assertEqual(info, self.bot)
        self.assertEqual([call.args[1] for call in browser.await_args_list], ["recover", "create", "inline"])
        self.assertEqual(self.state.get_setting("inline-bot-token"), self.bot.token)
        self.assertIsNone(self.state.get_setting("inline-bot-creation-pending"))

    async def test_configuration_failure_reuses_created_bot_on_retry(self):
        self.state.set_setting("inline-bot-username-wanted", self.bot.username)
        response = {"username": self.bot.username, "token": self.bot.token}
        with patch("singularity.setup.run_botfather", new=AsyncMock(side_effect=[None, response, False, True])) as browser:
            with self.assertRaises(InlineError):
                await self.manager.ensure_bot()
            self.assertIsNone(self.manager.info)
            info = await self.manager.ensure_bot()
        self.assertEqual(info, self.bot)
        self.assertEqual([call.args[1] for call in browser.await_args_list], ["recover", "create", "inline", "inline"])
        self.assertIsNone(self.state.get_setting(f"inline-config-pending:{self.bot.bot_id}"))

    async def test_known_bot_is_never_replaced_on_failed_recovery(self):
        self.state.set_setting("inline-bot-id", self.bot.bot_id)
        self.state.set_setting("inline-bot-username", self.bot.username)
        with patch("singularity.setup.run_botfather", new=AsyncMock(return_value=None)) as browser:
            with self.assertRaises(InlineError):
                await self.manager.ensure_bot()
        self.assertEqual([call.args[1] for call in browser.await_args_list], ["recover"])
        self.assertEqual(self.state.get_setting("inline-bot-id"), self.bot.bot_id)

    async def test_recovered_token_for_a_different_bot_is_not_persisted(self):
        self.state.set_setting("inline-bot-id", self.bot.bot_id)
        self.state.set_setting("inline-bot-username", self.bot.username)
        self.inspect.return_value = InlineBotInfo(self.bot.token, self.bot.username, 987654321)
        response = {"username": self.bot.username, "token": self.bot.token}
        with patch("singularity.setup.run_botfather", new=AsyncMock(return_value=response)) as browser:
            with self.assertRaisesRegex(InlineError, "different bot"):
                await self.manager.ensure_bot()
        self.assertEqual([call.args[1] for call in browser.await_args_list], ["recover"])
        self.assertEqual(self.state.get_setting("inline-bot-id"), self.bot.bot_id)
        self.assertIsNone(self.state.get_setting("inline-bot-token"))
