from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
import winreg
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import claude, claude_bridge
from .downloads import find_tunnel
from .runtime import Runtime, is_admin, resource_root, server_command
from .storage import DEFAULTS, PERMISSIONS, VERSION, Logs, Secrets, Settings, home_path

LINKS = {"gitlab": "https://gitlab.com/ltseverydayyou/Windows-MCP",
         "release": "https://gitlab.com/ltseverydayyou/Windows-MCP/-/releases/permalink/latest",
         "vcredist": "https://aka.ms/vs/17/release/vc_redist.x64.exe",
         "docs": "https://developers.openai.com/api/docs/guides/secure-mcp-tunnels",
         "tunnels": "https://platform.openai.com/settings/organization/tunnels",
         "webview": "https://developer.microsoft.com/microsoft-edge/webview2/", **claude.LINKS}


class Service:
    def __init__(self, home: Path | None = None):
        self.home = home or home_path()
        self.settings = Settings(self.home)
        self.secrets = Secrets(self.home)
        self.logs = Logs(self.home, self.secrets)
        self.interface = None
        if self.secrets.problem:
            self.logs.add(self.secrets.problem, "warn")
        self.runtime = Runtime(self.settings, self.secrets, self.logs)
        self.window = None
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="WindowsMCP")
        self.ops = {}
        self.lock = threading.RLock()
        self.needs_restart = False
        self.prompts = claude.Prompts(self.home)
        self.chats = claude_bridge.Bridge([], self.home / "claude", "windows-mcp",
                                          popen_flags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.logs.add("Windows MCP Manager " + VERSION + " started")

    def status(self) -> dict:
        config = self.settings.snapshot()
        try:
            tunnel = self.runtime._tunnel(verify=False)
        except FileNotFoundError:
            tunnel = ""
        command = server_command()
        with self.lock:
            operations = [dict(value) for value in self.ops.values()]
        return {"version": VERSION, "settings": config, "credential_error": self.secrets.problem, "has_key": bool(self.secrets.get()), "is_admin": is_admin(),
                "runtime": self.runtime.status(), "tunnel_installed": bool(tunnel and Path(tunnel).is_file()),
                "tunnel_path": tunnel, "server_installed": all(Path(part).is_file() for part in command[:1]),
                "server_command": command, "data_dir": str(self.home), "needs_restart": self.needs_restart,
                "operations": operations, "tool_count": 85}

    def operation(self, name: str, fn) -> dict:
        with self.lock:
            if any(op["state"] == "running" for op in self.ops.values()):
                raise RuntimeError("Wait for the current setup operation to finish")
            for key in list(self.ops)[:-15]:
                del self.ops[key]
            op_id = uuid.uuid4().hex[:12]
            self.ops[op_id] = {"id": op_id, "name": name, "state": "running", "started": time.time()}

        def work():
            try:
                result = fn()
                with self.lock:
                    self.ops[op_id].update({"state": "completed", "result": result, "finished": time.time()})
            except Exception as exc:
                error = self.secrets.redact(str(exc))
                self.logs.add(error, "error")
                with self.lock:
                    self.ops[op_id].update({"state": "error", "error": error, "finished": time.time()})

        self.pool.submit(work)
        return {"operation_id": op_id}

    def save_settings(self, changes: dict) -> dict:
        if "remember_key" in changes:
            raise ValueError("Use the key controls to change credential storage")
        before = self.settings.snapshot()
        result = self.settings.update(changes)
        if result["run_at_login"] != before["run_at_login"] or "run_at_login" in changes and result["run_at_login"]:
            try:
                self._startup(result["run_at_login"])
            except Exception:
                self.settings.update({"run_at_login": before["run_at_login"]})
                raise
        access_keys = {*PERMISSIONS, "allowed_roots", "allow_all_filesystem"}
        if any(key in access_keys and before[key] != result[key] for key in changes):
            self.needs_restart = bool(self.runtime.status()["pid"])
        self.logs.add("Manager settings saved", "ok")
        if any(before[k] != result[k] for k in ("tunnel_id", "profile", "tunnel_client")):
            self.needs_restart = bool(self.runtime.status()["pid"])
        return result

    def _startup(self, enabled: bool) -> None:
        path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                command = self.launch_command() + ["--start-minimized", "--auto-start"]
                winreg.SetValueEx(key, "WindowsMCP", 0, winreg.REG_SZ, subprocess.list2cmdline(command))
            else:
                try:
                    winreg.DeleteValue(key, "WindowsMCP")
                except FileNotFoundError:
                    pass

    def launch_command(self) -> list[str]:
        if getattr(sys, "frozen", False):
            command = [sys.executable]
        else:
            pythonw = Path(sys.executable).with_name("pythonw.exe")
            command = [str(pythonw if pythonw.exists() else Path(sys.executable)), str(resource_root() / "manager_entry.py")]
        return command + ["--home", str(self.home)]

    def set_key(self, value: str, remember: bool) -> dict:
        if (status := self.runtime.status()).get("wanted") or status["pid"]:
            raise RuntimeError("Stop the tunnel before replacing its credential")
        if not isinstance(value, str) or not isinstance(remember, bool):
            raise ValueError("Invalid runtime API key settings")
        value = value.strip()
        if not value or len(value) > 8192 or any(not "!" <= ch <= "~" for ch in value):
            raise ValueError("Enter one runtime API key without spaces")
        self.secrets.set(value, remember)
        self.settings.update({"remember_key": remember})
        self.logs.add("Runtime key stored " + ("with Windows user encryption" if remember else "for this session"), "ok")
        return {"has_key": True, "remember_key": remember}

    def import_credential(self, remember: bool = True) -> dict:
        if (status := self.runtime.status()).get("wanted") or status["pid"]:
            raise RuntimeError("Stop the tunnel before replacing its credential")
        path = self.browse("credential")
        if not path:
            return {"imported": False}
        with Path(path).open("rb") as stream:
            raw = stream.read(32769)
        if len(raw) > 32768:
            raise ValueError("Credential file is too large")
        try:
            value = raw.decode("utf-8-sig").strip()
        except UnicodeError:
            raise ValueError("Select a UTF-8 text file containing one runtime credential") from None
        if not value or len(value) > 8192 or any(ch.isspace() for ch in value):
            raise ValueError("Select a text file containing one runtime credential")
        self.set_key(value, remember)
        return {"imported": True, "has_key": True, "remember_key": remember}

    def clear_key(self) -> dict:
        if (status := self.runtime.status()).get("wanted") or status["pid"]:
            raise RuntimeError("Stop the tunnel before removing its key")
        self.secrets.clear()
        self.settings.update({"remember_key": False})
        self.logs.add("Runtime key removed")
        return {"has_key": False}

    def import_existing(self, import_key: bool = False) -> dict:
        legacy = Path(os.environ.get("LOCALAPPDATA", "")) / "OpenAI" / "pc-mcp"
        path = legacy / "config.json"
        if self.runtime.status()["wanted"]:
            raise RuntimeError("Stop the tunnel before importing another setup")
        value = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
        changes = {key: value[key] for key in [*PERMISSIONS, "allowed_roots", "allow_all_filesystem"] if key in value}
        tunnel = find_tunnel(self.home)
        if tunnel and not self.settings.snapshot()["tunnel_client"]:
            changes["tunnel_client"] = tunnel
        profile_roots = [Path(os.environ.get("APPDATA", "")) / "tunnel-client",
                         Path.home() / ".config" / "tunnel-client",
                         Path(os.environ.get("LOCALAPPDATA", "")) / "tunnel-client"]
        profile = next((base / name for base in profile_roots for name in ("pc-mcp.yaml", "pc-mcp.yml", "profiles/pc-mcp.yaml")
                        if (base / name).is_file()), None)
        if profile:
            import yaml
            document = yaml.safe_load(profile.read_text(encoding="utf-8-sig")) or {}
            plane = document.get("control_plane", document.get("control-plane", {}))
            tunnel_id = plane.get("tunnel_id", plane.get("tunnel-id", "")) if isinstance(plane, dict) else ""
            if isinstance(tunnel_id, str) and tunnel_id.startswith("tunnel_"):
                changes["tunnel_id"] = tunnel_id
        if not path.is_file() and not profile and not import_key:
            raise FileNotFoundError("No legacy settings or tunnel profile found")
        if import_key:
            import win32crypt
            key_path = legacy / ".control-plane-key"
            blob = bytes.fromhex(key_path.read_text(encoding="utf-8-sig").strip())
            value = win32crypt.CryptUnprotectData(blob, None, None, None, 0)[1].decode("utf-16-le")
            if self.secrets.get() or self.secrets.path.exists():
                raise ValueError("A credential already exists. Import settings without the legacy credential.")
            self.set_key(value, True)
        if changes:
            self.save_settings(changes)
        self.logs.add("Existing PC MCP settings imported into this manager", "ok")
        return {"imported": True, "key_imported": import_key}

    def tools(self) -> list:
        if self.runtime.catalog:
            return self.runtime.catalog
        path = resource_root() / "assets" / "catalog.json"
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))["tools"]
        return []

    def server_entry(self) -> dict:
        command = server_command()
        return {"command": command[0], "args": command[1:], "env": {"WINDOWS_MCP_HOME": str(self.home)}}

    def stdio_config(self) -> str:
        return json.dumps({"mcpServers": {"windows-mcp": self.server_entry()}}, indent=2)

    def copy_stdio(self) -> dict:
        return self.copy_text(self.stdio_config())

    def claude_status(self) -> dict:
        cli = claude.find_cli()
        desktop = [{"path": str(path), "installed": claude.desktop_installed(path), "configured": claude.desktop_has(path)}
                   for path in claude.desktop_paths()]
        return {"cli": cli, "code_configured": claude.code_has(cli), "desktop": desktop,
                "desktop_installed": any(item["installed"] for item in desktop),
                "desktop_configured": any(item["configured"] for item in desktop),
                "code_command": claude.code_command(self.server_entry()), "prompts": self.prompts.list()}

    def claude_desktop(self, enable: bool) -> dict:
        paths = [path for path in claude.desktop_paths() if claude.desktop_installed(path)]
        if not paths:
            raise FileNotFoundError("Claude Desktop was not found. Install it and open it once, then try again.")
        entry = self.server_entry() if enable else None
        results = [claude.desktop_merge(path, entry) for path in paths]
        self.logs.add(("Added Windows MCP to" if enable else "Removed Windows MCP from") + " Claude Desktop. Restart Claude to apply.", "ok")
        return {"results": results, "restart_required": any(item["changed"] for item in results)}

    def claude_code(self, enable: bool) -> dict:
        cli = claude.find_cli()
        result = claude.code_add(cli, self.server_entry()) if enable else claude.code_remove(cli)
        self.logs.add(("Added Windows MCP to" if enable else "Removed Windows MCP from") + " Claude Code (user scope)", "ok")
        return result

    def claude_ask(self, prompt, model) -> dict:
        result = claude.ask(claude.find_cli(), prompt, model)
        self.logs.add("Opened Claude Code with a prompt", "ok")
        return result

    def claude_chats(self, method, path, body) -> dict:
        if method not in {"GET", "POST", "DELETE"} or not isinstance(path, str) or not path.startswith("/"):
            raise ValueError("Invalid chat request")
        cli = claude.find_cli()
        self.chats.command = claude.launcher(cli) if cli else []
        return self.chats.handle(method, path, body if isinstance(body, dict) else {})

    def claude_resume(self, session) -> dict:
        if not isinstance(session, str) or not claude_bridge.SID.match(session):
            raise ValueError("Invalid session id")
        argv = claude.launcher(claude.find_cli()) + ["--resume", session]
        subprocess.Popen(argv, cwd=str(Path.home()), creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0), close_fds=True)
        return {"launched": True}

    def copy_text(self, text: str) -> dict:
        import win32clipboard
        import win32gui
        owner = win32gui.CreateWindowEx(0, "STATIC", "Windows MCP clipboard", 0, 0, 0, 0, 0, -3, 0, 0, None)
        opened = False
        try:
            for _ in range(10):
                try:
                    win32clipboard.OpenClipboard(owner)
                    opened = True
                    break
                except Exception:
                    time.sleep(0.02)
            if not opened:
                raise RuntimeError("The clipboard is busy; try again")
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardText(text, win32clipboard.CF_UNICODETEXT)
        finally:
            if opened:
                win32clipboard.CloseClipboard()
            win32gui.DestroyWindow(owner)
        return {"copied": True}

    def browse(self, kind: str) -> str:
        if not self.window:
            raise RuntimeError("File picker is only available in the desktop app")
        import webview
        if kind == "folder":
            result = self.window.create_file_dialog(webview.FileDialog.FOLDER)
        elif kind == "tunnel":
            result = self.window.create_file_dialog(webview.FileDialog.OPEN, file_types=("Windows executable (*.exe)",))
        elif kind == "credential":
            result = self.window.create_file_dialog(webview.FileDialog.OPEN, file_types=("Credential files (*.txt;*.key)", "All files (*.*)"))
        else:
            raise ValueError("Unknown picker")
        return result[0] if result else ""

    def open_link(self, name: str) -> dict:
        import webbrowser
        url = self.runtime.status()["health_url"] + "/health" if name == "health" else LINKS.get(name, "")
        if not url or url == "/health":
            raise ValueError("This link is unavailable")
        webbrowser.open(url)
        return {"opened": True}

    def open_folder(self, name: str) -> dict:
        paths = {"data": self.home, "logs": self.home / "logs", "exports": self.home / "exports"}
        path = paths.get(name)
        if not path:
            raise ValueError("Unknown application folder")
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(str(path))
        return {"opened": str(path)}

    def elevate(self) -> dict:
        if is_admin():
            return {"already_admin": True}
        import ctypes
        command = self.launch_command()
        shell = ctypes.windll.shell32.ShellExecuteW
        shell.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int]
        shell.restype = ctypes.c_void_p
        result = shell(None, "runas", command[0], subprocess.list2cmdline(command[1:]), str(self.home), 1) or 0
        if result <= 32:
            raise RuntimeError("Administrator relaunch was cancelled or could not start")
        if self.window:
            threading.Timer(0.5, self.window.destroy).start()
        return {"relaunching": True}

    def export_diagnostics(self) -> dict:
        from datetime import datetime
        folder = self.home / "exports"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / ("Windows-MCP-diagnostics-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".zip")
        report = {"version": VERSION, "admin": is_admin(), "settings": self.settings.snapshot(),
                  "runtime": self.runtime.status(), "logs": self.logs.read()}
        text = self.secrets.redact(json.dumps(report, indent=2))
        with zipfile.ZipFile(path, "x", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("diagnostics.json", text)
        self.logs.add("Redacted diagnostic archive exported", "ok")
        return {"path": str(path)}

    def close(self) -> None:
        for run in list(self.chats.runs.values()):
            if run["state"] == "running":
                run["proc"].terminate()
        self.runtime.close()
        self.pool.shutdown(wait=False, cancel_futures=True)


class BridgeAPI:
    def __init__(self, service: Service):
        self._service = service

    def call(self, action: str, payload: dict | None = None) -> dict:
        service = self._service
        data = payload or {}
        try:
            if not isinstance(data, dict):
                raise ValueError("Action payload must be an object")
            actions = {"status": service.status, "tools": service.tools,
                       "save_settings": lambda: service.save_settings(data.get("changes", {})),
                       "import_existing": lambda: service.import_existing(bool(data.get("import_key", False))),
                       "set_key": lambda: service.set_key(data.get("value"), data.get("remember", False)),
                       "import_credential": lambda: service.import_credential(bool(data.get("remember", True))),
                       "clear_credential": service.clear_key,
                       "clear_interface": lambda: {"path": service.interface.refresh()},
                       "browse": lambda: service.browse(data.get("kind", "folder")),
                       "open_link": lambda: service.open_link(data.get("name", "")),
                       "open_folder": lambda: service.open_folder(data.get("name", "data")),
                       "logs": lambda: service.logs.read(int(data.get("after", 0))),
                       "clear_logs": lambda: service.logs.clear(), "stdio_config": service.stdio_config,
                       "copy_stdio": service.copy_stdio,
                       "claude_status": service.claude_status,
                       "claude_chats": lambda: service.claude_chats(data.get("method"), data.get("path"), data.get("body")),
                       "claude_resume": lambda: service.claude_resume(data.get("session")),
                       "claude_desktop": lambda: service.claude_desktop(data.get("enable", True) is not False),
                       "claude_code": lambda: service.claude_code(data.get("enable", True) is not False),
                       "claude_ask": lambda: service.claude_ask(data.get("prompt"), data.get("model", "")),
                       "claude_copy_code": lambda: service.copy_text(claude.code_command(service.server_entry())),
                       "claude_copy_desktop": service.copy_stdio,
                       "claude_save_prompt": lambda: service.prompts.save(data.get("title", ""), data.get("prompt")),
                       "claude_delete_prompt": lambda: service.prompts.delete(data.get("index")),
                       "elevate": service.elevate, "export_diagnostics": service.export_diagnostics,
                       "stop": service.runtime.stop}
            operations = {"install": service.runtime.install, "update_tunnel": service.runtime.update_tunnel,
                          "preflight": service.runtime.preflight, "configure": service.runtime.configure,
                          "doctor": service.runtime.doctor, "start": service.runtime.start, "restart": service.runtime.restart}
            if action in operations:
                result = service.operation(action, operations[action])
                if action in {"start", "restart"}:
                    service.needs_restart = False
            elif action in actions:
                result = actions[action]()
            else:
                raise ValueError("Unknown manager action")
            return {"ok": True, "data": result}
        except Exception as exc:
            error = service.secrets.redact(str(exc))
            service.logs.add(error, "error")
            return {"ok": False, "error": error}
