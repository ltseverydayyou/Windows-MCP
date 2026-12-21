"""Claude Desktop / Claude Code integration and in-app prompt launching.

Kept free of pywin32 imports so it can be unit-tested on any platform.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

NAME = "windows-mcp"
MODELS = {"", "opus", "sonnet", "haiku"}
MAX_PROMPT = 16000
MAX_SAVED = 30
LINKS = {"claude_docs": "https://code.claude.com/docs/en/mcp",
         "claude_install": "https://code.claude.com/docs/en/setup",
         "claude_desktop": "https://claude.ai/download"}


def _atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".windows-mcp-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


# ---------------------------------------------------------------- Claude Desktop

def desktop_paths(env=os.environ) -> list[Path]:
    """Config files for the standard installer and, if present, the Microsoft Store package."""
    paths = []
    appdata = env.get("APPDATA")
    if appdata:
        paths.append(Path(appdata) / "Claude" / "claude_desktop_config.json")
    local = env.get("LOCALAPPDATA")
    if local:
        packages = Path(local) / "Packages"
        if packages.is_dir():
            for pkg in sorted(packages.glob("Claude_*")):
                paths.append(pkg / "LocalCache" / "Roaming" / "Claude" / "claude_desktop_config.json")
    return paths


def desktop_installed(path: Path) -> bool:
    return path.parent.is_dir()


def _read_config(path: Path) -> dict:
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8-sig").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON (line {exc.lineno}). Fix or remove it in Claude → Settings → Developer, then try again.") from None
    if not isinstance(value, dict) or not isinstance(value.get("mcpServers", {}), dict):
        raise ValueError(f"{path} has an unexpected layout. Edit it in Claude → Settings → Developer.")
    return value


def desktop_has(path: Path, name: str = NAME) -> bool:
    try:
        return name in _read_config(path).get("mcpServers", {})
    except (OSError, ValueError):
        return False


def desktop_merge(path: Path, entry: dict | None, name: str = NAME) -> dict:
    """Add (entry) or remove (None) one server, keeping every other setting. Backs up the old file."""
    value = _read_config(path)
    servers = dict(value.get("mcpServers", {}))
    if entry is None:
        if name not in servers:
            return {"changed": False, "path": str(path)}
        servers.pop(name)
    else:
        if servers.get(name) == entry:
            return {"changed": False, "path": str(path)}
        servers[name] = entry
    backup = None
    if path.is_file():
        backup = path.with_name(path.name + ".bak")
        shutil.copy2(path, backup)
    value["mcpServers"] = servers
    _atomic(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")
    return {"changed": True, "path": str(path), "backup": str(backup) if backup else None}


# ------------------------------------------------------------------- Claude Code

def find_cli(env=os.environ) -> str:
    found = shutil.which("claude")
    if found:
        return found
    candidates = []
    if env.get("USERPROFILE"):
        candidates.append(Path(env["USERPROFILE"]) / ".local" / "bin" / "claude.exe")
    if env.get("APPDATA"):
        candidates.append(Path(env["APPDATA"]) / "npm" / "claude.cmd")
    return next((str(p) for p in candidates if p.is_file()), "")


def launcher(cli: str, env=os.environ) -> list[str]:
    """argv prefix that runs Claude Code without cmd.exe or PowerShell re-parsing arguments."""
    if not cli:
        raise FileNotFoundError("Claude Code was not found. Install it, open a new terminal once, then try again.")
    path = Path(cli)
    if path.suffix.lower() in {".cmd", ".bat", ".ps1", ""}:
        script = path.parent / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
        node = path.parent / "node.exe"
        node = str(node) if node.is_file() else shutil.which("node", path=env.get("PATH"))
        if script.is_file() and node:
            return [node, str(script)]
        if path.suffix:
            raise FileNotFoundError("Could not resolve the npm Claude Code launcher. Install the native Claude Code build instead.")
    return [cli]


def code_entry(entry: dict) -> dict:
    return {"type": "stdio", **entry}


def code_command(entry: dict, name: str = NAME) -> str:
    """PowerShell-safe one-liner for adding the server to Claude Code."""
    payload = json.dumps(code_entry(entry), separators=(",", ":")).replace("'", "''")
    return f"claude mcp add-json --scope user {name} '{payload}'"


def _run(command: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, creationflags=flags, stdin=subprocess.DEVNULL)


def code_has(cli: str, name: str = NAME, home: Path | None = None) -> bool | None:
    """Whether Claude Code has the server at user scope (read from ~/.claude.json, no process launch)."""
    if not cli:
        return None
    try:
        value = json.loads(((home or Path.home()) / ".claude.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    servers = value.get("mcpServers") if isinstance(value, dict) else None
    return isinstance(servers, dict) and name in servers


def code_add(cli: str, entry: dict, name: str = NAME) -> dict:
    base = launcher(cli)
    _run(base + ["mcp", "remove", "--scope", "user", name], timeout=30)
    result = _run(base + ["mcp", "add-json", "--scope", "user", name, json.dumps(code_entry(entry))])
    if result.returncode != 0:
        raise RuntimeError("Claude Code could not add the server: " + (result.stderr or result.stdout).strip()[:400])
    return {"added": True, "cli": cli}


def code_remove(cli: str, name: str = NAME) -> dict:
    result = _run(launcher(cli) + ["mcp", "remove", "--scope", "user", name], timeout=30)
    return {"removed": result.returncode == 0}


# ----------------------------------------------------------------------- Prompts

def clean_prompt(raw) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Write a prompt first")
    text = raw.strip()
    if len(text) > MAX_PROMPT or "\0" in text:
        raise ValueError(f"Prompts are limited to {MAX_PROMPT} characters")
    return text


def clean_model(raw) -> str:
    model = (raw or "").strip() if isinstance(raw, str) else ""
    if model not in MODELS:
        raise ValueError("Choose a Claude model")
    return model


def ask_argv(cli: str, prompt: str, model: str, env=os.environ) -> list[str]:
    text, model = clean_prompt(prompt), clean_model(model)
    return launcher(cli, env) + (["--model", model] if model else []) + [text]


def ask(cli: str, prompt: str, model: str, cwd: Path | None = None) -> dict:
    """Open Claude Code in a new console window. Arguments are passed as argv, never through a shell."""
    argv = ask_argv(cli, prompt, model)
    subprocess.Popen(argv, cwd=str(cwd or Path.home()), creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
                     close_fds=True)
    return {"launched": True}


class Prompts:
    """Saved prompts, kept in the manager profile folder."""

    def __init__(self, home: Path):
        self.path = home / "claude-prompts.json"

    def list(self) -> list[dict]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return []
        return [item for item in value if isinstance(item, dict) and isinstance(item.get("title"), str)
                and isinstance(item.get("text"), str)][:MAX_SAVED] if isinstance(value, list) else []

    def save(self, title, text) -> list[dict]:
        text = clean_prompt(text)
        title = title.strip() if isinstance(title, str) else ""
        title = title or (text[:40] + "…" if len(text) > 40 else text)
        title = re.sub(r"\s+", " ", title)
        if len(title) > 60:
            raise ValueError("Prompt names are limited to 60 characters")
        items = [{"title": title, "text": text}] + [item for item in self.list() if item["title"] != title]
        items = items[:MAX_SAVED]
        _atomic(self.path, json.dumps(items, indent=2, ensure_ascii=False))
        return items

    def delete(self, index) -> list[dict]:
        items = self.list()
        if not isinstance(index, int) or not 0 <= index < len(items):
            raise ValueError("That prompt no longer exists")
        items.pop(index)
        _atomic(self.path, json.dumps(items, indent=2, ensure_ascii=False))
        return items
