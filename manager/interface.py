from __future__ import annotations

import hashlib
import sys
import threading
import time
import uuid
from pathlib import Path

TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".js": "application/javascript; charset=utf-8", ".svg": "image/svg+xml",
         ".woff2": "font/woff2", ".png": "image/png", ".ico": "image/x-icon"}


def resources(root):
    if getattr(sys, "frozen", False):
        from windows_mcp_ui import BUNDLE
        return BUNDLE
    entries = {}
    for asset in sorted(root.rglob("*")):
        if asset.suffix not in TYPES or not asset.is_file() or asset.is_symlink():
            continue
        path = asset.relative_to(root).as_posix()
        for attempt in range(4):
            try:
                entries[path] = asset.read_bytes()
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.08 * (attempt + 1))
    return entries


def bundle(root, target):
    Interface(root)
    target.mkdir(parents=True, exist_ok=True)
    (target / "windows_mcp_ui.py").write_text("BUNDLE = " + repr(resources(root)) + "\n", encoding="utf-8")


class Interface:
    def __init__(self, root: Path):
        self.root = root
        self.lock = threading.Lock()
        self.refresh(False)

    def refresh(self, manual=True):
        with self.lock:
            files = {}
            digest = hashlib.sha256()
            for path, data in resources(self.root).items():
                digest.update(path.encode("utf-8") + b"\0" + hashlib.sha256(data).digest())
                files[path] = (TYPES[Path(path).suffix], data)
            for name in ("index.html", "manager.css", "dashboard.css", "app.js", "windows-mcp.svg",
                         "fonts/geist-latin.woff2", "fonts/geist-mono-latin.woff2"):
                if not files.get(name, (None, b""))[1]:
                    raise RuntimeError(f"Missing interface resource {name}. Extract the entire portable ZIP.")
            self.digest = digest.hexdigest()
            self.prefix = "/ui/" + self.digest + ("-" + uuid.uuid4().hex if manual else "") + "/"
            self.files = files
            return self.prefix + "index.html"

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "/")
        headers = [("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                   ("X-Frame-Options", "DENY"), ("Referrer-Policy", "no-referrer")]
        with self.lock:
            prefix = self.prefix
            entry = self.files.get(path[len(prefix):]) if path.startswith(prefix) else None
        if environ.get("REQUEST_METHOD") not in {"GET", "HEAD"}:
            start_response("405 Method Not Allowed", headers)
            return []
        if path == "/":
            start_response("302 Found", headers + [("Location", prefix + "index.html")])
            return []
        if entry is None:
            start_response("404 Not Found", headers)
            return []
        mime, data = entry
        start_response("200 OK", headers + [("Content-Type", mime), ("Content-Length", str(len(data)))])
        return [] if environ["REQUEST_METHOD"] == "HEAD" else [data]
