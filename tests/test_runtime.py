from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import psutil
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
import server
import tools_v3 as tools


class Files(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="v3-test-", dir=Path(__file__).parent))

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_atomic_edits_preserve_bom_and_crlf(self):
        file = self.root / "sample.txt"
        raw = b"\xef\xbb\xbfalpha\r\nbeta\r\n"
        file.write_bytes(raw)
        result = tools.edit_file(str(file), [{"old_text": "alpha", "new_text": "omega"}],
                                 expected_sha256=hashlib.sha256(raw).hexdigest())
        self.assertEqual(file.read_bytes(), b"\xef\xbb\xbfomega\r\nbeta\r\n")
        self.assertTrue(result["changed"])
        self.assertFalse(list(self.root.glob(".pc-mcp-*")))

    def test_invalid_multi_edit_writes_nothing(self):
        file = self.root / "sample.txt"
        file.write_bytes(b"alpha\r\nbeta\r\n")
        before = file.read_bytes()
        with self.assertRaises(ValueError):
            tools.edit_file(str(file), [{"old_text": "alpha", "new_text": "changed"}, {"old_text": "missing", "new_text": "x"}])
        self.assertEqual(file.read_bytes(), before)
        with self.assertRaises(ValueError):
            tools.edit_file(str(file), [{"old_text": "alpha", "new_text": "x"}], expected_sha256="0" * 64)
        self.assertEqual(file.read_bytes(), before)

    def test_dry_run_and_exact_counts(self):
        file = self.root / "sample.txt"
        file.write_text("a a", encoding="utf-8")
        with self.assertRaises(ValueError):
            tools.edit_file(str(file), [{"old_text": "a", "new_text": "b"}])
        tools.edit_file(str(file), [{"old_text": "a", "new_text": "b", "expected_count": 2}], dry_run=True)
        self.assertEqual(file.read_text(), "a a")

    def test_utf16_and_hash(self):
        file = self.root / "unicode.txt"
        file.write_bytes("hello Ж\r\nsecond".encode("utf-16"))
        result = server.read_text_file(str(file), start_line=1, end_line=1)
        self.assertEqual(result["text"], "hello Ж")
        self.assertEqual(result["sha256"], hashlib.sha256(file.read_bytes()).hexdigest())

    def test_binary_round_trip_and_overwrite_guard(self):
        file = self.root / "binary.dat"
        raw = bytes(range(256)) * 100
        tools.write_file_chunk(str(file), base64.b64encode(raw[:10000]).decode(), expected_size=0)
        tools.write_file_chunk(str(file), base64.b64encode(raw[10000:]).decode(), offset=10000, expected_size=10000)
        output = bytearray()
        pos = 0
        while True:
            result = tools.read_file_chunk(str(file), offset=pos, length=701)
            output.extend(base64.b64decode(result["data"]))
            pos = result["next_offset"]
            if result["eof"]:
                break
        self.assertEqual(bytes(output), raw)
        with self.assertRaises(FileExistsError):
            tools.write_file_chunk(str(file), "eA==")
        self.assertEqual(file.read_bytes(), raw)

    def test_write_and_replace_no_newline_loss(self):
        file = self.root / "source.txt"
        server.write_text_file(str(file), "a\r\nb\r\n")
        with self.assertRaises(FileExistsError):
            server.write_text_file(str(file), "changed")
        server.replace_in_file(str(file), "a", "c")
        self.assertEqual(file.read_bytes(), b"c\r\nb\r\n")

    def test_paging_and_filtered_search(self):
        for i in range(6):
            (self.root / f"f{i}.txt").write_text("needle\n", encoding="utf-8")
        node = self.root / "node_modules"
        node.mkdir()
        (node / "ignored.txt").write_text("needle", encoding="utf-8")
        (self.root / "binary.bin").write_bytes(b"\x00needle")
        first = server.list_directory(str(self.root), max_entries=2, glob_pattern="*.txt")
        second = server.list_directory(str(self.root), max_entries=2, offset=first["next_offset"], glob_pattern="*.txt")
        self.assertEqual(first["total_count"], 6)
        self.assertTrue(first["has_more"])
        self.assertNotEqual(first["entries"][0]["name"], second["entries"][0]["name"])
        result = server.search_text(str(self.root), "needle")
        self.assertEqual(result["match_count"], 6)
        self.assertEqual(tools.find_files(str(self.root), "*.txt")["count"], 6)

    def test_archive_round_trip_and_atomic_failure(self):
        source = self.root / "source"
        source.mkdir()
        (source / "empty").mkdir()
        (source / "hello.txt").write_text("Ж 🙂", encoding="utf-8")
        archive = self.root / "data.zip"
        tools.create_archive(str(source), str(archive))
        dest = self.root / "unpacked"
        tools.extract_archive(str(archive), str(dest))
        self.assertEqual((dest / "source" / "hello.txt").read_text(encoding="utf-8"), "Ж 🙂")
        self.assertTrue((dest / "source" / "empty").is_dir())
        with self.assertRaises(FileExistsError):
            tools.extract_archive(str(archive), str(dest))

    def test_zip_rejects_traversal_and_device_names(self):
        for i, name in enumerate(["../escape.txt", "C:/escape.txt", "safe/../../escape.txt", "CON.txt", "file.txt:stream", "safe/file. "]):
            archive = self.root / f"bad{i}.zip"
            with zipfile.ZipFile(archive, "w") as output:
                output.writestr(name, "no")
            dest = self.root / f"bad{i}"
            with self.assertRaises(ValueError):
                tools.extract_archive(str(archive), str(dest))
            self.assertFalse(dest.exists())
        self.assertFalse(list(self.root.glob(".pc-mcp-extract-*")))

    def test_copy_and_move_self_guard(self):
        source = self.root / "source"
        source.mkdir()
        (source / "f.txt").write_text("source")
        with self.assertRaises(ValueError):
            server.move_path(str(source), str(source), overwrite=True)
        with self.assertRaises(ValueError):
            tools.copy_path(str(source), str(source / "child"))
        target = self.root / "copy"
        tools.copy_path(str(source), str(target))
        self.assertEqual((target / "f.txt").read_text(), "source")
        self.assertEqual((source / "f.txt").read_text(), "source")

    def test_tail_large_file(self):
        file = self.root / "large.log"
        file.write_text("x\n" * 10000 + "last\n", encoding="utf-8")
        result = tools.tail_file(str(file), lines=2, max_bytes=1024)
        self.assertEqual(result["text"], "x\nlast")
        self.assertTrue(result["byte_limit_reached"])

    def test_protected_roots_and_escape(self):
        roots = server.ROOTS
        all_files = server.CONFIG["allow_all_filesystem"]
        try:
            server.ROOTS = [self.root]
            server.CONFIG["allow_all_filesystem"] = False
            with self.assertRaises(PermissionError):
                server.guard_path(str(self.root.parent / "outside.txt"))
            with self.assertRaises(PermissionError):
                tools._root_guard(self.root)
            with self.assertRaises(PermissionError):
                tools._root_guard(self.root.parent)
        finally:
            server.ROOTS = roots
            server.CONFIG["allow_all_filesystem"] = all_files

    def test_recycle_and_restore_owned_test_file(self):
        import uuid
        from time import monotonic, sleep
        from win32com.client import Dispatch
        name = "pc-mcp-test-" + uuid.uuid4().hex + ".txt"
        file = self.root / name
        file.write_text("MCP recycle integration test", encoding="utf-8")
        try:
            result = tools.recycle_path(str(file))
        except OSError as exc:
            self.assertIn("unavailable", str(exc))
            self.assertTrue(file.exists(), "Recycle refusal must preserve the source file")
            return
        self.assertFalse(result["exists"])
        server.pythoncom.CoInitialize()
        try:
            application = Dispatch("Shell.Application")
            recycle = application.NameSpace(10)
            found = False
            for item in recycle.Items():
                if item.Name in {name, Path(name).stem} or str(item.Path).casefold() == result["recycle_bin_path"].casefold():
                    found = True
                    item.InvokeVerb("undelete")
                    break
            self.assertTrue(found, "Owned test file was not found in the Recycle Bin")
            deadline = monotonic() + 5
            while not file.exists() and monotonic() < deadline:
                sleep(0.1)
            self.assertTrue(file.exists(), "Could not restore the owned test file")
        finally:
            item = recycle = application = None
            server.pythoncom.CoUninitialize()

    def test_region_coordinates(self):
        rect = server.list_monitors()[0]["rect"]
        shot = server.take_screenshot(target="region", x=rect["left"] + 10, y=rect["top"] + 10,
                                      width=120, height=80, max_width=60)
        meta = shot[0]
        self.assertEqual((meta["width"], meta["height"]), (60, 40))
        self.assertEqual(meta["coordinate_map"]["origin_x"], rect["left"] + 10)
        self.assertEqual(meta["coordinate_map"]["screen_pixels_per_image_x"], 2)


class Jobs(unittest.TestCase):
    def tearDown(self):
        tools.shutdown_jobs()
        tools.JOBS.clear()

    def test_unicode_and_incremental_output(self):
        job = tools.start_job(executable=sys.executable, arguments=["-u", "-c", "import time; print('Ж 🙂',flush=True); time.sleep(0.6); print('last',flush=True)"])
        first = tools.get_job(job["job_id"], wait_seconds=0.3)
        final = tools.get_job(job["job_id"], stdout_offset=first["stdout"]["next_offset"], wait_seconds=3)
        self.assertEqual(first["stdout"]["text"] + final["stdout"]["text"], "Ж 🙂\r\nlast\r\n")
        self.assertEqual(final["exit_code"], 0)
        tools.forget_job(job["job_id"])
        self.assertEqual(tools.list_jobs()["count"], 0)

    def test_stdin_and_eof(self):
        job = tools.start_job(executable=sys.executable, arguments=["-u", "-c", "import sys; print(sys.stdin.read().upper())"])
        tools.write_job_input(job["job_id"], "hello Ж", close_stdin=True)
        result = tools.get_job(job["job_id"], wait_seconds=3)
        self.assertIn("HELLO Ж", result["stdout"]["text"])
        self.assertEqual(result["exit_code"], 0)

    def test_timeout_kills_child_processes(self):
        code = "import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); print(p.pid,flush=True); time.sleep(60)"
        result = tools.run_command(sys.executable, ["-u", "-c", code], timeout_seconds=1)
        self.assertTrue(result["timed_out"])
        child = int(result["stdout"].strip())
        self.assertFalse(psutil.pid_exists(child))

    def test_cancellation(self):
        job = tools.start_job(executable=sys.executable, arguments=["-c", "import time; time.sleep(60)"])
        result = tools.cancel_job(job["job_id"])
        self.assertEqual(result["status"], "cancelled")
        self.assertFalse(psutil.pid_exists(job["pid"]))

    def test_bounded_output_reports_dropped_bytes(self):
        old = server.CONFIG["max_job_output_bytes"]
        try:
            server.CONFIG["max_job_output_bytes"] = 65536
            job = tools.start_job(executable=sys.executable, arguments=["-u", "-c", "import sys; sys.stdout.write('x'*200000)"])
            result = tools.get_job(job["job_id"], wait_seconds=3)
            self.assertEqual(result["stdout"]["dropped_bytes"], 200000 - 65536)
            self.assertLessEqual(len(result["stdout"]["text"]), 65536)
        finally:
            server.CONFIG["max_job_output_bytes"] = old

    def test_powershell_utf8(self):
        result = server.run_powershell("[Console]::Write('Ж 🙂 café')", timeout_seconds=5)
        self.assertEqual(result["stdout"], "Ж 🙂 café")
        self.assertEqual(result["exit_code"], 0)

    def test_shell_disable_and_active_job_limit(self):
        old_enabled = server.CONFIG["shell_enabled"]
        old_active = server.CONFIG["max_active_jobs"]
        try:
            server.CONFIG["shell_enabled"] = False
            with self.assertRaises(PermissionError):
                tools.start_job(command="'test'")
            server.CONFIG["shell_enabled"] = True
            server.CONFIG["max_active_jobs"] = 1
            job = tools.start_job(executable=sys.executable, arguments=["-c", "import time; time.sleep(30)"])
            with self.assertRaises(RuntimeError):
                tools.start_job(command="'test'")
            tools.cancel_job(job["job_id"])
        finally:
            server.CONFIG["shell_enabled"] = old_enabled
            server.CONFIG["max_active_jobs"] = old_active


class Git(unittest.TestCase):
    def test_local_git_inspection(self):
        if not shutil.which("git.exe"):
            self.skipTest("Git is not installed")
        with tempfile.TemporaryDirectory(prefix="v3-git-", dir=Path(__file__).parent) as folder:
            def run(*args):
                result = tools.run_command("git.exe", ["-C", folder, *args], cwd=folder)
                self.assertEqual(result["exit_code"], 0, result["stderr"])
            run("-c", "init.defaultBranch=main", "init")
            file = Path(folder) / "hello.txt"
            file.write_text("before\n")
            run("add", "--", "hello.txt")
            run("-c", "user.name=MCP Test", "-c", "user.email=mcp-test@localhost", "commit", "-m", "Temporary MCP test")
            self.assertTrue(tools.git_status(folder)["clean"])
            file.write_text("after\n")
            (Path(folder) / "new Ж.txt").write_text("new", encoding="utf-8")
            self.assertEqual(tools.git_status(folder)["count"], 2)
            self.assertIn("+after", tools.git_diff(folder, paths=["hello.txt"])["diff"])
            self.assertEqual(tools.git_log(folder)["commits"][0]["subject"], "Temporary MCP test")


def unpack(result):
    data = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if data is not None:
        return data
    return json.loads(next(item.text for item in result.content if item.type == "text"))


class Protocol(unittest.TestCase):
    def test_mcp_round_trip_and_desktop(self):
        async def verify():
            from mcp import ClientSession
            from mcp.client.stdio import StdioServerParameters, stdio_client
            params = StdioServerParameters(command=sys.executable, args=[str(Path(server.__file__))], cwd=str(Path(__file__).parent))
            with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as errors:
                async with stdio_client(params, errlog=errors) as (reader, writer):
                    async with ClientSession(reader, writer, read_timeout_seconds=20) as client:
                        init = await client.initialize()
                        info = getattr(init, "server_info", None) or getattr(init, "serverInfo", None)
                        self.assertEqual(info.version, "1.0.0")
                        listed = await client.list_tools()
                        names = {tool.name for tool in listed.tools}
                        self.assertGreaterEqual(len(names), 70)
                        self.assertTrue({"run_powershell", "take_screenshot", "act_on_ui_element", "get_server_status", "start_job", "edit_file", "read_file_chunk", "git_status"} <= names)
                        for name, args in [("get_server_status", {}), ("get_network_adapters", {}), ("list_network_connections", {"max_entries": 5}),
                                           ("get_clipboard_text", {}), ("inspect_window_ui", {"max_depth": 1, "max_elements": 15}),
                                           ("get_desktop_state", {"include_ui": False}),
                                           ("take_screenshot", {"target": "monitor", "max_width": 400})]:
                            result = await client.call_tool(name, args)
                            self.assertFalse(getattr(result, "is_error", getattr(result, "isError", False)), name)
                        result = await client.call_tool("run_powershell", {"command": "[Console]::Write('protocol Ж 🙂')", "timeout_seconds": 5})
                        self.assertEqual(unpack(result)["stdout"], "protocol Ж 🙂")
                        print(json.dumps({"protocol": "passed", "tools": len(names), "version": info.version}))
        asyncio.run(verify())


if __name__ == "__main__":
    unittest.main(verbosity=2)
