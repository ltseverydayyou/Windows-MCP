from __future__ import annotations

import hashlib
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASE = json.loads((ROOT / "version.json").read_text())
VERSION = RELEASE["version"]
TOOL_COUNT = RELEASE["tool_count"]


def run(args):
    subprocess.run(args, cwd=ROOT, check=True)


def icon():
    from PIL import Image, ImageDraw
    image = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, 255, 255), radius=48, fill="#171717")
    for x in (52, 136):
        for y in (52, 136):
            draw.rounded_rectangle((x, y, x + 67, y + 67), radius=8, fill="#3b82f6")
    image.save(ROOT / "assets" / "windows-mcp.ico", format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    image.save(ROOT / "assets" / "windows-mcp.png")


def prepare_catalog():
    with tempfile.TemporaryDirectory() as home:
        env = {**os.environ, "WINDOWS_MCP_HOME": home}
        result = subprocess.run([sys.executable, str(ROOT / "runtime" / "server.py"), "--self-test"], cwd=ROOT,
                                env=env, capture_output=True, text=True, encoding="utf-8", check=True)
    report = json.loads(result.stdout)
    assert report["tool_count"] == TOOL_COUNT and report["version"] == VERSION
    (ROOT / "assets" / "catalog.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


def build():
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-assets", action="store_true")
    args = parser.parse_args()
    if not args.skip_assets:
        run([sys.executable, "scripts/prepare-assets.py"])
    icon()
    prepare_catalog()
    sys.path.insert(0, str(ROOT))
    from manager.interface import bundle
    generated = ROOT / "build" / "interface"
    bundle(ROOT / "assets", generated)
    common = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--noupx",
              "--icon", "assets/windows-mcp.ico", "--manifest", "assets/windows-mcp.manifest",
              "--hidden-import", "win32timezone", "--copy-metadata", "psutil", "--copy-metadata", "Pillow",
              "--copy-metadata", "pywin32"]
    run([*common, "--name", "WindowsMcpServer", "--console", "--paths", "runtime", "--collect-submodules", "mcp",
         "--collect-submodules", "mcp_types", "--collect-all", "av", "--copy-metadata", "av", "--collect-all", "pywinauto", "--collect-submodules", "win32com", "runtime/server.py"])
    run([*common, "--name", "WindowsMCP", "--windowed", "--paths", str(generated), "--hidden-import", "windows_mcp_ui", "--add-data", "assets;assets", "--collect-all", "webview",
         "--collect-all", "pythonnet", "--collect-all", "clr_loader", "--collect-submodules", "win32com", "--hidden-import", "yaml", "manager_entry.py"])
    package = ROOT / "dist" / "Windows-MCP"
    if package.exists():
        shutil.rmtree(package)
    shutil.copytree(ROOT / "dist" / "WindowsMCP", package)
    shutil.copytree(ROOT / "dist" / "WindowsMcpServer", package / "server")
    for name in ("README.md", "LICENSE", "THIRD_PARTY_NOTICES.md", "version.json"):
        shutil.copy2(ROOT / name, package / name)
    if (ROOT / "docs").is_dir():
        shutil.copytree(ROOT / "docs", package / "docs")
    with tempfile.TemporaryDirectory() as home:
        env = {**os.environ, "WINDOWS_MCP_HOME": home, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
        result = subprocess.run([str(package / "server" / "WindowsMcpServer.exe"), "--self-test"], env=env,
                                capture_output=True, text=True, encoding="utf-8", timeout=60, check=True)
        report = json.loads(result.stdout)
        assert report["tool_count"] == TOOL_COUNT and report["version"] == VERSION
    archive = ROOT / "dist" / f"Windows-MCP-{VERSION}-win-x64.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as output:
        for path in package.rglob("*"):
            if path.is_file():
                output.write(path, Path("Windows-MCP") / path.relative_to(package))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (ROOT / "dist" / "SHA256SUMS.txt").write_text(digest + "  " + archive.name + "\n", encoding="utf-8")
    print(json.dumps({"package": str(package), "archive": str(archive), "sha256": digest, "tool_count": TOOL_COUNT}))


if __name__ == "__main__":
    build()
