from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import re
import sys
import urllib.request
import zipfile
from pathlib import Path

from .storage import write_atomic


def fetch(url: str, max_bytes: int = 100_000_000) -> bytes:
    if not url.startswith("https://"):
        raise ValueError("Downloads require HTTPS")
    request = urllib.request.Request(url, headers={"User-Agent": "Windows-MCP/1.0", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=45) as response:
        if not response.url.startswith("https://"):
            raise ValueError("Download redirected to a non-HTTPS URL")
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("Download exceeded the size limit")
    return data


def verify_digest(data: bytes, expected: str) -> None:
    if not re.fullmatch(r"[a-fA-F0-9]{64}", expected) or hashlib.sha256(data).hexdigest().lower() != expected.lower():
        raise ValueError("Published SHA-256 verification failed; the download was not installed")


def install_tunnel(home: Path, log) -> Path:
    log("Checking the official OpenAI tunnel-client release")
    release = json.loads(fetch("https://api.github.com/repos/openai/tunnel-client/releases/latest", 2_000_000))
    arch = "arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "amd64"
    aliases = [arch, "x86_64", "x64"] if arch == "amd64" else [arch, "aarch64"]
    assets = release.get("assets", [])
    choices = [asset for asset in assets if re.search(r"windows|win32|win64", asset["name"], re.I)
               and asset["name"].lower().startswith("tunnel-client-")
               and not asset["name"].lower().startswith("tunnel-client-runtime-")
               and any(alias in asset["name"].lower() for alias in aliases)
               and asset["name"].lower().endswith((".zip", ".exe"))]
    if not choices:
        raise RuntimeError("The official release has no compatible Windows binary")
    asset = sorted(choices, key=lambda row: not row["name"].endswith(".zip"))[0]
    log("Downloading " + asset["name"])
    data = fetch(asset["browser_download_url"])
    digest = asset.get("digest", "")
    expected = digest.removeprefix("sha256:") if digest.startswith("sha256:") else ""
    if not expected:
        checksums = next((item for item in assets if re.search(r"checksums|sha256", item["name"], re.I)
                          and not item["name"].endswith((".sig", ".pem", ".json"))), None)
        if not checksums:
            raise RuntimeError("The release does not publish a SHA-256 checksum")
        text = fetch(checksums["browser_download_url"], 2_000_000).decode("utf-8-sig")
        for line in text.splitlines():
            match = re.match(r"([a-fA-F0-9]{64})\s+\*?(.+?)\s*$", line)
            if match and match.group(2) == asset["name"]:
                expected = match.group(1)
                break
    verify_digest(data, expected)
    log("Official release checksum verified")
    binary = data
    if asset["name"].lower().endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            matches = [info for info in archive.infolist() if Path(info.filename).name.lower() == "tunnel-client.exe"]
            if len(matches) != 1 or matches[0].file_size > 200_000_000:
                raise ValueError("Unexpected tunnel-client archive contents")
            binary = archive.read(matches[0])
    if not binary.startswith(b"MZ"):
        raise ValueError("The release did not contain a Windows executable")
    target = home / "bin" / "tunnel-client.exe"
    write_atomic(target, binary)
    write_atomic(home / "bin" / "tunnel-release.json", json.dumps({"version": release["tag_name"], "sha256": expected, "executable_sha256": hashlib.sha256(binary).hexdigest()}).encode())
    log("tunnel-client installed in the application data folder")
    return target


def find_tunnel(home: Path) -> str:
    import shutil
    candidates = [home / "bin" / "tunnel-client.exe",
                  Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1])) / "assets" / "tunnel-client.exe",
                  Path(os.environ.get("LOCALAPPDATA", "")) / "OpenAI" / "TunnelClient" / "tunnel-client.exe",
                  Path(os.environ.get("LOCALAPPDATA", "")) / "OpenAI" / "tunnel-client" / "tunnel-client.exe"]
    for path in candidates:
        if path.is_file():
            return str(path)
    return shutil.which("tunnel-client.exe") or ""
