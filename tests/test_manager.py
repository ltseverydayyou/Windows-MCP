from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from manager.downloads import verify_digest
from manager.service import BridgeAPI, Service
from manager.storage import Logs, Secrets, Settings


class Storage(unittest.TestCase):
    def test_defaults_keep_elevation_and_startup_off(self):
        with tempfile.TemporaryDirectory() as path:
            settings = Settings(Path(path))
            for key in ("admin_mode", "run_at_login", "auto_start", "remember_key", "allow_all_filesystem"):
                self.assertFalse(settings.snapshot()[key], key)

    def test_settings_write_runtime_permissions(self):
        with tempfile.TemporaryDirectory() as path:
            home = Path(path)
            settings = Settings(home)
            settings.update({"shell_enabled": False, "file_write_enabled": False, "accent": "#8b5cf6"})
            runtime = json.loads((home / "config.json").read_text())
            self.assertFalse(runtime["shell_enabled"])
            self.assertFalse(runtime["file_write_enabled"])
            self.assertNotIn("admin_mode", runtime)
            self.assertEqual(Settings(home).snapshot()["accent"], "#8b5cf6")

    def test_invalid_settings_are_atomic(self):
        with tempfile.TemporaryDirectory() as path:
            settings = Settings(Path(path))
            before = settings.snapshot()
            with self.assertRaises(ValueError):
                settings.update({"profile": "../not-a-profile"})
            self.assertEqual(settings.snapshot(), before)
            with self.assertRaises(ValueError):
                settings.update({"admin_mode": "true"})
            self.assertFalse(settings.snapshot()["admin_mode"])

    def test_remembered_key_uses_dpapi_and_never_plaintext(self):
        with tempfile.TemporaryDirectory() as path:
            home = Path(path)
            key = "WindowsMCP-TEST-NOT-A-REAL-KEY"
            secrets = Secrets(home)
            secrets.set(key, True)
            self.assertNotIn(key.encode(), secrets.path.read_bytes())
            self.assertEqual(Secrets(home).get(), key)
            secrets.set("", False)
            self.assertEqual(secrets.get(), key)
            self.assertFalse(secrets.path.exists())
            secrets.clear()
            self.assertEqual(secrets.get(), "")

    def test_logs_redact_keys_and_stay_bounded(self):
        with tempfile.TemporaryDirectory() as path:
            home = Path(path)
            secrets = Secrets(home)
            key = "WindowsMCP-TEST-NOT-A-REAL-KEY"
            secrets.set(key, False)
            logs = Logs(home, secrets)
            logs.add("Authorization: Bearer " + key)
            self.assertNotIn(key, logs.path.read_text())
            self.assertIn("[redacted]", logs.path.read_text())
            for i in range(1100):
                logs.add("Test event " + str(i))
            self.assertEqual(len(logs.read()["rows"]), 1000)
            self.assertTrue(logs.read(after=1)["dropped"])

    def test_checksum_mismatch_is_rejected(self):
        verify_digest(b"verified", hashlib.sha256(b"verified").hexdigest())
        with self.assertRaises(ValueError):
            verify_digest(b"changed", hashlib.sha256(b"verified").hexdigest())


class Manager(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.service = Service(Path(self.temp.name))
        self.api = BridgeAPI(self.service)

    def tearDown(self):
        self.service.close()
        self.temp.cleanup()

    def test_key_api_never_returns_the_key(self):
        key = "WindowsMCP-TEST-NOT-A-REAL-KEY"
        result = self.api.call("set_key", {"key": key, "remember": False})
        self.assertTrue(result["ok"])
        self.assertNotIn(key, json.dumps(result))
        self.assertNotIn(key, json.dumps(self.api.call("status")))
        self.assertNotIn(key, (self.service.home / "manager-settings.json").read_text())

    def test_unknown_action_cannot_execute_commands(self):
        result = self.api.call("run_powershell", {"command": "Write-Output test"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "Unknown manager action")

    def test_missing_key_does_not_start_a_tunnel(self):
        result = self.api.call("start")
        self.assertTrue(result["ok"])
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            ops = list(self.service.ops.values())
            if ops and ops[0]["state"] != "running":
                break
            time.sleep(.02)
        self.assertEqual(ops[0]["state"], "error")
        self.assertIsNone(self.service.runtime.proc)
        self.assertFalse(self.service.runtime.wanted)

    def test_exports_exclude_secrets_and_dpapi_files(self):
        key = "WindowsMCP-TEST-NOT-A-REAL-KEY"
        self.service.set_key(key, True)
        self.service.logs.add("key=" + key)
        result = self.service.export_diagnostics()
        with zipfile.ZipFile(result["path"]) as archive:
            self.assertEqual(archive.namelist(), ["diagnostics.json"])
            self.assertNotIn(key, archive.read("diagnostics.json").decode())

    def test_local_stdio_config_has_no_runtime_key(self):
        self.service.set_key("WindowsMCP-TEST-NOT-A-REAL-KEY", False)
        config = self.service.stdio_config()
        self.assertNotIn("CONTROL_PLANE_API_KEY", config)
        value = json.loads(config)["mcpServers"]["windows-mcp"]
        self.assertIn("WINDOWS_MCP_HOME", value["env"])

    def test_setup_processes_are_cancelled_when_manager_closes(self):
        import threading
        errors = []
        def run():
            try:
                self.service.runtime._run([sys.executable, "-c", "import time; time.sleep(20)"], timeout=30, log_output=False)
            except Exception as exc:
                errors.append(str(exc))
        worker = threading.Thread(target=run)
        worker.start()
        deadline = time.monotonic() + 3
        while not self.service.runtime.commands and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(self.service.runtime.commands)
        self.service.runtime.close()
        worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        self.assertFalse(self.service.runtime.commands)

    def test_real_tunnel_profile_uses_env_key_and_private_port(self):
        from manager.downloads import find_tunnel
        if not find_tunnel(self.service.home):
            self.skipTest("No tunnel client is available")
        self.service.settings.update({"profile": "windows-mcp-test", "tunnel_id": "tunnel_00000000000000000000000000000000"})
        self.service.set_key("WindowsMCP-TEST-NOT-A-REAL-KEY", False)
        result = self.service.runtime.configure()
        profiles = list(Path(result["profile_dir"]).rglob("*.yaml"))
        self.assertTrue(profiles)
        content = "\n".join(path.read_text(encoding="utf-8") for path in profiles)
        self.assertIn("env:CONTROL_PLANE_API_KEY", content)
        self.assertIn("127.0.0.1:0", content)
        self.assertNotIn("WindowsMCP-TEST-NOT-A-REAL-KEY", content)

    def test_import_uses_windows_profile_folder_without_importing_key(self):
        from unittest.mock import patch
        base = self.service.home / "legacy-fixture"
        local = base / "Local"
        roaming = base / "Roaming"
        legacy = local / "OpenAI" / "pc-mcp"
        legacy.mkdir(parents=True)
        (legacy / "config.json").write_text(json.dumps({"allowed_roots": [str(Path.home())], "shell_enabled": True}))
        profile = roaming / "tunnel-client" / "pc-mcp.yaml"
        profile.parent.mkdir(parents=True)
        profile.write_text("control_plane:\n  tunnel_id: tunnel_11111111111111111111111111111111\n")
        (legacy / ".control-plane-key").write_text("This must not be read when key import is off")
        with patch.dict(os.environ, {"LOCALAPPDATA": str(local), "APPDATA": str(roaming)}):
            result = self.service.import_existing(False)
        self.assertFalse(result["key_imported"])
        self.assertEqual(self.service.settings.snapshot()["tunnel_id"], "tunnel_11111111111111111111111111111111")
        self.assertEqual(self.service.settings.snapshot()["profile"], "windows-mcp")
        self.assertEqual(self.service.secrets.get(), "")
        self.assertFalse(self.service.settings.snapshot()["admin_mode"])


class ProtocolPermissions(unittest.TestCase):
    def test_disabled_capabilities_reject_real_mcp_calls(self):
        async def verify(home):
            from mcp import ClientSession
            from mcp.client.stdio import StdioServerParameters, stdio_client
            root = Path(__file__).resolve().parents[1]
            env = {**os.environ, "WINDOWS_MCP_HOME": str(home)}
            command = StdioServerParameters(command=sys.executable, args=[str(root / "runtime" / "server.py")], env=env)
            with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as errors:
                async with stdio_client(command, errlog=errors) as (reader, writer):
                    async with ClientSession(reader, writer, read_timeout_seconds=15) as client:
                        await client.initialize()
                        for name, args in [("write_text_file", {"path": str(home / "must-not-exist.txt"), "content": "blocked"}),
                                           ("start_job", {"command": "Write-Output blocked"}),
                                           ("take_screenshot", {}), ("get_clipboard_text", {}),
                                           ("list_network_connections", {}), ("git_status", {"repo": str(root)})]:
                            result = await client.call_tool(name, args)
                            self.assertTrue(getattr(result, "is_error", getattr(result, "isError", False)), name)
                        result = await client.call_tool("get_server_status", {})
                        self.assertFalse(getattr(result, "is_error", getattr(result, "isError", False)))
        with tempfile.TemporaryDirectory() as path:
            home = Path(path)
            (home / "config.json").write_text(json.dumps({"shell_enabled": False, "file_write_enabled": False,
                 "screenshots_enabled": False, "clipboard_enabled": False, "network_enabled": False, "git_enabled": False}))
            asyncio.run(verify(home))
            self.assertFalse((home / "must-not-exist.txt").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
