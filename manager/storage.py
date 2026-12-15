from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from collections import deque
from pathlib import Path
from datetime import datetime, timezone

import win32api
import win32con
import win32crypt
import win32security

VERSION = "1.1.1"
PERMISSIONS = {"filesystem_enabled": True, "file_write_enabled": True, "shell_enabled": True,
               "desktop_control_enabled": True, "ui_automation_enabled": True, "screenshots_enabled": True,
               "clipboard_enabled": True, "network_enabled": True, "git_enabled": True, "service_control_enabled": True}
DEFAULTS = {"profile": "windows-mcp", "tunnel_id": "", "tunnel_client": "", "remember_key": False,
            "admin_mode": False, "auto_reconnect": True, "auto_start": False, "run_at_login": False,
            "accent": "#3b82f6", "compact": True, "motion": True, "theme": "dark",
            "allowed_roots": [str(Path.home())], "allow_all_filesystem": False, **PERMISSIONS}


def home_path() -> Path:
    raw = os.environ.get("WINDOWS_MCP_MANAGER_HOME")
    return Path(raw).resolve() if raw else Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "WindowsMCP"


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".windows-mcp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def write_json(path: Path, data: dict) -> None:
    write_atomic(path, json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"))


class Settings:
    def __init__(self, home: Path):
        self.home = home
        self.path = home / "manager-settings.json"
        self.lock = threading.RLock()
        self.data = {**DEFAULTS, "allowed_roots": list(DEFAULTS["allowed_roots"])}
        if self.path.exists():
            value = json.loads(self.path.read_text(encoding="utf-8-sig"))
            self.data.update({key: val for key, val in value.items() if key in DEFAULTS})
        self.home.mkdir(parents=True, exist_ok=True)
        self._validate(self.data, existing=True)

    @staticmethod
    def _validate(value: dict, existing=False) -> None:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", value["profile"]):
            raise ValueError("Profile names may use letters, numbers, periods, underscores, and hyphens")
        if value["tunnel_id"] and not re.fullmatch(r"tunnel_[A-Za-z0-9]{8,128}", value["tunnel_id"]):
            raise ValueError("Enter a valid tunnel_ identifier from OpenAI Platform")
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", value["accent"]):
            raise ValueError("Accent must be a six-digit hex color")
        if value["theme"] not in {"dark", "light"}:
            raise ValueError("Theme must be dark or light")
        if not isinstance(value["allowed_roots"], list) or not 1 <= len(value["allowed_roots"]) <= 32:
            raise ValueError("Choose between 1 and 32 allowed folders")
        for raw in value["allowed_roots"]:
            folder = Path(os.path.expandvars(os.path.expanduser(raw)))
            if not folder.is_absolute() or (not existing and not folder.is_dir()):
                raise ValueError(f"Allowed folder does not exist: {raw}")
        for key, default in DEFAULTS.items():
            if isinstance(default, bool) and not isinstance(value[key], bool):
                raise ValueError(f"{key} must be true or false")
        if not isinstance(value["tunnel_client"], str) or len(value["tunnel_client"]) > 32767:
            raise ValueError("Invalid tunnel-client path")

    def update(self, changes: dict) -> dict:
        if set(changes) - set(DEFAULTS):
            raise ValueError("Unknown setting")
        with self.lock:
            value = {**self.data, **changes}
            self._validate(value, existing=value["allowed_roots"] == self.data["allowed_roots"])
            write_json(self.path, value)
            self.data = value
            self.write_runtime()
            return dict(value)

    def write_runtime(self) -> None:
        with self.lock:
            value = {key: self.data[key] for key in [*PERMISSIONS, "allowed_roots", "allow_all_filesystem"]}
            value.update({"shell_timeout_seconds": 120, "max_file_bytes": 2097152,
                          "max_output_chars": 120000, "max_screenshot_pixels": 20000000})
            write_json(self.home / "config.json", value)

    def snapshot(self) -> dict:
        with self.lock:
            return {**self.data, "allowed_roots": list(self.data["allowed_roots"])}


class Secrets:
    def __init__(self, home: Path):
        self.path = home / "runtime-key.dpapi"
        self.value = ""
        self.problem = ""
        inherited = os.environ.pop("CONTROL_PLANE_API_KEY", "").strip()
        self.lock = threading.RLock()
        self.entropy = b"Windows-MCP.runtime-key.v1"
        if self.path.is_file():
            try:
                self.value = win32crypt.CryptUnprotectData(self.path.read_bytes(), self.entropy, None, None, 0)[1].decode("utf-8").strip()
            except Exception:
                self.problem = "Windows could not unlock the saved tunnel credential. Check the Windows account or reimport it."
        elif inherited and len(inherited) <= 8192 and not any(ch.isspace() for ch in inherited):
            self.value = inherited

    def set(self, value: str, remember: bool) -> None:
        if not isinstance(value, str) or len(value) > 8192 or "\n" in value or "\r" in value:
            raise ValueError("Select a single tunnel credential")
        with self.lock:
            chosen = value.strip() or self.value
            if not chosen:
                raise ValueError("Enter a runtime API key or import a credential first")
            if remember:
                blob = win32crypt.CryptProtectData(chosen.encode("utf-8"), "Windows MCP runtime key", self.entropy, None, None, 0)
                token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
                try:
                    sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
                finally:
                    token.Close()
                sid_text = win32security.ConvertSidToStringSid(sid)
                desc = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
                    f"D:P(A;;FA;;;{sid_text})(A;;FA;;;SY)", win32security.SDDL_REVISION_1)
                temp = self.path.with_name(".runtime-" + os.urandom(12).hex())
                try:
                    write_atomic(temp, blob)
                    win32security.SetFileSecurity(str(temp), win32security.DACL_SECURITY_INFORMATION, desc)
                    os.replace(temp, self.path)
                finally:
                    temp.unlink(missing_ok=True)
            self.value = chosen
            self.problem = ""

    def clear(self) -> None:
        with self.lock:
            self.path.unlink(missing_ok=True)
            self.value = ""
            self.problem = ""

    def get(self) -> str:
        with self.lock:
            return self.value

    def redact(self, text: str) -> str:
        with self.lock:
            if self.value:
                text = text.replace(self.value, "[redacted]")
        text = re.sub(r"\bsk-[A-Za-z0-9_-]{12,}", "[redacted]", text)
        text = re.sub(r"(?i)(authorization\s*:\s*bearer\s+)[^\s\"']+", r"\1[redacted]", text)
        return text


class Logs:
    def __init__(self, home: Path, secrets: Secrets):
        self.path = home / "logs" / "manager.log"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.secrets = secrets
        self.rows = deque(maxlen=1000)
        self.seq = 0
        self.lock = threading.RLock()

    def add(self, message: str, level: str = "info", source: str = "manager") -> None:
        message = self.secrets.redact(str(message))[:16000]
        with self.lock:
            self.seq += 1
            row = {"seq": self.seq, "time": datetime.now(timezone.utc).isoformat(), "level": level,
                   "source": source, "message": message}
            self.rows.append(row)
            if self.path.exists() and self.path.stat().st_size > 2_000_000:
                old = self.path.with_suffix(".previous.log")
                os.replace(self.path, old)
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=True) + "\n")

    def read(self, after: int = 0) -> dict:
        with self.lock:
            return {"rows": [dict(row) for row in self.rows if row["seq"] > after], "next_seq": self.seq,
                    "dropped": bool(self.rows and after and after < self.rows[0]["seq"] - 1)}

    def clear(self) -> None:
        with self.lock:
            self.rows.clear()
            self.path.write_text("", encoding="utf-8")
