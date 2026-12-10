import asyncio
import base64
import io
import json
import os
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

import av
from PIL import Image, ImageDraw
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
TOOLS = {"inspect_video", "get_video_frames", "capture_screen_video", "get_live_frames", "detect_motion", "compare_frames"}


def make_video(path):
    with av.open(str(path), "w") as c:
        s = c.add_stream("mpeg4", rate=10)
        s.width, s.height, s.pix_fmt = 320, 180, "yuv420p"
        for i in range(20):
            im = Image.new("RGB", (320, 180))
            draw = ImageDraw.Draw(im)
            pos = 20 if i < 5 else 100 if i < 10 else 180
            draw.rectangle((pos, 40, pos + 39, 79), fill="white")
            frame = av.VideoFrame.from_image(im)
            frame.pts = i
            frame.time_base = Fraction(1, 10)
            for packet in s.encode(frame):
                c.mux(packet)
        for packet in s.encode():
            c.mux(packet)


class VideoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "sample.mp4"
        make_video(self.path)
        self.config = {"allowed_roots": [str(self.root)], "allow_all_filesystem": False}
        self.write_config()
        self.session_cm = None

    def write_config(self):
        (self.root / "config.json").write_text(json.dumps(self.config), encoding="utf-8")

    async def connect(self, stack):
        exe = os.environ.get("WINDOWS_MCP_TEST_SERVER")
        command, args = (exe, []) if exe else (sys.executable, [str(ROOT / "runtime" / "server.py")])
        env = {**os.environ, "WINDOWS_MCP_HOME": str(self.root),
               "PYINSTALLER_RESET_ENVIRONMENT": "1", "PYTHONIOENCODING": "utf-8"}
        read, write = await stack.enter_async_context(stdio_client(StdioServerParameters(command=command, args=args, env=env)))
        session = await stack.enter_async_context(ClientSession(read, write, read_timeout_seconds=70))
        await session.initialize()
        return session

    async def call(self, session, name, args, error=False):
        result = await session.call_tool(name, args)
        self.assertEqual(bool(result.is_error), error, str(result.content)[:600])
        if error:
            return str(result.content)
        items = result.content
        meta = result.structured_content
        if meta is None:
            meta = json.loads(items[0].text)
        imgs = []
        for item in items:
            if item.type == "image":
                self.assertEqual(item.mime_type, "image/jpeg")
                with Image.open(io.BytesIO(base64.b64decode(item.data))) as im:
                    im.load()
                    imgs.append(im.copy())
        return meta, imgs

    async def test_catalog_metadata_frames_motion_compare(self):
        from contextlib import AsyncExitStack
        async with AsyncExitStack() as stack:
            s = await self.connect(stack)
            tools = await s.list_tools()
            self.assertEqual(len(tools.tools), json.loads((ROOT / "version.json").read_text())["tool_count"])
            self.assertTrue(TOOLS <= {t.name for t in tools.tools})
            p = str(self.path)
            meta, _ = await self.call(s, "inspect_video", {"path": p})
            self.assertEqual((meta["width"], meta["height"], meta["frame_count"]), (320, 180, 20))
            self.assertAlmostEqual(meta["fps_average"], 10)
            self.assertAlmostEqual(meta["duration_seconds"], 2)
            meta, imgs = await self.call(s, "get_video_frames", {"path": p, "frame_index": 4, "count": 4})
            self.assertEqual([f["frame_index"] for f in meta["frames"]], [4, 5, 6, 7])
            self.assertEqual(len(imgs), 4)
            self.assertGreater(imgs[0].getpixel((30, 50))[0], 200)
            self.assertLess(imgs[1].getpixel((30, 50))[0], 30)
            self.assertGreater(imgs[1].getpixel((110, 50))[0], 200)
            meta, imgs = await self.call(s, "get_video_frames", {"path": p, "start_seconds": 0.55, "count": 3, "interval_seconds": 0.25})
            self.assertEqual([f["timestamp_seconds"] for f in meta["frames"]], [0.6, 0.8, 1.1])
            self.assertEqual(len(imgs), 3)
            meta, imgs = await self.call(s, "get_video_frames", {"path": p, "frame_index": 19, "count": 3})
            self.assertTrue(meta["end_of_video"])
            self.assertEqual(len(imgs), 1)
            meta, imgs = await self.call(s, "compare_frames", {"path_a": p, "timestamp_a": 0.2, "timestamp_b": 0.8})
            self.assertEqual(len(imgs), 3)
            self.assertGreater(meta["changed_fraction"], 0.04)
            self.assertEqual(meta["changed_bbox"], [20, 40, 140, 80])
            meta, _ = await self.call(s, "detect_motion", {"path": p, "duration_seconds": 2, "sample_fps": 10})
            self.assertEqual(meta["motion_count"], 2)
            self.assertEqual(meta["samples"], 20)
            self.assertEqual([r["to_seconds"] for r in meta["comparisons"] if r["motion"]], [0.5, 1.0])
            for name, args in [("get_video_frames", {"path": p, "count": 9}),
                               ("inspect_video", {"path": str(self.root.parent / "outside.mp4")}),
                               ("get_video_frames", {"path": p, "frame_index": 3600}),
                               ("capture_screen_video", {"save_path": p, "duration_seconds": 1})]:
                await self.call(s, name, args, error=True)
            bad = self.root / "bad.mp4"
            bad.write_bytes(b"not a video")
            await self.call(s, "inspect_video", {"path": str(bad)}, error=True)
            a = self.root / "a.png"
            Image.new("RGB", (100, 100), "red").save(a)
            meta, imgs = await self.call(s, "compare_frames", {"path_a": str(a), "path_b": str(a)})
            self.assertEqual(meta["changed_fraction"], 0)
            self.assertIsNone(meta["changed_bbox"])
            self.assertEqual(len(imgs), 3)

    async def test_capture_and_round_trip(self):
        from contextlib import AsyncExitStack
        async with AsyncExitStack() as stack:
            s = await self.connect(stack)
            meta, _ = await self.call(s, "list_monitors", {})
            if isinstance(meta, dict):
                meta = meta.get("result", meta.get("monitors", meta))
            r = meta[0]["rect"]
            region = {"target": "region", "x": r["left"], "y": r["top"], "width": 160, "height": 120}
            meta, imgs = await self.call(s, "get_live_frames", {**region, "fps": 10, "count": 4})
            self.assertEqual(len(imgs), 4)
            self.assertEqual(imgs[0].size, (160, 120))
            stamps = [f["timestamp_seconds"] for f in meta["frames"]]
            self.assertEqual(stamps, sorted(set(stamps)))
            self.assertGreater(stamps[-1], 0.2)
            out = self.root / "recording.mp4"
            meta, _ = await self.call(s, "capture_screen_video", {**region, "save_path": str(out), "duration_seconds": 1.2, "fps": 15})
            self.assertGreaterEqual(meta["frames"], 3)
            self.assertGreater(meta["observed_fps"], 0)
            print("Real screen capture:", meta["frames"], "frames,", meta["observed_fps"], "observed FPS")
            self.assertTrue(out.is_file())
            meta, _ = await self.call(s, "inspect_video", {"path": str(out)})
            self.assertEqual((meta["width"], meta["height"]), (160, 120))
            meta, imgs = await self.call(s, "get_video_frames", {"path": str(out), "frame_index": 0, "count": 3})
            self.assertEqual(len(imgs), 3)
            self.assertEqual(list(self.root.glob(".mcp-video-*")), [])
            await self.call(s, "get_live_frames", {**region, "width": 0}, error=True)

    async def test_animated_window(self):
        from contextlib import AsyncExitStack
        import subprocess
        import uuid
        title = "Windows MCP Video Test " + uuid.uuid4().hex
        code = """import tkinter as tk, sys
root = tk.Tk()
root.title(sys.argv[1])
root.geometry('320x180+80+80')
root.attributes('-topmost', True)
canvas = tk.Canvas(root, bg='black', width=320, height=180, highlightthickness=0)
canvas.pack(fill='both', expand=True)
box = canvas.create_rectangle(0, 40, 40, 80, fill='white', outline='white')
i = 0
def tick():
    global i
    i = (i + 1) % 12
    x = i * 22
    canvas.coords(box, x, 40, x + 40, 80)
    root.after(100, tick)
tick()
root.after(20000, root.destroy)
root.mainloop()
"""
        proc = subprocess.Popen([sys.executable, "-c", code, title], creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            async with AsyncExitStack() as stack:
                s = await self.connect(stack)
                hwnd = None
                for _ in range(30):
                    meta, _ = await self.call(s, "list_windows", {"title_filter": title})
                    if isinstance(meta, dict):
                        meta = meta.get("result", meta.get("windows", meta))
                    if meta:
                        hwnd = meta[0]["hwnd"]
                        break
                    await asyncio.sleep(0.1)
                self.assertIsNotNone(hwnd, "Animated desktop test window did not appear")
                await asyncio.sleep(0.3)
                region = {"target": "window", "hwnd": hwnd}
                meta, imgs = await self.call(s, "get_live_frames", {**region, "fps": 10, "count": 5})
                self.assertEqual(meta["hwnd"], hwnd)
                self.assertEqual(len(imgs), 5)
                from PIL import ImageChops
                self.assertTrue(any(ImageChops.difference(imgs[0].convert("RGB"), im.convert("RGB")).getbbox()
                                    for im in imgs[1:]))
                out = self.root / "animated.mp4"
                record, _ = await self.call(s, "capture_screen_video", {**region, "save_path": str(out), "duration_seconds": 2, "fps": 30})
                self.assertGreater(record["frames"], 10)
                motion, _ = await self.call(s, "detect_motion", {"path": str(out), "duration_seconds": 2, "sample_fps": 10, "threshold": 30, "min_changed_fraction": 0.005})
                self.assertGreater(motion["motion_count"], 4)
                print("Animated window capture:", record["frames"], "frames,", record["observed_fps"], "observed FPS,", motion["motion_count"], "motion events")
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5)

    async def test_permissions(self):
        from contextlib import AsyncExitStack
        self.config["screenshots_enabled"] = False
        self.config["file_write_enabled"] = False
        self.write_config()
        async with AsyncExitStack() as stack:
            s = await self.connect(stack)
            await self.call(s, "get_live_frames", {"count": 1}, error=True)
            await self.call(s, "capture_screen_video", {"save_path": str(self.root / "denied.mp4")}, error=True)
            await self.call(s, "inspect_video", {"path": str(self.path)})
        self.config["screenshots_enabled"] = True
        self.write_config()
        async with AsyncExitStack() as stack:
            s = await self.connect(stack)
            await self.call(s, "capture_screen_video", {"save_path": str(self.root / "denied.mp4")}, error=True)
        self.config["filesystem_enabled"] = False
        self.write_config()
        async with AsyncExitStack() as stack:
            s = await self.connect(stack)
            for name in ("inspect_video", "get_video_frames", "detect_motion"):
                await self.call(s, name, {"path": str(self.path)}, error=True)
            await self.call(s, "compare_frames", {"path_a": str(self.path)}, error=True)
        self.assertFalse((self.root / "denied.mp4").exists())


if __name__ == "__main__":
    unittest.main()
