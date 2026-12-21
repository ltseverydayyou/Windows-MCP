import json
import os
import shutil
import struct
import sys
import tempfile
import unittest
import zipfile
from contextlib import AsyncExitStack
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]


class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_artifacts_and_permissions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "config.json").write_text(json.dumps({"allowed_roots": [temp], "shell_enabled": False, "network_enabled": False}))
            exe = root / "sample.exe"
            shutil.copyfile(sys.executable, exe)
            bundle = root / "sample.zip"
            with zipfile.ZipFile(bundle, "w") as archive:
                archive.writestr("test/a", b"one")
                archive.writestr("test/b", b"two")
            dump = root / "sample.dmp"
            dump.write_bytes(struct.pack("<4sIIIIIQIII", b"MDMP", 0xA793, 1, 32, 0, 0, 0, 6, 32, 44) +
                             struct.pack("<IIIIQQ", 7, 0, 0xC0000005, 0, 0, 0x1234))
            packaged = os.environ.get("WINDOWS_MCP_TEST_SERVER")
            cmd, args = (packaged, []) if packaged else (sys.executable, [str(ROOT / "runtime" / "server.py")])
            env = {**os.environ, "WINDOWS_MCP_HOME": temp, "PYTHONIOENCODING": "utf-8"}
            async with AsyncExitStack() as stack:
                streams = await stack.enter_async_context(stdio_client(StdioServerParameters(command=cmd, args=args, env=env)))
                client = await stack.enter_async_context(ClientSession(*streams, read_timeout_seconds=20))
                await client.initialize()

                async def call(name, kwargs, *, error=False):
                    result = await client.call_tool(name, kwargs)
                    self.assertEqual(bool(result.is_error), error, str(result.content))
                    if not error:
                        return result.structured_content or json.loads(result.content[0].text)

                binary = await call("inspect_binary", {"path": str(exe), "max_symbols": 5})
                self.assertEqual(binary["format"], "PE")
                self.assertLessEqual(sum(len(row["symbols"]) for row in binary["imports"]), 5)
                page = await call("inspect_archive", {"path": str(bundle), "prefix": "test/", "max_entries": 1})
                self.assertEqual((page["entries"][0]["name"], page["next_offset"]), ("test/a", 1))
                summary = await call("inspect_minidump", {"path": str(dump)})
                self.assertEqual(summary["exception"]["code"], "0xc0000005")
                self.assertEqual(summary["exception"]["thread_id"], 7)
                process = await call("list_process_modules", {"pid": os.getpid(), "max_entries": 1})
                self.assertEqual(len(process["modules"]), 1)
                self.assertTrue(process["modules"][0].get("path"))
                await call("inspect_authenticode", {"path": str(exe)}, error=True)
                await call("resolve_dns", {"host": "localhost"}, error=True)
