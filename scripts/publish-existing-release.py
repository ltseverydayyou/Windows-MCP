from __future__ import annotations

import hashlib
import json
import os
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = json.loads((ROOT / "version.json").read_text())["version"]
TAG = "v" + VERSION
API = os.environ["CI_API_V4_URL"] + "/projects/" + os.environ["CI_PROJECT_ID"]
TOKEN = os.environ["CI_JOB_TOKEN"]
PACKAGE = API + "/packages/generic/windows-mcp/" + TAG + "-build-" + os.environ["CI_JOB_ID"]
RELEASE = API + "/releases/" + urllib.parse.quote(TAG, safe="")
FILES = (f"Windows-MCP-{VERSION}-win-x64.zip", "SHA256SUMS.txt")


def request(url, method="GET", body=None, content_type=None):
    headers = {"JOB-TOKEN": TOKEN}
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    return urllib.request.urlopen(req, timeout=300)


def update(link, url, filename):
    payload = json.dumps({"url": url, "name": link["name"], "link_type": link["link_type"],
                          "direct_asset_path": "/" + filename}).encode()
    with request(RELEASE + "/assets/links/" + str(link["id"]), "PUT", payload, "application/json") as response:
        result = json.load(response)
    if result["url"] != url:
        raise RuntimeError("Release link update was not confirmed")


def main():
    if os.environ["CI_COMMIT_BRANCH"] != os.environ["CI_DEFAULT_BRANCH"]:
        raise RuntimeError("Only the default branch can replace release assets")
    archive, checksums = (ROOT / "dist" / name for name in FILES)
    digest = hashlib.file_digest(archive.open("rb"), "sha256").hexdigest()
    if checksums.read_text().split() != [digest, archive.name]:
        raise RuntimeError("Package checksum mismatch")
    with request(RELEASE) as response:
        release = json.load(response)
    links = {}
    for filename in FILES:
        matches = [link for link in release["assets"]["links"]
                   if link.get("direct_asset_url", "").endswith("/downloads/" + filename)]
        if len(matches) != 1:
            raise RuntimeError("Expected one existing release link for " + filename)
        links[filename] = matches[0]
    for filename in FILES:
        path = ROOT / "dist" / filename
        url = PACKAGE + "/" + filename
        with path.open("rb") as stream:
            req = urllib.request.Request(url, data=stream, method="PUT",
                                         headers={"JOB-TOKEN": TOKEN, "Content-Length": str(path.stat().st_size),
                                                  "Content-Type": "application/octet-stream"})
            with urllib.request.urlopen(req, timeout=300) as response:
                if response.status != 201:
                    raise RuntimeError("Upload not confirmed for " + filename)
        with request(url) as response, path.open("rb") as local:
            if hashlib.file_digest(response, "sha256").digest() != hashlib.file_digest(local, "sha256").digest():
                raise RuntimeError("Remote checksum mismatch for " + filename)
    changed = []
    try:
        for filename in FILES:
            changed.append(filename)
            update(links[filename], PACKAGE + "/" + filename, filename)
    except Exception:
        for filename in reversed(changed):
            update(links[filename], links[filename]["url"], filename)
        raise
    print("Replaced existing release " + TAG + " assets; download paths unchanged")


if __name__ == "__main__":
    main()
