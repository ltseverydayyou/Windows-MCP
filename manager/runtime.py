from __future__ import annotations

import ctypes
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

import psutil
import win32job

from .downloads import find_tunnel, install_tunnel, verify_digest
from .storage import write_atomic


def resource_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent.parent


def server_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [str(Path(sys.executable).parent / "server" / "WindowsMcpServer.exe")]
    return [sys.executable, str(resource_root() / "runtime" / "server.py")]


def is_admin() -> bool:
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


class Runtime:
    def __init__(self, settings, secrets, logs):
        self.settings = settings
        self.secrets = secrets
        self.logs = logs
        self.home = settings.home
        self.profile_dir = self.home / "profiles"
        self.health_file = self.home / "runtime" / ("health-" + uuid.uuid4().hex + ".url")
        self.lock = threading.RLock()
        self.command_lock = threading.RLock()
        self.commands = {}
        self.proc = None
        self.job = None
        self.wanted = False
        self.quit = threading.Event()
        self.state = "stopped"
        self.error = ""
        self.started = None
        self.retries = 0
        self.next_retry = 0.0
        self.last_health = 0.0
        self.last_alive = 0.0
        self.ready_since = None
        self.health_ok = False
        self.catalog = []
        self.settings.write_runtime()
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.health_file.parent.mkdir(parents=True, exist_ok=True)
        threading.Thread(target=self._supervise, daemon=True).start()

    def _environment(self, with_key: bool = False) -> dict[str, str]:
        env = os.environ.copy()
        for name in tuple(env):
            if name.startswith(("CONTROL_PLANE_", "TUNNEL_CLIENT_", "MCP_", "HEALTH_", "ADMIN_UI_")) or name in {
                "OPENAI_API_KEY", "OPENAI_ADMIN_KEY", "LOG_HTTP_RAW_UNSAFE", "TRACING_ENABLED"
            }:
                env.pop(name, None)
        env.update({"WINDOWS_MCP_HOME": str(self.home), "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"})
        if getattr(sys, "frozen", False):
            env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        if with_key:
            value = self.secrets.get()
            if not value:
                raise ValueError("Enter a runtime API key or import a tunnel credential in ChatGPT Tunnel before connecting")
            env["CONTROL_PLANE_API_KEY"] = value
        return env

    def _tunnel(self, verify=True) -> str:
        configured = self.settings.snapshot()["tunnel_client"]
        bundled = resource_root() / "assets" / "tunnel-client.exe"
        managed = self.home / "bin" / "tunnel-client.exe"
        selected = Path(configured) if configured else None
        previous_bundle = selected and tuple(part.lower() for part in selected.parts[-3:]) == ("_internal", "assets", "tunnel-client.exe")
        if selected and selected.is_file() and selected not in (managed, bundled) and not (previous_bundle and bundled.is_file()):
            return str(selected)
        if bundled.is_file():
            info = json.loads(bundled.with_suffix(".json").read_text(encoding="utf-8"))
            if managed.is_file() and selected == managed:
                try:
                    record = json.loads(managed.with_name("tunnel-release.json").read_text(encoding="utf-8"))
                    def version(value):
                        return tuple(int(part) for part in value.lstrip("v").split("."))
                    if version(record["version"]) > version(info["version"]) and record.get("executable_sha256"):
                        if verify:
                            verify_digest(managed.read_bytes(), record["executable_sha256"])
                        return str(managed)
                except (KeyError, OSError, TypeError, ValueError, AttributeError):
                    pass
            if verify:
                verify_digest(bundled.read_bytes(), info["executable_sha256"])
            return str(bundled)
        value = find_tunnel(self.home)
        if not value:
            raise FileNotFoundError("Install tunnel-client from Setup or select an existing executable")
        return value

    def _run(self, args: list[str], timeout: int = 30, with_key: bool = False, log_output: bool = True) -> dict:
        handle = win32job.CreateJobObject(None, "Local\\Windows-MCP-Setup-" + uuid.uuid4().hex)
        info = win32job.QueryInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation, info)
        proc = None
        try:
            proc = subprocess.Popen(args, cwd=str(self.home), env=self._environment(with_key), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            win32job.AssignProcessToJobObject(handle, int(proc._handle))
            with self.command_lock:
                if self.quit.is_set():
                    raise RuntimeError("The manager is closing")
                self.commands[proc.pid] = (proc, handle)
            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                win32job.TerminateJobObject(handle, 1)
                proc.communicate(timeout=5)
                raise RuntimeError("The setup command timed out") from None
            code = proc.returncode
        finally:
            with self.command_lock:
                if proc:
                    self.commands.pop(proc.pid, None)
            handle.Close()
            if proc:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                for stream in (proc.stdout, proc.stderr):
                    if stream:
                        stream.close()
        stdout = self.secrets.redact(out or "")
        stderr = self.secrets.redact(err or "")
        if log_output:
            for text in (stdout, stderr):
                if text.strip():
                    self.logs.add(text.strip()[:16000], "info" if code == 0 else "error", "runtime")
        if code:
            raise RuntimeError((stderr or stdout or f"Process exited with code {code}").strip()[:16000])
        return {"stdout": stdout, "stderr": stderr, "exit_code": code}

    def preflight(self) -> dict:
        self.logs.add("Checking the bundled Windows MCP server")
        result = self._run([*server_command(), "--self-test"], timeout=240, log_output=False)
        report = json.loads(result["stdout"].lstrip("\ufeff"))
        if not report.get("ok") or report.get("tool_count") != 85 or len({t.get("name") for t in report.get("tools", [])}) != 85:
            raise RuntimeError("The MCP runtime did not report all 85 tools")
        self.catalog = report["tools"]
        self.logs.add(f"Windows MCP runtime ready: {report['tool_count']} tools", "ok")
        return {"ok": True, "version": report["version"], "tool_count": report["tool_count"]}

    def install(self) -> dict:
        report = self.preflight()
        try:
            tunnel = self._tunnel()
        except FileNotFoundError:
            tunnel = str(install_tunnel(self.home, self.logs.add))
            self.settings.update({"tunnel_client": tunnel})
        self.logs.add("Required runtime and tunnel client are ready", "ok")
        return {**report, "tunnel_client": tunnel}

    def update_tunnel(self) -> dict:
        with self.lock:
            if self.proc and self.proc.poll() is None:
                raise RuntimeError("Stop this manager's tunnel before updating its executable")
        tunnel = install_tunnel(self.home, self.logs.add)
        self.settings.update({"tunnel_client": str(tunnel)})
        return {"tunnel_client": str(tunnel)}

    def configure(self) -> dict:
        with self.lock:
            config = self.settings.snapshot()
            if not config["tunnel_id"]:
                raise ValueError("Enter a tunnel ID from OpenAI Platform")
            if self.proc and self.proc.poll() is None:
                raise RuntimeError("Stop this manager's tunnel before changing its profile")
            self.settings.write_runtime()
            tunnel = self._tunnel()
            args = [tunnel, "init", "--sample", "sample_mcp_stdio_local", "--profile", config["profile"],
                    "--profile-dir", str(self.profile_dir), "--tunnel-id", config["tunnel_id"],
                    "--mcp-command", subprocess.list2cmdline([part.replace("\\", "/") for part in server_command()]), "--health-listen-addr", "127.0.0.1:0",
                    "--force"]
            self._run(args, timeout=30, log_output=False)
            self.logs.add("Tunnel profile saved without credentials", "ok")
            return {"profile": config["profile"], "profile_dir": str(self.profile_dir)}

    def doctor(self) -> dict:
        local = self.preflight()
        config = self.settings.snapshot()
        if not self.secrets.get() or not config["tunnel_id"]:
            self.logs.add("Local checks passed. Hosted checks need a tunnel ID and saved credential.")
            return {**local, "local_only": True}
        with self.lock:
            active = bool(self.proc and self.proc.poll() is None)
        if not active:
            self.configure()
        config = self.settings.snapshot()
        self.logs.add("Running official tunnel-client diagnostics")
        result = self._run([self._tunnel(), "doctor", "--profile", config["profile"], "--profile-dir", str(self.profile_dir), "--explain"],
                           timeout=60, with_key=True)
        self.logs.add("Tunnel diagnostics passed", "ok")
        return {"ok": True, "output": result["stdout"][:16000]}

    def _start(self) -> None:
        with self.lock:
            if self.quit.is_set() or not self.wanted or self.proc and self.proc.poll() is None:
                return
            if self.proc or self.job:
                self._stop_owned()
            env = self._environment(with_key=True)
            self.configure()
            if self.quit.is_set() or not self.wanted:
                return
            config = self.settings.snapshot()
            self._forget_health()
            self.health_file = self.health_file.with_name("health-" + uuid.uuid4().hex + ".url")
            args = [self._tunnel(verify=False), "run", "--profile", config["profile"], "--profile-dir", str(self.profile_dir),
                    "--health.listen-addr", "127.0.0.1:0", "--health.url-file", str(self.health_file), "--log.format", "json"]
            handle = win32job.CreateJobObject(None, "Local\\Windows-MCP-Manager-" + uuid.uuid4().hex)
            info = win32job.QueryInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation)
            info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation, info)
            proc = None
            try:
                proc = subprocess.Popen(args, cwd=str(self.home), env=env, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
                                        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
                win32job.AssignProcessToJobObject(handle, int(proc._handle))
            except BaseException:
                if proc:
                    try:
                        root = psutil.Process(proc.pid)
                        for child in root.children(recursive=True):
                            try:
                                child.kill()
                            except psutil.NoSuchProcess:
                                pass
                        root.kill()
                        proc.wait(timeout=5)
                    except psutil.NoSuchProcess:
                        pass
                handle.Close()
                raise
            self.proc = proc
            self.job = handle
            self.started = time.time()
            self.state = "connecting"
            self.error = ""
            self.last_health = 0
            self.last_alive = time.monotonic()
            self.health_ok = False
            self.ready_since = None
            self.logs.add("Tunnel process started; waiting for readiness", "info")
            threading.Thread(target=self._drain, args=(proc,), daemon=True).start()

    def _drain(self, proc) -> None:
        import codecs
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        pending = ""
        try:
            while data := proc.stdout.read(8192):
                pending += decoder.decode(data)
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    if line.strip():
                        self.logs.add(line.strip(), "info", "tunnel")
                if len(pending) > 16000:
                    self.logs.add(pending[:16000], "info", "tunnel")
                    pending = ""
            if pending.strip():
                self.logs.add(pending.strip(), "info", "tunnel")
        except (OSError, ValueError):
            pass
        finally:
            proc.stdout.close()

    def start(self) -> dict:
        with self.lock:
            if self.quit.is_set():
                raise RuntimeError("The manager is closing")
            if self.proc and self.proc.poll() is None:
                return self.status()
            self.wanted = True
            self.next_retry = 0
            self.retries = 0
            try:
                self._start()
            except Exception as exc:
                self.wanted = False
                self.error = self.secrets.redact(str(exc))
                self.state = "error"
                raise
        return self.status()

    def stop(self) -> dict:
        with self.lock:
            self.wanted = False
            self._stop_owned()
            self.state = "stopped"
            self.health_ok = False
            self.error = ""
        self.logs.add("Manager-owned tunnel stopped")
        return {"state": "stopped"}

    def _forget_health(self):
        try:
            self.health_file.unlink(missing_ok=True)
        except PermissionError:
            self.logs.add("Previous health URL is locked. A new endpoint will be used.", "warn")

    def _stop_owned(self) -> None:
        proc = self.proc
        if self.job:
            try:
                win32job.TerminateJobObject(self.job, 0)
            except Exception as exc:
                self.logs.add(f"Closing tunnel job after termination error: {exc}", "warn")
            finally:
                self.job.Close()
                self.job = None
        if proc:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            self.proc = None
        self.health_ok = False
        self.ready_since = None
        self._forget_health()

    def restart(self) -> dict:
        self.stop()
        return self.start()

    def _supervise(self) -> None:
        while not self.quit.wait(1):
            with self.lock:
                if not self.wanted:
                    continue
                active = self.proc and self.proc.poll() is None
                if not active:
                    if self.proc:
                        code = self.proc.returncode
                        self._stop_owned()
                        self.error = f"Tunnel exited with code {code}"
                        self.logs.add(self.error, "warn")
                        self._schedule()
                    if not self.wanted or time.monotonic() < self.next_retry:
                        continue
                    if not self.settings.snapshot()["auto_reconnect"]:
                        self.wanted = False
                        self.state = "stopped"
                        continue
                    try:
                        self._start()
                    except Exception as exc:
                        self.error = self.secrets.redact(str(exc))
                        self.logs.add(self.error, "error")
                        self._schedule()
                    continue
                if time.monotonic() - self.last_health < 2:
                    continue
                self.last_health = time.monotonic()
                proc, url = self.proc, self.health_url()
            alive, ready, error = self.probe(url)
            with self.lock:
                if self.proc is not proc or not self.wanted or proc.poll() is not None:
                    continue
                now = time.monotonic()
                if alive:
                    self.last_alive = now
                self.health_ok = ready
                self.state = "running" if ready else "connecting"
                self.error = error
                self.ready_since = (self.ready_since or now) if ready else None
                if ready and now - self.ready_since >= 60:
                    self.retries = 0
                if now - self.last_alive > 120:
                    self.error = "Tunnel health listener stopped responding"
                    if self.settings.snapshot()["auto_reconnect"]:
                        self._stop_owned()
                        self._schedule()

    def _schedule(self):
        if not self.settings.snapshot()["auto_reconnect"]:
            self.wanted = False
            self.state = "stopped"
            return
        self.retries += 1
        self.next_retry = time.monotonic() + min(30, 2 ** min(self.retries - 1, 5))
        self.state = "reconnecting"

    def health_url(self) -> str:
        try:
            value = self.health_file.read_text(encoding="utf-8").strip().rstrip("/")
            if re.fullmatch(r"http://127[.]0[.]0[.]1:[1-9][0-9]{0,4}", value) and urllib.parse.urlparse(value).port:
                return value
        except (OSError, ValueError):
            pass
        return ""

    @staticmethod
    def probe(url):
        if not url:
            return False, False, ""
        def fetch(path):
            conn = http.client.HTTPConnection("127.0.0.1", urllib.parse.urlparse(url).port, timeout=0.8)
            try:
                conn.request("GET", path)
                reply = conn.getresponse()
                return reply.status, reply.read(32768)
            finally:
                conn.close()
        try:
            live, _ = fetch("/healthz")
            if live != 200:
                return False, False, ""
            status, body = fetch("/health/control-plane")
            if status == 404:
                return True, fetch("/readyz")[0] == 200, "Older tunnel client: control-plane polling unverified"
            if status != 200:
                return True, False, "Control-plane status unavailable"
            details = json.loads(body)["details"]
            if details.get("http_status") in (401, 403):
                return True, False, "Tunnel access denied. Check the saved credential and tunnel permissions."
            if not details.get("last_success") or details.get("consecutive_failures") != 0:
                return True, False, "Waiting for a successful control-plane poll"
            return True, fetch("/readyz")[0] == 200, ""
        except (OSError, ValueError, TypeError, KeyError, AttributeError, http.client.HTTPException):
            return False, False, "Waiting for the local tunnel health listener"

    def status(self) -> dict:
        with self.lock:
            active = bool(self.proc and self.proc.poll() is None)
            state = self.state if active or self.state != "running" else "stopped"
            return {"state": state, "pid": self.proc.pid if active else None, "ready": active and self.health_ok,
                    "uptime_seconds": round(time.time() - self.started) if active and self.started else 0,
                    "health_url": self.health_url() if active else "", "error": self.error,
                    "wanted": self.wanted, "retries": self.retries}

    def close(self) -> None:
        self.quit.set()
        with self.command_lock:
            for proc, handle in self.commands.values():
                try:
                    win32job.TerminateJobObject(handle, 0)
                except Exception:
                    pass
        self.stop()
