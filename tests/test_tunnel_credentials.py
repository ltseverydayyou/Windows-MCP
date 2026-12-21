import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from manager.runtime import Runtime
from manager.service import BridgeAPI, Service


class TunnelCredentialTests(unittest.TestCase):
    def setUp(self):
        self.service = Service.__new__(Service)
        self.service.runtime = Mock()
        self.service.runtime.status.return_value = {"pid": None}
        self.service.browse = Mock()
        self.service.set_key = Mock()

    def test_import_local_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "runtime.key"
            data = b"\xef\xbb\xbftest-runtime-credential\r\n"
            path.write_bytes(data)
            self.service.browse.return_value = str(path)
            self.assertEqual(self.service.import_credential(), {
                "imported": True, "has_key": True, "remember_key": True})
            self.service.set_key.assert_called_once_with("test-runtime-credential", True)
            self.assertEqual(path.read_bytes(), data)

    def test_cancel_and_invalid_file(self):
        self.service.browse.return_value = ""
        self.assertEqual(self.service.import_credential(), {"imported": False})
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "runtime.key"
            self.service.browse.return_value = str(path)
            for data in (b"", b"two words", b"\xff", b"x" * 32769):
                with self.subTest(data_length=len(data)):
                    path.write_bytes(data)
                    with self.assertRaises(ValueError):
                        self.service.import_credential()
        self.service.set_key.assert_not_called()

    def test_no_replacement_while_connected(self):
        self.service.runtime.status.return_value = {"pid": 123}
        with self.assertRaises(RuntimeError):
            self.service.import_credential()
        self.service.browse.assert_not_called()

    def test_typed_key_is_write_only(self):
        del self.service.set_key
        self.service.secrets, self.service.logs, self.service.settings = Mock(), Mock(), Mock()
        api = BridgeAPI(self.service)
        for remember in (True, False):
            result = api.call("set_key", {"value": "  test-runtime-key  ", "remember": remember})
            self.assertEqual(result, {"ok": True, "data": {"has_key": True, "remember_key": remember}})
            self.service.secrets.set.assert_called_with("test-runtime-key", remember)
            self.service.settings.update.assert_called_with({"remember_key": remember})
            self.assertNotIn("test-runtime-key", str(self.service.logs.mock_calls))

    def test_invalid_key_or_active_tunnel_preserves_credentials(self):
        del self.service.set_key
        self.service.secrets = Mock()
        for value in (None, "", "a b", "a\x00b", "x" * 8193, "a\nb"):
            with self.assertRaises(ValueError):
                self.service.set_key(value, True)
        for status in ({"pid": 42}, {"pid": None, "wanted": True}):
            self.service.runtime.status.return_value = status
            with self.assertRaises(RuntimeError):
                self.service.set_key("replacement", True)
        self.service.secrets.set.assert_not_called()

    def test_internal_environment_only(self):
        runtime = Runtime.__new__(Runtime)
        runtime.home = Path(".")
        runtime.secrets = Mock()
        runtime.secrets.get.return_value = "test-runtime-credential"
        with patch.dict(os.environ, {"CONTROL_PLANE_API_KEY": "test-inherited"}, clear=True):
            self.assertNotIn("CONTROL_PLANE_API_KEY", runtime._environment())
            self.assertEqual(runtime._environment(True)["CONTROL_PLANE_API_KEY"], "test-runtime-credential")
            self.assertEqual(os.environ["CONTROL_PLANE_API_KEY"], "test-inherited")
            runtime.secrets.get.return_value = ""
            with self.assertRaisesRegex(ValueError, "Enter a runtime API key"):
                runtime._environment(True)


if __name__ == "__main__":
    unittest.main()
