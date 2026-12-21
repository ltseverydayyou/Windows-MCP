#!/usr/bin/env python3
"""Claude Code session bridge, shared by Android MCP and Windows MCP.

Lists and reads Claude Code sessions from ~/.claude/projects, runs prompts through
`claude -p --output-format stream-json`, and checks which models the signed-in
account can use. Android runs it as a token-protected localhost daemon inside
Termux (`serve`); Windows MCP imports it and calls Bridge.handle() directly.
Standard library only. Keep the Android and Windows copies identical.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

VERSION = "1"
SID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MODEL = re.compile(r"^[A-Za-z0-9._\[\]-]{1,64}$")
MODES = ("default", "acceptEdits", "plan", "bypassPermissions")
CANDIDATES = ("opus", "sonnet", "haiku", "fable")
MAX_PROMPT = 16000
MAX_RUNS = 3
REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>\s*", re.S)


def clip(value, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "…"


def _blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _result_text(content) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for block in _blocks(content):
        if block.get("type") == "text":
            parts.append(block.get("text", ""))
        elif block.get("type") == "image":
            parts.append("[image]")
    return "\n".join(parts)


def items(role: str, content, ts=None) -> list[dict]:
    """Normalize one API message into display items shared by both apps."""
    out = []
    for block in _blocks(content):
        kind = block.get("type")
        if kind == "text":
            text = REMINDER.sub("", block.get("text", "")).strip()
            if text:
                out.append({"role": role, "type": "text", "text": clip(text, 20000), "ts": ts})
        elif kind == "tool_use":
            out.append({"role": role, "type": "tool_use", "name": block.get("name", "tool"),
                        "input": clip(block.get("input", {}), 1500), "ts": ts})
        elif kind == "tool_result":
            out.append({"role": "tool", "type": "tool_result", "text": clip(_result_text(block.get("content", "")), 1500),
                        "is_error": bool(block.get("is_error")), "ts": ts})
    return out


class Bridge:
    def __init__(self, command: list[str], state_dir: Path, mcp_name: str = "", cwd: Path | None = None,
                 claude_home: Path | None = None, popen_flags: int = 0):
        self.command = list(command)
        self.home = Path(claude_home or Path.home() / ".claude")
        self.state = Path(state_dir)
        self.state.mkdir(parents=True, exist_ok=True)
        self.mcp = mcp_name
        self.cwd = Path(cwd or Path.home())
        self.flags = popen_flags
        self.lock = threading.RLock()
        self.runs: dict[str, dict] = {}
        self.cache: dict[str, tuple] = {}
        self.probe = {"running": False}

    # ------------------------------------------------------------------ sessions
    def _titles(self) -> dict:
        try:
            value = json.loads((self.state / "titles.json").read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def _files(self):
        root = self.home / "projects"
        if not root.is_dir():
            return
        for project in root.iterdir():
            if project.is_dir():
                for path in project.glob("*.jsonl"):
                    if SID.match(path.stem):
                        yield path

    def _find(self, sid: str) -> Path:
        if not SID.match(sid or ""):
            raise ValueError("Invalid session id")
        for path in self._files():
            if path.stem == sid:
                return path
        raise FileNotFoundError("Session not found")

    def _meta(self, path: Path) -> dict:
        stat = path.stat()
        key = str(path)
        cached = self.cache.get(key)
        if cached and cached[0] == (stat.st_mtime, stat.st_size):
            return cached[1]
        meta = {"id": path.stem, "updated": stat.st_mtime, "size": stat.st_size, "title": "", "first": "",
                "cwd": "", "model": "", "messages": 0, "ai_title": "", "summary": ""}
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if '"type"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                kind = entry.get("type")
                if kind == "ai-title":
                    meta["ai_title"] = str(entry.get("aiTitle", ""))
                elif kind == "summary":
                    meta["summary"] = str(entry.get("summary", ""))
                elif kind == "custom-title":
                    meta["title"] = str(entry.get("customTitle", ""))
                if kind not in ("user", "assistant") or entry.get("isSidechain") or entry.get("isMeta"):
                    continue
                meta["cwd"] = meta["cwd"] or entry.get("cwd", "")
                message = entry.get("message") or {}
                if kind == "assistant":
                    meta["model"] = message.get("model") or meta["model"]
                    meta["messages"] += 1
                elif not any(b.get("type") == "tool_result" for b in _blocks(message.get("content"))):
                    text = " ".join(i["text"] for i in items("user", message.get("content")) if i["type"] == "text")
                    if text:
                        meta["messages"] += 1
                        meta["first"] = meta["first"] or clip(" ".join(text.split()), 120)
        meta["title"] = meta["title"] or meta["ai_title"] or meta["summary"] or meta["first"] or "Untitled session"
        for k in ("ai_title", "summary"):
            meta.pop(k)
        self.cache[key] = ((stat.st_mtime, stat.st_size), meta)
        return meta

    def sessions(self, limit: int = 60) -> list[dict]:
        titles = self._titles()
        files = sorted(self._files(), key=lambda p: p.stat().st_mtime, reverse=True)[:max(1, min(limit, 200))]
        running = {run["session"] for run in self.runs.values() if run["state"] == "running" and run["session"]}
        out = []
        for path in files:
            try:
                meta = dict(self._meta(path))
            except OSError:
                continue
            if meta["messages"] == 0:
                continue
            meta["title"] = titles.get(meta["id"]) or meta["title"]
            meta["running"] = meta["id"] in running
            out.append(meta)
        return out

    def read(self, sid: str, limit: int = 400) -> dict:
        path = self._find(sid)
        out = []
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if entry.get("type") not in ("user", "assistant") or entry.get("isSidechain") or entry.get("isMeta"):
                    continue
                message = entry.get("message") or {}
                out.extend(items(entry["type"], message.get("content"), entry.get("timestamp")))
        meta = dict(self._meta(path))
        meta["title"] = self._titles().get(sid) or meta["title"]
        return {"session": meta, "items": out[-max(1, min(limit, 2000)):], "total": len(out),
                "run": next((r["id"] for r in self.runs.values() if r["session"] == sid and r["state"] == "running"), None)}

    def rename(self, sid: str, title) -> dict:
        self._find(sid)
        titles = self._titles()
        title = " ".join(str(title or "").split())[:80]
        if title:
            titles[sid] = title
        else:
            titles.pop(sid, None)
        self._write("titles.json", titles)
        return {"title": title}

    def delete(self, sid: str) -> dict:
        path = self._find(sid)
        if any(r["session"] == sid and r["state"] == "running" for r in self.runs.values()):
            raise RuntimeError("Stop the running reply first")
        path.unlink()
        side = path.with_suffix("")
        if side.is_dir():
            shutil.rmtree(side, ignore_errors=True)
        self.cache.pop(str(path), None)
        titles = self._titles()
        if titles.pop(sid, None) is not None:
            self._write("titles.json", titles)
        return {"deleted": sid}

    def _write(self, name: str, value) -> None:
        path = self.state / name
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(value, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)

    # ---------------------------------------------------------------------- runs
    def _argv(self, extra: list[str]) -> list[str]:
        if not self.command:
            raise FileNotFoundError("Claude Code was not found. Install it and sign in once.")
        return self.command + extra

    def start(self, prompt, session=None, model="", mode="default", allow_mcp=True) -> dict:
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT or "\0" in prompt:
            raise ValueError(f"Write a prompt of up to {MAX_PROMPT} characters")
        if session:
            self._find(session)
        model = (model or "").strip()
        if model and not MODEL.match(model):
            raise ValueError("Invalid model name")
        if mode not in MODES:
            raise ValueError("Invalid permission mode")
        with self.lock:
            active = [r for r in self.runs.values() if r["state"] == "running"]
            if session and any(r["session"] == session for r in active):
                raise RuntimeError("This chat is already replying")
            if len(active) >= MAX_RUNS:
                raise RuntimeError("Too many replies running. Stop one first.")
            for rid in [k for k, r in self.runs.items() if r["state"] != "running"][:-20]:
                self.runs.pop(rid)
        extra = ["-p", "--output-format", "stream-json", "--verbose"]
        if session:
            extra += ["--resume", session]
        if model:
            extra += ["--model", model]
        if mode != "default":
            extra += ["--permission-mode", mode]
        if allow_mcp and self.mcp:
            extra += ["--allowedTools", "mcp__" + self.mcp]
        proc = subprocess.Popen(self._argv(extra), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                cwd=str(self.cwd), text=True, encoding="utf-8", errors="replace", creationflags=self.flags)
        run = {"id": uuid.uuid4().hex[:16], "session": session, "state": "running", "events": [],
               "started": time.time(), "model": model, "proc": proc, "stderr": "", "error": ""}
        run["events"].append({"role": "user", "type": "text", "text": prompt.strip(), "ts": None})
        with self.lock:
            self.runs[run["id"]] = run
        threading.Thread(target=self._pump, args=(run, prompt), daemon=True).start()
        return self._view(run, 0)

    def _pump(self, run: dict, prompt: str) -> None:
        proc = run["proc"]

        def errors():
            with proc.stderr:
                run["stderr"] = clip(proc.stderr.read(), 4000)
        reader = threading.Thread(target=errors, daemon=True)
        reader.start()
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except OSError:
            pass
        result = None
        for line in proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type")
            if event.get("session_id") and not run["session"]:
                run["session"] = event["session_id"]
            if kind == "system" and event.get("subtype") == "init":
                run["model"] = event.get("model") or run["model"]
            elif kind in ("assistant", "user"):
                if event.get("parent_tool_use_id"):
                    continue
                new = items(kind, (event.get("message") or {}).get("content"))
                new = [i for i in new if not (kind == "user" and i["type"] == "text")]
                with self.lock:
                    run["events"].extend(new)
            elif kind == "result":
                result = event
        proc.stdout.close()
        code = proc.wait()
        reader.join(2)
        with self.lock:
            if run["state"] == "stopping":
                run["state"] = "stopped"
            elif result and not result.get("is_error") and code == 0:
                run["state"] = "done"
            else:
                run["state"] = "error"
                message = (result or {}).get("result") or (result or {}).get("subtype") or run["stderr"] or f"Claude Code exited with code {code}"
                run["error"] = clip(str(message), 1500)
            if result:
                run["cost"] = result.get("total_cost_usd")
                run["duration"] = result.get("duration_ms")
            run["ended"] = time.time()

    def _view(self, run: dict, after: int) -> dict:
        with self.lock:
            after = max(0, min(int(after or 0), len(run["events"])))
            return {"id": run["id"], "session": run["session"], "state": run["state"], "model": run["model"],
                    "events": run["events"][after:], "next": len(run["events"]), "error": run["error"],
                    "cost": run.get("cost"), "started": run["started"]}

    def poll(self, rid: str, after=0) -> dict:
        run = self.runs.get(rid)
        if not run:
            raise FileNotFoundError("That reply is no longer tracked")
        return self._view(run, after)

    def stop(self, rid: str) -> dict:
        run = self.runs.get(rid)
        if not run:
            raise FileNotFoundError("That reply is no longer tracked")
        if run["state"] == "running":
            run["state"] = "stopping"
            run["proc"].terminate()
        return {"stopped": rid}

    def active(self) -> list[dict]:
        return [{"id": r["id"], "session": r["session"], "state": r["state"]} for r in self.runs.values() if r["state"] == "running"]

    # -------------------------------------------------------------------- models
    def account(self) -> dict:
        info = {"plan": "", "organization": "", "billing": "", "api_key": bool(os.environ.get("ANTHROPIC_API_KEY"))}
        try:
            creds = json.loads((self.home / ".credentials.json").read_text(encoding="utf-8")).get("claudeAiOauth", {})
            info["plan"] = str(creds.get("subscriptionType") or "")
        except (OSError, ValueError, AttributeError):
            pass
        try:
            account = json.loads((self.home.parent / ".claude.json").read_text(encoding="utf-8")).get("oauthAccount") or {}
            info["organization"] = str(account.get("organizationType") or "")
            info["billing"] = str(account.get("billingType") or "")
            info["plan"] = info["plan"] or info["organization"].replace("claude_", "")
        except (OSError, ValueError, AttributeError):
            pass
        return info

    def models(self) -> dict:
        try:
            saved = json.loads((self.state / "models.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        return {"account": self.account(), "checked": saved.get("checked"), "results": saved.get("results", []),
                "running": self.probe.get("running", False), "candidates": list(CANDIDATES)}

    def check_models(self, models=None) -> dict:
        names = [m for m in (models or CANDIDATES) if isinstance(m, str) and MODEL.match(m)][:8]
        with self.lock:
            if self.probe.get("running"):
                return self.models()
            self.probe = {"running": True}
        threading.Thread(target=self._probe, args=(names,), daemon=True).start()
        return self.models()

    def _probe(self, names: list[str]) -> None:
        results = []
        spool = self.state / "probe"
        spool.mkdir(exist_ok=True)
        try:
            for name in names:
                entry = {"model": name, "available": False, "resolved": "", "detail": ""}
                try:
                    proc = subprocess.run(self._argv(["-p", "--output-format", "json", "--max-turns", "1", "--model", name]),
                                          input="Reply with the single word OK.", capture_output=True, text=True,
                                          encoding="utf-8", errors="replace", timeout=120, cwd=str(spool), creationflags=self.flags)
                    data = {}
                    for line in reversed(proc.stdout.strip().splitlines()):
                        try:
                            data = json.loads(line)
                            break
                        except ValueError:
                            continue
                    usage = data.get("modelUsage") or {}
                    entry["resolved"] = ", ".join(usage) if isinstance(usage, dict) else ""
                    entry["available"] = proc.returncode == 0 and not data.get("is_error") and bool(data)
                    if not entry["available"]:
                        entry["detail"] = clip(str(data.get("result") or proc.stderr.strip() or proc.stdout.strip() or "Unavailable"), 300)
                    if data.get("session_id") and SID.match(data["session_id"]):
                        try:
                            self._find(data["session_id"]).unlink()
                        except (OSError, ValueError):
                            pass
                except subprocess.TimeoutExpired:
                    entry["detail"] = "No reply within 2 minutes"
                except OSError as exc:
                    entry["detail"] = clip(str(exc), 300)
                results.append(entry)
            self._write("models.json", {"checked": time.time(), "results": results})
        finally:
            self.probe = {"running": False}

    # -------------------------------------------------------------------- routes
    def handle(self, method: str, path: str, body: dict | None = None) -> dict:
        body = body or {}
        query = {}
        if "?" in path:
            path, raw = path.split("?", 1)
            query = dict(p.split("=", 1) for p in raw.split("&") if "=" in p)
        parts = [p for p in path.split("/") if p]
        if parts == ["models", "check"] and method == "POST":
            return self.check_models(body.get("models"))
        route = (method, *parts[:1], *(["*"] if len(parts) > 1 else []), *parts[2:])
        if route == ("GET", "health"):
            return {"version": VERSION, "claude": bool(self.command)}
        if route == ("GET", "sessions"):
            return {"sessions": self.sessions(int(query.get("limit", 60))), "runs": self.active()}
        if route == ("GET", "sessions", "*"):
            return self.read(parts[1], int(query.get("limit", 400)))
        if route == ("DELETE", "sessions", "*"):
            return self.delete(parts[1])
        if route == ("POST", "sessions", "*", "title"):
            return self.rename(parts[1], body.get("title"))
        if route == ("POST", "runs"):
            return self.start(body.get("prompt"), body.get("session") or None, body.get("model", ""),
                              body.get("mode", "default"), body.get("allow_mcp", True) is not False)
        if route == ("GET", "runs", "*"):
            return self.poll(parts[1], int(query.get("after", 0)))
        if route == ("POST", "runs", "*", "stop"):
            return self.stop(parts[1])
        if route == ("GET", "models"):
            return self.models()
        raise LookupError("Unknown bridge route")


def find_claude() -> list[str]:
    extra = os.pathsep.join([str(Path.home() / ".local" / "bin"), os.environ.get("PATH", "")])
    found = shutil.which("claude", path=extra)
    return [found] if found else []


def serve(port: int, token: str, bridge: Bridge) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        server_version = "ClaudeBridge/" + VERSION

        def log_message(self, *args):
            pass

        def _reply(self, code: int, value: dict) -> None:
            data = json.dumps(value, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _do(self, method: str) -> None:
            supplied = self.headers.get("Authorization", "")
            if not hmac.compare_digest(supplied.encode(), ("Bearer " + token).encode()):
                return self._reply(401, {"ok": False, "error": "Unauthorized"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > 200000:
                    raise ValueError("Request too large")
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
                if self.path == "/shutdown" and method == "POST":
                    self._reply(200, {"ok": True, "data": {}})
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                    return
                self._reply(200, {"ok": True, "data": bridge.handle(method, self.path, body)})
            except LookupError as exc:
                self._reply(404, {"ok": False, "error": str(exc)})
            except Exception as exc:
                self._reply(200, {"ok": False, "error": clip(str(exc), 1000)})

        def do_GET(self):
            self._do("GET")

        def do_POST(self):
            self._do("POST")

        def do_DELETE(self):
            self._do("DELETE")

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    server.serve_forever()


def main(argv: list[str]) -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["serve"])
    parser.add_argument("--port", type=int, default=17891)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--mcp", default="android")
    args = parser.parse_args(argv)
    token = Path(args.token_file).read_text(encoding="utf-8").strip()
    if len(token) < 32:
        raise SystemExit("Token file is missing or too short")
    state = Path(args.token_file).parent
    serve(args.port, token, Bridge(find_claude(), state, args.mcp))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
