import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from manager.interface import Interface, bundle
from manager.runtime import Runtime
from manager.storage import Secrets, Settings

ROOT = Path(__file__).resolve().parents[1]


class MaintenanceTests(unittest.TestCase):
    def test_asset_revision_and_manual_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "assets"
            shutil.copytree(ROOT / "assets", root)
            ui = Interface(root)
            self.assertEqual(ui.prefix, Interface(root).prefix)
            previous = ui.prefix
            (root / "app.js").write_bytes(b"revised")
            ui.refresh(False)
            self.assertNotEqual(previous, ui.prefix)
            changed = ui.prefix
            start = Mock()
            response = ui({"REQUEST_METHOD": "GET", "PATH_INFO": changed + "app.js"}, start)
            self.assertEqual(response, [b"revised"])
            self.assertIn(("Cache-Control", "no-store"), start.call_args.args[1])
            before = ui.digest
            ui.refresh()
            self.assertNotEqual(changed, ui.prefix)
            self.assertEqual(before, ui.digest)
            for path in [previous + "app.js", changed + "app.js", ui.prefix + "../manager-settings.json", ui.prefix + "tunnel-client.exe"]:
                ui({"REQUEST_METHOD": "GET", "PATH_INFO": path}, start)
                self.assertEqual(start.call_args.args[0], "404 Not Found")
            bundle(root, Path(tmp))
            import runpy
            module = Mock(BUNDLE=runpy.run_path(str(Path(tmp) / "windows_mcp_ui.py"))["BUNDLE"])
            (root / "app.js").write_bytes(b"stale")
            with patch.dict("sys.modules", {"windows_mcp_ui": module}), patch("sys.frozen", True, create=True):
                frozen = Interface(root)
                self.assertEqual(frozen.files["app.js"][1], b"revised")
                self.assertEqual(frozen.digest, before)

    def test_missing_credential_does_not_block_local_checks(self):
        runtime = Runtime.__new__(Runtime)
        runtime.home = Path(".")
        runtime.preflight = Mock(return_value={"ok": True, "tool_count": 85})
        runtime.secrets = Mock()
        runtime.secrets.get.return_value = ""
        runtime.settings = Mock()
        runtime.logs = Mock()
        runtime.configure = Mock()
        with patch.dict(os.environ, {"CONTROL_PLANE_API_KEY": "old", "OPENAI_API_KEY": "other",
                                     "CONTROL_PLANE_BASE_URL": "https://example.invalid", "MCP_COMMAND": "bad"}, clear=True):
            self.assertFalse(set(runtime._environment()).intersection(os.environ))
            self.assertTrue(runtime.doctor()["local_only"])
            runtime.configure.assert_not_called()

    def test_credential_read_failure_preserves_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "runtime-key.dpapi"
            path.write_bytes(b"locked")
            with patch("manager.storage.win32crypt.CryptUnprotectData", side_effect=OSError("locked")):
                store = Secrets(root)
                self.assertFalse(store.get())
                self.assertTrue(store.problem)
                self.assertEqual(path.read_bytes(), b"locked")
            with patch("manager.storage.win32crypt.CryptUnprotectData", return_value=(None, b"saved")), patch.dict(os.environ, {"CONTROL_PLANE_API_KEY": "unrelated"}):
                self.assertEqual(Secrets(root).get(), "saved")

    def test_settings_keep_offline_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = str(root / "disconnected")
            (root / "manager-settings.json").write_text(json.dumps({"allowed_roots": [folder], "theme": "light"}))
            settings = Settings(root)
            self.assertEqual(settings.update({"compact": False})["allowed_roots"], [folder])
            self.assertEqual(settings.snapshot()["theme"], "light")
            with self.assertRaises(ValueError):
                settings.update({"allowed_roots": [str(root / "missing")]})

    def test_health_needs_ready_and_poll(self):
        def probe(details, ready=200):
            with patch("manager.runtime.http.client.HTTPConnection") as ctor:
                responses = []
                for code in (200, 200, ready):
                    res = Mock(status=code)
                    res.read.return_value = json.dumps({"details": details}).encode()
                    responses.append(res)
                ctor.return_value.getresponse.side_effect = responses
                return Runtime.probe("http://127.0.0.1:23456")
        ok = {"last_success": "timestamp", "consecutive_failures": 0}
        self.assertTrue(probe(ok)[1])
        self.assertFalse(probe(ok, 503)[1])
        self.assertFalse(probe({})[1])
        self.assertFalse(probe(dict(ok, consecutive_failures=1))[1])
        self.assertIn("denied", probe({"http_status": 401})[2])

    def test_fresh_health_file_and_owned_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Mock(home=Path(tmp))
            settings.snapshot.return_value = {"profile": "sample", "auto_reconnect": True}
            with patch("manager.runtime.threading.Thread"), patch("manager.runtime.subprocess.Popen") as popen, patch("manager.runtime.win32job") as job, patch("manager.runtime.subprocess.CREATE_NO_WINDOW", 0, create=True), patch("manager.runtime.subprocess.CREATE_NEW_PROCESS_GROUP", 0, create=True):
                job.QueryInformationJobObject.return_value = {"BasicLimitInformation": {"LimitFlags": 0}}
                job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 1
                popen.return_value.poll.return_value = None
                run = Runtime(settings, Mock(), Mock())
                run.configure = Mock()
                run._tunnel = Mock(return_value="tunnel-client.exe")
                run._environment = Mock(return_value={})
                old = run.health_file
                old.write_text("http://127.0.0.1:9999")
                run.start()
                run.start()
                self.assertEqual(popen.call_count, 1)
                args = popen.call_args.args[0]
                self.assertNotEqual(old, run.health_file)
                self.assertEqual(args[args.index("--health.url-file") + 1], str(run.health_file))
                self.assertEqual(run.health_url(), "")
                run.health_file.write_text("http://127.0.0.1:1234@elsewhere")
                self.assertEqual(run.health_url(), "")
                run.close()
                job.TerminateJobObject.assert_called_once()
                self.assertFalse(run.status()["ready"])
