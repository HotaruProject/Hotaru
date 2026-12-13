import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from goygram import GoyGram

from relay.caps import CapabilityHost
from relay.proxies import Gateway
from relay.secret_policy import install_secret_chat_policy, remove_secret_chat_data


class SecretChatPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_capability_rejects_secret_rpc_before_touching_transport(self):
        app = Mock()
        runtime = SimpleNamespace(app=app)
        broker = CapabilityHost(runtime)
        gateway_host = SimpleNamespace(call=AsyncMock())
        gateway = Gateway(gateway_host, "fixture")
        methods = (
            "messages.requestEncryption",
            "mt_messages_accept_encryption",
            "mt_messages_sendEncryptedFile",
            "messages.discardEncryption",
            "messages.readEncryptedHistory",
            "messages.receivedQueue",
            "messages.uploadEncryptedFile",
        )
        for method in methods:
            with self.subTest(method=method):
                with self.assertRaises(PermissionError):
                    await broker._mt_call("fixture", {"method": method}, {})
                with self.assertRaises(PermissionError):
                    await gateway.call(method)
        self.assertEqual(app.mock_calls, [])
        gateway_host.call.assert_not_awaited()

    async def test_runtime_keeps_ordinary_rpcs_and_call_policy(self):
        transport = AsyncMock(return_value={"result": "ok"})
        call_update = Mock()
        client = SimpleNamespace(
            mt=SimpleNamespace(call=transport, call_update_hook=call_update),
            core=SimpleNamespace(_mt_rpc=transport, _require_secret=Mock()),
        )
        install_secret_chat_policy(client)
        self.assertTrue(client.mt.secret_update_hook({"_": "updateNewEncryptedMessage"}))
        self.assertIs(client.mt.call_update_hook, call_update)
        with self.assertRaises(PermissionError):
            client.core._require_secret()
        with self.assertRaises(PermissionError):
            await client.mt.call("messages.setEncryptedTyping")
        with self.assertRaises(PermissionError):
            await client.core._mt_rpc("upload.getFile", location={"_": "inputEncryptedFileLocation"})
        self.assertEqual(await client.mt.call("messages.getDhConfig"), {"result": "ok"})
        self.assertEqual(await client.core._mt_rpc("phone.getGroupCall"), {"result": "ok"})
        gateway_host = SimpleNamespace(call=AsyncMock())
        gateway = Gateway(gateway_host, "fixture")
        for method in ("account.deleteAccount", "phone.discardCall"):
            with self.assertRaises(PermissionError):
                await gateway.call(method)
        gateway_host.call.assert_not_awaited()
        self.assertEqual(transport.await_count, 2)

    def test_secret_events_are_removed_from_module_results(self):
        result = {
            "other_updates": [
                {"_": "updateNewMessage", "id": 13},
                {"_": "updateEncryption", "chat": {"_": "encryptedChat", "id": 42}},
                {"_": "updatePhoneCall"},
            ],
            "new_encrypted_messages": [{"_": "encryptedMessage", "chat_id": 42}],
        }
        self.assertEqual(remove_secret_chat_data(result), {
            "other_updates": [{"_": "updateNewMessage", "id": 13}, {"_": "updatePhoneCall"}],
        })
        self.assertEqual(len(result["other_updates"]), 3)

    async def test_published_client_ignores_secret_updates_without_opening_state(self):
        with patch("goygram._client_core.AppCore._init_tl_schema"):
            app = GoyGram(mt_host="127.0.0.1", mt_port=443, offline_schema=True)
        install_secret_chat_policy(app)
        with self.assertRaises(PermissionError):
            app.get_secret_chat(42)
        with self.assertRaises(PermissionError):
            await app.mt_req("messages.discardEncryption", chat_id=42)
        app.mt._dispatch_update({"_": "updateEncryption", "chat": {"_": "encryptedChatRequested"}})
        self.assertIsNone(app.core._secret)
