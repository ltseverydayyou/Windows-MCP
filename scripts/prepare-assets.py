from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from manager.downloads import fetch, install_tunnel


def fonts():
    target = ROOT / "assets" / "fonts"
    target.mkdir(parents=True, exist_ok=True)
    query = "https://fonts.googleapis.com/css2?family=Geist:wght@100..900&family=Geist+Mono:wght@100..900&display=swap"
    request = urllib.request.Request(query, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"})
    with urllib.request.urlopen(request, timeout=30) as response:
        css = response.read().decode("utf-8")
    for family, name in [("Geist", "geist-latin.woff2"), ("Geist Mono", "geist-mono-latin.woff2")]:
        choices = []
        for block in css.split("@font-face"):
            if re.search(r"font-family:\s*['\"]" + re.escape(family) + r"['\"]", block):
                choices.extend(re.findall(r"url\((https://fonts\.gstatic\.com/[^)]+\.woff2)\)", block))
        if not choices:
            raise RuntimeError("The official font stylesheet did not provide " + family)
        data = fetch(choices[-1], 2_000_000)
        if not data.startswith(b"wOF2"):
            raise RuntimeError("Unexpected web-font format")
        (target / name).write_bytes(data)
    (target / "LICENSE").write_bytes(fetch("https://raw.githubusercontent.com/vercel/geist-font/main/OFL.txt", 100000))


def dependencies():
    temp = ROOT / "build" / "dependency-cache"
    temp.mkdir(parents=True, exist_ok=True)
    tunnel = install_tunnel(temp, print)
    shutil.copy2(tunnel, ROOT / "assets" / "tunnel-client.exe")
    release = json.loads((tunnel.parent / "tunnel-release.json").read_text())
    release["executable_sha256"] = hashlib.sha256(tunnel.read_bytes()).hexdigest()
    (ROOT / "assets" / "tunnel-client.json").write_text(json.dumps(release, indent=2), encoding="utf-8")
    licenses = ROOT / "assets" / "licenses"
    licenses.mkdir(exist_ok=True)
    (licenses / "tunnel-client-LICENSE").write_bytes(fetch("https://raw.githubusercontent.com/openai/tunnel-client/master/LICENSE", 100000))
    bootstrap = ROOT / "assets" / "MicrosoftEdgeWebview2Setup.exe"
    bootstrap.write_bytes(fetch("https://go.microsoft.com/fwlink/p/?LinkId=2124703", 20_000_000))
    command = "$sig=Get-AuthenticodeSignature -LiteralPath '" + str(bootstrap).replace("'", "''") + "'; if($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch 'Microsoft Corporation'){exit 1}"
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command], capture_output=True)
    if result.returncode:
        bootstrap.unlink(missing_ok=True)
        raise RuntimeError("The WebView2 bootstrapper did not have a valid Microsoft signature")
    (licenses / "WebView2-distribution.txt").write_text("Microsoft Edge WebView2 Runtime bootstrapper. Copyright Microsoft Corporation.\nOfficial distribution information: https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/distribution\n", encoding="utf-8")


if __name__ == "__main__":
    fonts()
    dependencies()
    print("Official fonts, tunnel client, and Microsoft-signed WebView2 bootstrapper prepared")
