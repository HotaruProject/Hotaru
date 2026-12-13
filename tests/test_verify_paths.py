import io
import logging
import unittest
from unittest.mock import Mock

from PIL import Image

from hotaru.observatory import SecretRedactionFilter, _Bridge
from relay.inline import _coerce_cb_bytes, _scale_banner_640x360


class VerifyPathTests(unittest.TestCase):
    def test_redaction_keeps_named_and_positional_formatting(self):
        for fmt, args, expected in (
            ("status=%d %s", (403, "password=example-secret"), "status=403 password=[redacted]"),
            ("status=%(code)d %(detail)s", ({"code": 403, "detail": "password=example-secret"},), "status=403 password=[redacted]"),
        ):
            with self.subTest(fmt=fmt):
                record = logging.LogRecord("hotaru.test", logging.INFO, __file__, 0, fmt, args, None)
                self.assertTrue(SecretRedactionFilter().filter(record))
                self.assertEqual(record.getMessage(), expected)

    def test_banner_uses_installed_image_backend(self):
        source = io.BytesIO()
        Image.new("RGB", (32, 24), color="gray").save(source, format="PNG")
        with Image.open(io.BytesIO(_scale_banner_640x360(source.getvalue()))) as scaled:
            self.assertEqual(scaled.size, (640, 360))
            self.assertEqual(scaled.format, "PNG")

    def test_callback_byte_list_checks_each_item(self):
        self.assertEqual(_coerce_cb_bytes([0, 255]), b"\x00\xff")
        self.assertIsNone(_coerce_cb_bytes([256]))
        self.assertIsNone(_coerce_cb_bytes(["1"]))

    def test_native_mtproto_reconnect_keeps_expected_warning_filtering(self):
        sink = Mock()
        bridge = _Bridge(sink)
        for logger, message, args, routine in (
            ("goygram.mtproto", "MTProto connection lost (%s, pending=%d), reconnecting in %.1fs",
             ("ConnectionClosedError", 3, 1.0), True),
            ("goygram.mtproto", "MTProto reconnect failed: %s", ("TimeoutError",), True),
            ("goygram.mtproto", "MTProto reconnect failed: %s", ("OSError",), False),
            ("goygram.mtproto", "MTProto reconnect failed: %s", ("ValueError",), False),
            ("goygram.other", "MTProto reconnect failed: %s", ("TimeoutError",), False),
        ):
            with self.subTest(logger=logger, args=args):
                record = logging.LogRecord(logger, logging.ERROR, __file__, 0, message, args, None)
                bridge.emit(record)
                self.assertEqual(sink.emit.call_args.kwargs.get("routine_transport", False), routine)
