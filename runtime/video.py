from __future__ import annotations

import io
import math
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path
from typing import Any

import av
from PIL import Image, ImageChops, ImageGrab, ImageStat

core: Any = None
MAX_FRAMES = 8
MAX_DECODE = 3600
MAX_PIXELS = 33_177_600
MAX_BYTES = 3_000_000
FORMATS = {".mp4": "mov", ".m4v": "mov", ".mov": "mov", ".mkv": "matroska",
           ".webm": "matroska", ".avi": "avi", ".wmv": "asf", ".mpeg": "mpeg",
           ".mpg": "mpeg", ".ts": "mpegts", ".m2ts": "mpegts"}
LOCK = threading.Lock()


@contextmanager
def exclusive():
    if not LOCK.acquire(blocking=False):
        raise RuntimeError("Another video operation is running; retry after it finishes")
    try:
        yield
    finally:
        LOCK.release()


def number(value, low, high, name):
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return value


def dimensions(width, height):
    number(width, 64, 1920, "max_width")
    number(height, 64, 1080, "max_height")


@contextmanager
def open_video(path):
    p = core.guard_path(path, must_exist=True)
    if not p.is_file():
        raise ValueError("A regular local video file is required")
    fmt = FORMATS.get(p.suffix.lower())
    if not fmt:
        raise ValueError("Unsupported video extension: " + p.suffix)
    with p.open("rb") as source, av.open(source, format=fmt, mode="r",
                                         options={"protocol_whitelist": "file", "enable_drefs": "0"},
                                         timeout=(10, 10)) as container:
        streams = [s for s in container.streams.video if not (s.disposition & av.stream.Disposition.attached_pic)]
        if not streams:
            raise ValueError("No video stream found")
        stream = streams[0]
        stream.codec_context.thread_count = 2
        if stream.width * stream.height > MAX_PIXELS:
            raise ValueError("Video exceeds the 8K decoded-pixel limit")
        yield p, container, stream


def origin(stream):
    return float((stream.start_time or 0) * stream.time_base)


def stamp(frame, stream):
    return None if frame.pts is None else round(float(frame.pts * frame.time_base) - origin(stream), 6)


def picture(frame, width, height):
    if frame.width * frame.height > MAX_PIXELS:
        raise ValueError("Decoded frame exceeds pixel limit")
    scale = min(1, width / frame.width, height / frame.height)
    return frame.reformat(width=max(1, int(frame.width * scale)),
                          height=max(1, int(frame.height * scale)), format="rgb24").to_image()


def jpeg(im, quality):
    buf = io.BytesIO()
    im.convert("RGB").save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def image_result(meta, frames, quality):
    items = [meta]
    size = 0
    for im in frames:
        data = jpeg(im, quality)
        size += len(data)
        if size > MAX_BYTES:
            raise ValueError("Image batch exceeds 3 MB; request fewer or smaller frames")
        items.append(core.MCPImage(data=data, format="jpeg"))
    return items


def inspect_video(path: str) -> dict[str, Any]:
    with exclusive(), open_video(path) as (p, c, s):
        duration = float(s.duration * s.time_base) if s.duration is not None else (
            c.duration / av.time_base if c.duration is not None else None)
        return {"path": str(p), "bytes": p.stat().st_size, "format": c.format.name,
                "duration_seconds": duration, "width": s.width, "height": s.height,
                "codec": s.codec_context.name, "fps_average": float(s.average_rate) if s.average_rate else None,
                "frame_count": s.frames or None, "time_base": str(s.time_base),
                "video_stream_index": s.index, "audio_streams": len(c.streams.audio),
                "backend": "PyAV " + av.__version__}


def samples(c, s, start, count, interval, frame_index, step, width, height):
    deadline = time.monotonic() + 20
    if frame_index is None and start > 0:
        c.seek(int((start + origin(s)) / s.time_base), stream=s, backward=True)
    wanted = frame_index if frame_index is not None else start
    rows, images = [], []
    for idx, frame in enumerate(c.decode(s)):
        if idx >= MAX_DECODE or time.monotonic() > deadline:
            raise TimeoutError("Decode budget reached; use timestamp mode or a shorter range")
        sec = stamp(frame, s)
        key = idx if frame_index is not None else sec
        if key is None or key + 0.000001 < wanted:
            continue
        im = picture(frame, width, height)
        rows.append({"frame_index": idx if frame_index is not None else None,
                     "timestamp_seconds": sec, "pts": frame.pts,
                     "width": im.width, "height": im.height})
        images.append(im)
        if len(rows) >= count:
            break
        wanted += step if frame_index is not None else interval
        if frame_index is None:
            while wanted <= key + 0.000001:
                wanted += interval
    return rows, images


def get_video_frames(path: str, start_seconds: float = 0, count: int = 4,
                     interval_seconds: float = 0.25, frame_index: int | None = None,
                     frame_step: int = 1, max_width: int = 960, max_height: int = 540,
                     jpeg_quality: int = 80) -> list[Any]:
    number(start_seconds, 0, 86400, "start_seconds")
    number(count, 1, MAX_FRAMES, "count")
    number(interval_seconds, 0.001, 3600, "interval_seconds")
    number(frame_step, 1, MAX_DECODE, "frame_step")
    number(jpeg_quality, 20, 95, "jpeg_quality")
    dimensions(max_width, max_height)
    if frame_index is not None:
        number(frame_index, 0, MAX_DECODE - 1, "frame_index")
        if frame_index + (count - 1) * frame_step >= MAX_DECODE:
            raise ValueError("Frame-index range exceeds decode budget; use timestamp mode")
    with exclusive(), open_video(path) as (p, c, s):
        rows, images = samples(c, s, start_seconds, count, interval_seconds,
                               frame_index, frame_step, max_width, max_height)
        return image_result({"path": str(p), "frames": rows, "returned": len(rows),
                             "requested": count, "end_of_video": len(rows) < count,
                             "mode": "frame_index" if frame_index is not None else "timestamp"},
                            images, jpeg_quality)


def capture_source(target, hwnd, monitor_index, x, y, width, height):
    monitors = core._monitor_records()
    if not monitors:
        raise RuntimeError("No interactive desktop available")
    bounds = (min(m["rect"]["left"] for m in monitors), min(m["rect"]["top"] for m in monitors),
              max(m["rect"]["right"] for m in monitors), max(m["rect"]["bottom"] for m in monitors))
    target = target.lower()
    if target in {"foreground", "window"}:
        hwnd = hwnd or (core._foreground_hwnd() if target == "foreground" else 0)
        if not hwnd:
            raise ValueError("No target window")
    elif target == "monitor":
        number(monitor_index, 0, len(monitors) - 1, "monitor_index")
        r = monitors[monitor_index]["rect"]
        bounds_target = (r["left"], r["top"], r["right"], r["bottom"])
    elif target == "region":
        bounds_target = (x, y, x + width, y + height)
    elif target == "desktop":
        bounds_target = bounds
    else:
        raise ValueError("target must be desktop, monitor, foreground, window, or region")

    def grab():
        if target in {"foreground", "window"}:
            if not core.win32gui.IsWindow(hwnd) or core.win32gui.IsIconic(hwnd):
                raise ValueError("Target window closed or minimized")
            r = core._window_rect(hwnd)
            box = (r["left"], r["top"], r["right"], r["bottom"])
        else:
            box = bounds_target
        w, h = box[2] - box[0], box[3] - box[1]
        if (w <= 0 or h <= 0 or box[0] < bounds[0] or box[1] < bounds[1]
                or box[2] > bounds[2] or box[3] > bounds[3]):
            raise ValueError("Capture target must fit within the visible virtual desktop")
        if w * h > int(core.CONFIG.get("max_screenshot_pixels", 20_000_000)):
            raise ValueError("Capture region exceeds screenshot pixel limit")
        return ImageGrab.grab(bbox=box, all_screens=True, include_layered_windows=True), box

    return grab, hwnd


def fit(im, width, height):
    im = im.convert("RGB")
    im.thumbnail((width, height), Image.Resampling.LANCZOS)
    return im


def ticks(grab, fps, duration, limit):
    begin = time.perf_counter()
    slot = 0
    for _ in range(limit):
        remaining = begin + slot / fps - time.perf_counter()
        if remaining > 0:
            time.sleep(remaining)
        sec = time.perf_counter() - begin
        if sec >= duration and slot:
            break
        im, box = grab()
        yield sec, im, box
        slot = max(slot + 1, math.ceil((time.perf_counter() - begin) * fps))


def get_live_frames(target: str = "desktop", hwnd: int = 0, monitor_index: int = 0,
                    x: int = 0, y: int = 0, width: int = 0, height: int = 0,
                    fps: float = 5, count: int = 4, max_width: int = 960,
                    max_height: int = 540, jpeg_quality: int = 80) -> list[Any]:
    number(fps, 1, 30, "fps")
    number(count, 1, MAX_FRAMES, "count")
    number(jpeg_quality, 20, 95, "jpeg_quality")
    dimensions(max_width, max_height)
    with exclusive():
        grab, hwnd = capture_source(target, hwnd, monitor_index, x, y, width, height)
        rows, images = [], []
        for sec, im, box in ticks(grab, fps, 10, count):
            im = fit(im, max_width, max_height)
            rows.append({"timestamp_seconds": round(sec, 6), "bbox": box, "width": im.width, "height": im.height})
            images.append(im)
        return image_result({"target": target, "hwnd": hwnd or None, "requested_fps": fps,
                             "frames": rows, "returned": len(rows), "capture_method": "visible_screen"},
                            images, jpeg_quality)


def capture_screen_video(save_path: str, duration_seconds: float = 5, fps: int = 15,
                         target: str = "desktop", hwnd: int = 0, monitor_index: int = 0,
                         x: int = 0, y: int = 0, width: int = 0, height: int = 0,
                         max_width: int = 1280, max_height: int = 720,
                         overwrite: bool = False) -> dict[str, Any]:
    number(duration_seconds, 0.2, 30, "duration_seconds")
    number(fps, 1, 60, "fps")
    dimensions(max_width, max_height)
    p = core.guard_path(save_path)
    if p.suffix.lower() != ".mp4":
        raise ValueError("save_path must end in .mp4")
    if p.exists() and (not overwrite or not p.is_file()):
        raise FileExistsError(str(p))
    if not p.parent.is_dir():
        raise FileNotFoundError("Output parent directory must exist")
    with exclusive():
        grab, hwnd = capture_source(target, hwnd, monitor_index, x, y, width, height)
        fd, temp = tempfile.mkstemp(prefix=".mcp-video-", suffix=".mp4", dir=p.parent)
        os.close(fd)
        count = 0
        last = -1
        first = 0.0
        try:
            with av.open(temp, "w", format="mp4") as c:
                stream = c.add_stream("mpeg4", rate=fps)
                stream.pix_fmt = "yuv420p"
                stream.bit_rate = 5_000_000
                stream.codec_context.thread_count = 2
                for sec, im, box in ticks(grab, fps, duration_seconds, math.ceil(duration_seconds * fps)):
                    im = fit(im, max_width, max_height)
                    if count == 0:
                        stream.width, stream.height = max(2, im.width // 2 * 2), max(2, im.height // 2 * 2)
                        stream.codec_context.time_base = Fraction(1, fps)
                        first = sec
                    im = im.resize((stream.width, stream.height), Image.Resampling.LANCZOS)
                    frame = av.VideoFrame.from_image(im)
                    frame.pts = max(last + 1, round((sec - first) * fps))
                    frame.time_base = Fraction(1, fps)
                    last = frame.pts
                    for packet in stream.encode(frame):
                        c.mux(packet)
                    count += 1
                for packet in stream.encode():
                    c.mux(packet)
            if not count or not Path(temp).stat().st_size:
                raise RuntimeError("No video frames captured")
            if overwrite:
                os.replace(temp, p)
            else:
                os.rename(temp, p)
        finally:
            Path(temp).unlink(missing_ok=True)
        elapsed = last / fps
        return {"path": str(p), "bytes": p.stat().st_size, "frames": count, "requested_fps": fps,
                "observed_fps": round((count - 1) / elapsed, 3) if elapsed > 0 else None,
                "duration_seconds": (last + 1) / fps, "width": stream.width, "height": stream.height,
                "target": target, "hwnd": hwnd or None, "audio": False, "capture_method": "visible_screen"}


def difference(a, b, threshold):
    if a.size != b.size:
        raise ValueError("Images must have the same dimensions")
    diff = ImageChops.difference(a.convert("RGB"), b.convert("RGB"))
    channels = diff.split()
    mask = ImageChops.lighter(ImageChops.lighter(channels[0], channels[1]), channels[2])
    mask = mask.point(lambda v: 255 if v >= threshold else 0)
    box = mask.getbbox()
    return {"width": a.width, "height": a.height,
            "changed_fraction": round(mask.histogram()[255] / (a.width * a.height), 6),
            "mean_absolute_difference": round(sum(ImageStat.Stat(diff).mean) / (3 * 255), 6),
            "changed_bbox": list(box) if box else None}, mask


def load_image(path):
    p = core.guard_path(path, must_exist=True)
    with Image.open(p) as im:
        if im.width * im.height > MAX_PIXELS:
            raise ValueError("Image exceeds pixel limit")
        return im.convert("RGB")


def compare_frames(path_a: str, path_b: str = "", timestamp_a: float = 0,
                   timestamp_b: float = 1, threshold: int = 20,
                   max_width: int = 960, max_height: int = 540,
                   include_images: bool = True) -> list[Any]:
    dimensions(max_width, max_height)
    number(threshold, 1, 255, "threshold")
    number(timestamp_a, 0, 86400, "timestamp_a")
    number(timestamp_b, 0, 86400, "timestamp_b")
    def load(path, sec):
        if Path(path).suffix.lower() in FORMATS:
            with open_video(path) as (_, c, s):
                _, ims = samples(c, s, sec, 1, 1, None, 1, max_width, max_height)
                if not ims:
                    raise ValueError("Timestamp is past the end of the video")
                return ims[0]
        return fit(load_image(path), max_width, max_height)
    with exclusive():
        a, b = load(path_a, timestamp_a), load(path_b or path_a, timestamp_b)
        data, mask = difference(a, b, threshold)
        data.update({"path_a": path_a, "path_b": path_b or path_a, "threshold": threshold,
                     "timestamp_a": timestamp_a, "timestamp_b": timestamp_b})
        return image_result(data, [a, b, mask] if include_images else [], 80)


def detect_motion(path: str, start_seconds: float = 0, duration_seconds: float = 5,
                  sample_fps: float = 5, threshold: int = 20, min_changed_fraction: float = 0.01,
                  max_width: int = 640, max_height: int = 360) -> dict[str, Any]:
    number(start_seconds, 0, 86400, "start_seconds")
    number(duration_seconds, 0.1, 30, "duration_seconds")
    number(sample_fps, 1, 30, "sample_fps")
    number(threshold, 1, 255, "threshold")
    number(min_changed_fraction, 0, 1, "min_changed_fraction")
    dimensions(max_width, max_height)
    if duration_seconds * sample_fps > 300:
        raise ValueError("Motion analysis is limited to 300 samples per call")
    with exclusive(), open_video(path) as (p, c, s):
        if start_seconds:
            c.seek(int((start_seconds + origin(s)) / s.time_base), stream=s, backward=True)
        prev = None
        rows = []
        wanted = start_seconds
        deadline = time.monotonic() + 20
        for idx, frame in enumerate(c.decode(s)):
            if idx >= MAX_DECODE or time.monotonic() > deadline:
                raise TimeoutError("Motion decode budget reached")
            sec = stamp(frame, s)
            if sec is None or sec + 0.000001 < wanted:
                continue
            if sec > start_seconds + duration_seconds:
                break
            im = picture(frame, max_width, max_height)
            if prev is not None:
                data, _ = difference(prev, im, threshold)
                rows.append({"from_seconds": prev_sec, "to_seconds": sec,
                             "motion": data["changed_fraction"] >= min_changed_fraction, **data})
            prev, prev_sec = im, sec
            while wanted <= sec + 0.000001:
                wanted += 1 / sample_fps
        return {"path": str(p), "comparisons": rows, "motion_count": sum(r["motion"] for r in rows),
                "samples": len(rows) + int(prev is not None), "threshold": threshold,
                "min_changed_fraction": min_changed_fraction, "sample_fps": sample_fps}


def register(server, module):
    global core
    core = module
    for func, title, desc, annotation, images in [
        (inspect_video, "Inspect video", "Read local video metadata, duration, resolution, average FPS, codec and audio stream count.", core.READ, False),
        (get_video_frames, "Extract video frames", "Return up to eight timestamped JPEG images from a local video; seek by time or use exact zero-based frame indices (first 3600 frames).", core.READ, True),
        (capture_screen_video, "Record screen video", "Explicitly record a visible desktop, monitor, window or region to MP4 for up to 30 seconds; no audio. Requires screenshot and file-write permissions.", core.WRITE, False),
        (get_live_frames, "Capture live frame burst", "Capture up to eight ordered JPEG screen frames with measured timestamps, without saving or starting a persistent stream.", core.READ, True),
        (detect_motion, "Detect video motion", "Sample a local video and report pixel-change fractions, motion timestamps and bounding boxes.", core.READ, False),
        (compare_frames, "Compare frames", "Compare two local images or timestamped video frames; return difference statistics and optional images and mask.", core.READ, True),
    ]:
        server.tool(title=title, description=desc, annotations=annotation,
                    structured_output=False if images else None)(func)
