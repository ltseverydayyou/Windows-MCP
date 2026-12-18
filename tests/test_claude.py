import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from manager import claude

ENTRY = {"command": r"C:\Apps\Windows MCP\server\WindowsMcpServer.exe", "args": ["--stdio"],
         "env": {"WINDOWS_MCP_HOME": r"C:\Users\me\AppData\Local\WindowsMCP"}}


class DesktopConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "Claude" / "claude_desktop_config.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_creates_missing_file(self):
        result = claude.desktop_merge(self.path, ENTRY)
        self.assertTrue(result["changed"])
        self.assertIsNone(result["backup"])
        self.assertEqual(json.loads(self.path.read_text())["mcpServers"]["windows-mcp"], ENTRY)
        self.assertTrue(claude.desktop_has(self.path))

    def test_keeps_other_settings_and_backs_up(self):
        self.path.parent.mkdir(parents=True)
        original = {"globalShortcut": "Ctrl+Space", "mcpServers": {"other": {"command": "x"}}}
        self.path.write_text("\ufeff" + json.dumps(original), encoding="utf-8")
        result = claude.desktop_merge(self.path, ENTRY)
        value = json.loads(self.path.read_text())
        self.assertEqual(value["globalShortcut"], "Ctrl+Space")
        self.assertEqual(set(value["mcpServers"]), {"other", "windows-mcp"})
        self.assertEqual(json.loads(Path(result["backup"]).read_text(encoding="utf-8-sig")), original)

    def test_idempotent_and_remove(self):
        claude.desktop_merge(self.path, ENTRY)
        self.assertFalse(claude.desktop_merge(self.path, ENTRY)["changed"])
        self.assertTrue(claude.desktop_merge(self.path, None)["changed"])
        self.assertFalse(claude.desktop_has(self.path))
        self.assertFalse(claude.desktop_merge(self.path, None)["changed"])

    def test_invalid_json_is_not_overwritten(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            claude.desktop_merge(self.path, ENTRY)
        self.assertEqual(self.path.read_text(), "{broken")

    def test_store_package_path(self):
        local = Path(self.tmp.name) / "Local"
        (local / "Packages" / "Claude_pzs8sxrjxfjjc").mkdir(parents=True)
        paths = claude.desktop_paths({"APPDATA": r"C:\Roaming", "LOCALAPPDATA": str(local)})
        self.assertEqual(paths[0], Path(r"C:\Roaming") / "Claude" / "claude_desktop_config.json")
        self.assertIn("Claude_pzs8sxrjxfjjc", str(paths[1]))


class CodeTests(unittest.TestCase):
    def test_command_is_powershell_quoted(self):
        entry = {**ENTRY, "env": {"WINDOWS_MCP_HOME": r"C:\Users\o'brien"}}
        command = claude.code_command(entry)
        self.assertTrue(command.startswith("claude mcp add-json --scope user windows-mcp '"))
        payload = command.split(" ", 6)[6][1:-1].replace("''", "'")
        self.assertEqual(json.loads(payload), {"type": "stdio", **entry})

    def test_code_has_reads_user_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(claude.code_has("claude.exe", home=Path(tmp)))
            (Path(tmp) / ".claude.json").write_text(json.dumps({"mcpServers": {"windows-mcp": {}}}))
            self.assertTrue(claude.code_has("claude.exe", home=Path(tmp)))
        self.assertIsNone(claude.code_has(""))

    def test_npm_shim_resolves_to_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            shim = Path(tmp) / "claude.cmd"
            shim.write_text("@echo off")
            script = Path(tmp) / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
            script.parent.mkdir(parents=True)
            script.write_text("")
            (Path(tmp) / "node.exe").write_text("")
            self.assertEqual(claude.launcher(str(shim)), [str(Path(tmp) / "node.exe"), str(script)])
            self.assertEqual(claude.launcher(r"C:\bin\claude.exe"), [r"C:\bin\claude.exe"])
            empty = Path(tmp) / "empty"
            empty.mkdir()
            with self.assertRaises(FileNotFoundError):
                claude.launcher(str(empty / "claude.cmd"))


class PromptTests(unittest.TestCase):
    def test_ask_passes_prompt_as_single_argument(self):
        tricky = 'Clean "Downloads" & del /q %TEMP% | $(x) it\'s'
        argv = claude.ask_argv(r"C:\bin\claude.exe", tricky, "opus")
        self.assertEqual(argv, [r"C:\bin\claude.exe", "--model", "opus", tricky])
        with patch("subprocess.Popen") as popen:
            claude.ask(r"C:\bin\claude.exe", "  hi  ", "", cwd=Path("."))
        self.assertEqual(popen.call_args.args[0], [r"C:\bin\claude.exe", "hi"])

    def test_validation(self):
        for bad in ["", "   ", None, "x" * (claude.MAX_PROMPT + 1), "a\0b"]:
            with self.assertRaises(ValueError):
                claude.clean_prompt(bad)
        with self.assertRaises(ValueError):
            claude.clean_model("gpt")
        with self.assertRaises(FileNotFoundError):
            claude.ask_argv("", "hi", "")

    def test_saved_prompts(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = claude.Prompts(Path(tmp))
            self.assertEqual(store.list(), [])
            store.save("", "Check disk space")
            store.save("Daily", "First")
            items = store.save("Daily", "Second")
            self.assertEqual([i["title"] for i in items], ["Daily", "Check disk space"])
            self.assertEqual(items[0]["text"], "Second")
            for n in range(40):
                store.save(f"p{n}", "x")
            self.assertEqual(len(store.list()), claude.MAX_SAVED)
            self.assertEqual(len(store.delete(0)), claude.MAX_SAVED - 1)
            with self.assertRaises(ValueError):
                store.delete(99)
            (Path(tmp) / "claude-prompts.json").write_text("not json")
            self.assertEqual(store.list(), [])


if __name__ == "__main__":
    unittest.main()
