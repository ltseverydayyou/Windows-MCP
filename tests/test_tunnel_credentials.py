import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from manager.runtime import Runtime
from manager.service import Service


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
            with self.assertRaisesRegex(ValueError, "Import a tunnel credential"):
                runtime._environment(True)


if __name__ == "__main__":
    unittest.main()
