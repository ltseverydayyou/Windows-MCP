import hashlib
import json
import subprocess
from pathlib import Path


def publish_github(repo, tag, title, description, files):
    def gh(*args):
        return subprocess.check_output(["gh", *args], text=True, encoding="utf-8").strip()

    expected = {}
    for path in files:
        if not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f"Missing or empty asset {path.name}")
        expected[path.name] = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    if not files or len(files) != len(expected):
        raise ValueError("Invalid asset list")
    ref = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parents[1], text=True).strip()
    if gh("api", f"repos/{repo}/commits/{ref}", "--jq", ".sha") != ref:
        raise RuntimeError("Push the release commit first")
    entries = json.loads(gh("api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100"))
    release = next((r for page in entries for r in page if r["tag_name"] == tag), None)
    if release is None:
        gh("release", "create", tag, "-R", repo, "--draft", "--target", ref,
           "--title", title, "--notes", description)
    elif not release["draft"] and gh("api", f"repos/{repo}/commits/{tag}", "--jq", ".sha") != ref:
        raise RuntimeError("Use a new version for a different source commit")
    elif release["draft"] and release["target_commitish"] != ref:
        raise RuntimeError("Existing draft targets a different commit")
    def current():
        return json.loads(gh("release", "view", tag, "-R", repo, "--json", "assets,isDraft"))
    info = current()
    old = {a["name"]: a.get("digest") for a in info["assets"]}
    for file in files:
        if file.name in old and old[file.name] != expected[file.name]:
            raise RuntimeError("Refusing to overwrite an existing asset with different bytes")
    missing = [str(file) for file in files if file.name not in old]
    if missing:
        gh("release", "upload", tag, "-R", repo, *missing)
    actual = {a["name"]: a.get("digest") for a in current()["assets"] if a["state"] == "uploaded"}
    if any(actual.get(n) != v for n, v in expected.items()):
        raise RuntimeError("GitHub asset verification failed")
    if info["isDraft"]:
        if set(actual) != set(expected):
            raise RuntimeError("Review unexpected draft assets before publishing")
        gh("release", "edit", tag, "-R", repo, "--draft=false")
    print(f"https://github.com/{repo}/releases/tag/{tag}")
