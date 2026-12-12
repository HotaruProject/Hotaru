import io
import logging
import unittest

from PIL import Image

from hotaru.observatory import SecretRedactionFilter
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
