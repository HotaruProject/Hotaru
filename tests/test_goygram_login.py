import base64
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from goygram import Session
from hotaru.login import extract_phone_code_hash, save_vault


class GoyGramLoginTests(unittest.TestCase):
    def test_phone_code_hash_lookup_uses_tl_fields(self):
        self.assertEqual(extract_phone_code_hash({"phone_code_hash": "hash"}), "hash")
        self.assertEqual(extract_phone_code_hash({"phone_code_hash": None, "code_hash": "alternate"}), "alternate")
        self.assertIsNone(extract_phone_code_hash({"phone_code_hash": 123}))

    def test_login_vault_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"GOYGRAM_VAULT_KEY": base64.b64encode(bytes(32)).decode("ascii")}):
            vault = Path(tmp) / "account.vault"
            app = SimpleNamespace(mt=SimpleNamespace(auth_key=b"\x01" * 256, server_salt=b"\x02" * 8), session=Session())
            save_vault(app, vault, "account", 123, "local-test", {"id": 1234}, {"dc_id": None, "dc": 2})
            self.assertEqual(vault.read_bytes()[:4], b"GGV3")
            self.assertEqual(Session.load(vault, "account").data, app.session.data)
            self.assertEqual(app.session.data["dc"], 2)
            self.assertEqual(app.self_id, 1234)
