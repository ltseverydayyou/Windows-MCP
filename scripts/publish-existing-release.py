import hashlib
import json
import re
from pathlib import Path
from github_release import publish_github

root = Path(__file__).resolve().parents[1]
TAG = "v" + json.loads((root / "version.json").read_text())["version"]
if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", TAG):
    raise SystemExit("Set the release tag to vX.Y.Z")
asset = root / "dist" / ("Windows-MCP-" + TAG[1:] + "-win-x64.zip")
checksum = root / "dist/SHA256SUMS.txt"
if hashlib.sha256(asset.read_bytes()).hexdigest() != checksum.read_text(encoding="utf-8-sig").split()[0]:
    raise SystemExit("Package checksum mismatch")
notes = root / "docs" / ("release-notes-" + TAG + ".md")
title = "Windows-MCP " + TAG
publish_github("ltseverydayyou/Windows-MCP", TAG, title, notes.read_text(encoding="utf-8") if notes.is_file() else title, [asset, checksum])
