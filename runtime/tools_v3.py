from __future__ import annotations

import atexit
import base64
import ctypes
import fnmatch
import hashlib
import json
import os
import queue
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from collections import deque
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import psutil
import win32job
from win32com.shell import shell, shellcon
from win32com.server.policy import DesignatedWrapPolicy
from win32com.server.exception import COMException

VERSION = "1.1.1"
core: Any = None


def _limit(value: int, low: int, high: int) -> int:
    return max(low, min(int(value), high))


def _root_guard(path: Path) -> None:
    protected = [*core.ROOTS, Path(path.anchor)]
    if any(path == root or core.path_is_within(root, path) for root in protected):
        raise PermissionError("Refusing to replace or remove a filesystem root or an ancestor of an allowed root")


def _atomic_write(path: Path, data: bytes, overwrite: bool = True) -> None:
    fd, name = tempfile.mkstemp(prefix=".windows-mcp-", suffix=".tmp", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if path.is_file():
            shutil.copymode(path, temp)
        if overwrite:
            os.replace(temp, path)
        else:
            os.rename(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _skip_link(path: Path) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)
    except OSError:
        return True


def _walk(root: Path, excludes: list[str], max_entries: int, timeout: float):
    start = time.monotonic()
    count = 0
    for base, dirs, files in os.walk(root, followlinks=False):
        if time.monotonic() - start > timeout:
            raise TimeoutError("Directory scan reached its time limit; narrow the root or file pattern")
        folder = Path(base)
        dirs[:] = [name for name in dirs if not any(fnmatch.fnmatchcase(name.casefold(), x.casefold()) for x in excludes)
                   and not _skip_link(folder / name)]
        for name in [*dirs, *files]:
            if count >= max_entries:
                raise OverflowError("Directory scan reached its entry limit; narrow the root")
            count += 1
            item = folder / name
            if _skip_link(item):
                continue
            if any(fnmatch.fnmatchcase(name.casefold(), x.casefold()) for x in excludes):
                continue
            try:
                core.guard_path(str(item), must_exist=True)
            except (OSError, ValueError):
                continue
            yield item


class OutputBuffer:
    def __init__(self, limit: int):
        self.limit = limit
        self.parts: deque[bytes] = deque()
        self.start = 0
        self.end = 0
        self.lock = threading.Lock()

    def append(self, data: bytes) -> None:
        with self.lock:
            self.parts.append(data)
            self.end += len(data)
            while self.end - self.start > self.limit:
                excess = self.end - self.start - self.limit
                first = self.parts.popleft()
                if len(first) > excess:
                    self.parts.appendleft(first[excess:])
                    self.start += excess
                else:
                    self.start += len(first)

    def read(self, offset: int, limit: int) -> dict[str, Any]:
        with self.lock:
            if offset < 0 or offset > self.end:
                raise ValueError(f"Output offset must be between 0 and {self.end}")
            pos = max(offset, self.start)
            data = b"".join(self.parts)[pos - self.start:pos - self.start + limit]
            return {"text": data.decode("utf-8", "replace"), "offset": pos,
                    "next_offset": pos + len(data), "total_bytes": self.end,
                    "dropped_bytes": max(0, self.start - offset), "has_more": pos + len(data) < self.end}


class ManagedJob:
    def __init__(self, args: list[str], cwd: Path, timeout: int, env: dict[str, str] | None = None):
        self.id = uuid.uuid4().hex[:16]
        self.started = time.time()
        self.finished: float | None = None
        self.timeout = timeout
        self.cwd = str(cwd)
        self.exe = args[0]
        self.cancelled = False
        self.timed_out = False
        self.done = threading.Event()
        self.input_lock = threading.Lock()
        self.input_queue: queue.Queue[bytes | None] = queue.Queue(maxsize=16)
        self.stdin_closing = False
        self.stop_lock = threading.Lock()
        limit = _limit(core.CONFIG["max_job_output_bytes"], 65536, 16 * 1024 * 1024)
        self.stdout = OutputBuffer(limit)
        self.stderr = OutputBuffer(limit)
        self.handle: Any = None
        self.assigned = False
        proc_env = os.environ.copy()
        if env:
            proc_env.update(env)
        proc_env.pop("CONTROL_PLANE_API_KEY", None)
        proc_env["PYTHONIOENCODING"] = "utf-8"
        proc_env["PYTHONUNBUFFERED"] = "1"
        try:
            self.handle = win32job.CreateJobObject(None, f"Local\\Windows-MCP-{os.getpid()}-{self.id}")
            info = win32job.QueryInformationJobObject(self.handle, win32job.JobObjectExtendedLimitInformation)
            info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(self.handle, win32job.JobObjectExtendedLimitInformation, info)
            self.proc = subprocess.Popen(args, cwd=str(cwd), env=proc_env, stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                                         creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
            try:
                win32job.AssignProcessToJobObject(self.handle, int(self.proc._handle))
                self.assigned = True
            except Exception:
                if self.proc.poll() is None:
                    raise
        except BaseException:
            if hasattr(self, "proc"):
                self._kill_tree()
                self.proc.wait(timeout=5)
                for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                    if stream:
                        stream.close()
            if self.handle:
                self.handle.Close()
                self.handle = None
            raise
        self.readers = []
        for stream, buffer in ((self.proc.stdout, self.stdout), (self.proc.stderr, self.stderr)):
            thread = threading.Thread(target=self._drain, args=(stream, buffer), daemon=True)
            thread.start()
            self.readers.append(thread)
        threading.Thread(target=self._feed, daemon=True).start()
        threading.Thread(target=self._watch, daemon=True).start()

    @staticmethod
    def _drain(stream: Any, buffer: OutputBuffer) -> None:
        try:
            while data := stream.read(8192):
                buffer.append(data)
        except (OSError, ValueError):
            pass
        finally:
            stream.close()

    def _kill_tree(self) -> None:
        if self.handle and self.assigned:
            try:
                win32job.TerminateJobObject(self.handle, 1)
                return
            except Exception:
                pass
        try:
            root = psutil.Process(self.proc.pid)
            procs = root.children(recursive=True)
            for child in reversed(procs):
                try:
                    child.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            root.kill()
        except psutil.NoSuchProcess:
            pass

    def _feed(self) -> None:
        try:
            while self.proc.poll() is None:
                try:
                    data = self.input_queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                if data is None:
                    self.proc.stdin.close()
                    return
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
        except (OSError, ValueError):
            pass

    def _watch(self) -> None:
        try:
            try:
                self.proc.wait(timeout=self.timeout)
            except subprocess.TimeoutExpired:
                self.timed_out = True
                self._kill_tree()
                self.proc.wait(timeout=5)
        finally:
            with self.stop_lock:
                if self.handle:
                    self.handle.Close()
                    self.handle = None
            with self.input_lock:
                if self.proc.stdin and not self.proc.stdin.closed:
                    self.proc.stdin.close()
            for reader in self.readers:
                reader.join(timeout=3)
            self.finished = time.time()
            self.done.set()

    def stop(self) -> None:
        with self.stop_lock:
            if not self.done.is_set():
                self.cancelled = True
                self._kill_tree()

    def summary(self) -> dict[str, Any]:
        return {"job_id": self.id, "pid": self.proc.pid, "executable": self.exe, "cwd": self.cwd,
                "status": "running" if not self.done.is_set() else "timed_out" if self.timed_out else "cancelled" if self.cancelled else "completed",
                "exit_code": self.proc.poll(), "started_unix": self.started, "finished_unix": self.finished,
                "elapsed_seconds": round((self.finished or time.time()) - self.started, 3),
                "timeout_seconds": self.timeout, "timed_out": self.timed_out,
                "stdout_bytes": self.stdout.end, "stderr_bytes": self.stderr.end}


JOBS: dict[str, ManagedJob] = {}
JOB_LOCK = threading.RLock()


def _prune_jobs() -> None:
    now = time.time()
    for key, job in list(JOBS.items()):
        if job.done.is_set() and now - (job.finished or now) > int(core.CONFIG["job_retention_seconds"]):
            del JOBS[key]
    cap = _limit(core.CONFIG["max_job_history"], 8, 256)
    completed = sorted((j for j in JOBS.values() if j.done.is_set()), key=lambda j: j.started)
    while len(JOBS) >= cap and completed:
        JOBS.pop(completed.pop(0).id, None)


def _get_job(job_id: str) -> ManagedJob:
    with JOB_LOCK:
        if job_id not in JOBS:
            raise KeyError("Unknown or expired job_id; use list_jobs")
        return JOBS[job_id]


def _ps_args(command: str) -> list[str]:
    setup = "$ProgressPreference = 'SilentlyContinue'; $utf8 = New-Object System.Text.UTF8Encoding($false); [Console]::InputEncoding = $utf8; [Console]::OutputEncoding = $utf8; $OutputEncoding = $utf8; "
    encoded = base64.b64encode((setup + "\n" + command).encode("utf-16-le")).decode("ascii")
    return ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded]


def _spawn(args: list[str], cwd: str, timeout: int, env: dict[str, str] | None = None) -> ManagedJob:
    if not core.CONFIG.get("shell_enabled", True):
        raise PermissionError("Command execution is disabled in config.json")
    if not args or not args[0].strip():
        raise ValueError("An executable is required")
    folder = core.guard_path(cwd or str(core.ROOTS[0]), must_exist=True)
    if not folder.is_dir():
        raise NotADirectoryError(str(folder))
    with JOB_LOCK:
        _prune_jobs()
        if sum(not job.done.is_set() for job in JOBS.values()) >= _limit(core.CONFIG["max_active_jobs"], 1, 32):
            raise RuntimeError("Active job limit reached; wait for a job or cancel one")
        if len(JOBS) >= _limit(core.CONFIG["max_job_history"], 8, 256):
            raise RuntimeError("Job history is full; forget a completed job")
        job = ManagedJob(args, folder, _limit(timeout, 1, int(core.CONFIG["max_job_seconds"])), env)
        JOBS[job.id] = job
        return job


def start_job(command: str = "", shell: str = "powershell", executable: str = "", arguments: list[str] | None = None,
              cwd: str = "", timeout_seconds: int = 3600, env: dict[str, str] | None = None) -> dict[str, Any]:
    if executable:
        if command:
            raise ValueError("Use either executable/arguments or command/shell")
        args = [executable, *(arguments or [])]
    elif command:
        if arguments:
            raise ValueError("arguments requires executable")
        if shell == "powershell":
            args = _ps_args(command)
        elif shell == "cmd":
            args = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command]
        else:
            raise ValueError("shell must be powershell or cmd")
    else:
        raise ValueError("Provide command or executable")
    return _spawn(args, cwd, timeout_seconds, env).summary()


def get_job(job_id: str, stdout_offset: int = 0, stderr_offset: int = 0, max_bytes: int = 65536,
            wait_seconds: float = 0) -> dict[str, Any]:
    job = _get_job(job_id)
    job.done.wait(max(0, min(float(wait_seconds), 10)))
    cap = _limit(max_bytes, 1, int(core.CONFIG["max_transfer_bytes"]))
    return {**job.summary(), "stdout": job.stdout.read(int(stdout_offset), cap),
            "stderr": job.stderr.read(int(stderr_offset), cap)}


def list_jobs() -> dict[str, Any]:
    with JOB_LOCK:
        _prune_jobs()
        return {"jobs": [job.summary() for job in JOBS.values()], "count": len(JOBS)}


def write_job_input(job_id: str, text: str = "", close_stdin: bool = False) -> dict[str, Any]:
    job = _get_job(job_id)
    data = text.encode("utf-8")
    if len(data) > 4096:
        raise ValueError("Send at most 4096 UTF-8 bytes per input call")
    with job.input_lock:
        if job.proc.poll() is not None or not job.proc.stdin or job.proc.stdin.closed or job.stdin_closing:
            raise RuntimeError("Job stdin is closed or the job has exited")
        needed = int(bool(data)) + int(close_stdin)
        if job.input_queue.qsize() + needed > job.input_queue.maxsize:
            raise RuntimeError("Job input queue is full; wait before sending more data")
        if data:
            job.input_queue.put_nowait(data)
        if close_stdin:
            job.stdin_closing = True
            job.input_queue.put_nowait(None)
    return {"job_id": job_id, "bytes_queued": len(data), "stdin_close_queued": close_stdin}


def cancel_job(job_id: str) -> dict[str, Any]:
    job = _get_job(job_id)
    job.stop()
    job.done.wait(5)
    return job.summary()


def forget_job(job_id: str) -> dict[str, Any]:
    with JOB_LOCK:
        job = _get_job(job_id)
        if not job.done.is_set():
            raise RuntimeError("Cancel or finish the job before forgetting it")
        del JOBS[job_id]
    return {"forgotten": job_id}


def run_command(executable: str, arguments: list[str] | None = None, cwd: str = "", timeout_seconds: int = 30,
                env: dict[str, str] | None = None) -> dict[str, Any]:
    job = _spawn([executable, *(arguments or [])], cwd, _limit(timeout_seconds, 1, int(core.CONFIG["shell_timeout_seconds"])), env)
    try:
        job.done.wait(job.timeout + 12)
        if not job.done.is_set():
            job.stop()
            job.done.wait(5)
        cap = _limit(core.CONFIG.get("max_output_chars", 120000), 1024, 2_000_000)
        out = job.stdout.read(0, cap)
        err = job.stderr.read(0, cap)
        return {"cwd": job.cwd, "exit_code": job.proc.poll(), "stdout": out["text"], "stderr": err["text"],
                "truncated": bool(out["dropped_bytes"] or err["dropped_bytes"] or out["has_more"] or err["has_more"]),
                "timed_out": job.timed_out, "elapsed_seconds": job.summary()["elapsed_seconds"]}
    finally:
        with JOB_LOCK:
            if job.done.is_set():
                JOBS.pop(job.id, None)


def shutdown_jobs() -> None:
    with JOB_LOCK:
        active = [job for job in JOBS.values() if not job.done.is_set()]
    for job in active:
        job.stop()
    for job in active:
        job.done.wait(3)


atexit.register(shutdown_jobs)


def create_directory(path: str, parents: bool = True) -> dict[str, Any]:
    folder = core.guard_path(path)
    existed = folder.exists()
    folder.mkdir(parents=parents, exist_ok=True)
    return {"path": str(folder), "created": not existed}


def find_files(root: str, pattern: str = "*", kind: str = "any", max_results: int = 200,
               exclude_dirs: list[str] | None = None, max_entries: int = 100000) -> dict[str, Any]:
    base = core.guard_path(root, must_exist=True)
    if not base.is_dir():
        raise NotADirectoryError(str(base))
    if kind not in {"any", "file", "directory"}:
        raise ValueError("kind must be any, file, or directory")
    excludes = exclude_dirs if exclude_dirs is not None else [".git", ".venv", "node_modules", "__pycache__"]
    rows = []
    reason = None
    cap = _limit(max_results, 1, 5000)
    try:
        for item in _walk(base, excludes, _limit(max_entries, 1, 1000000), float(core.CONFIG["search_timeout_seconds"])):
            rel = item.relative_to(base).as_posix()
            if not (fnmatch.fnmatchcase(item.name.casefold(), pattern.casefold()) or fnmatch.fnmatchcase(rel.casefold(), pattern.casefold())):
                continue
            is_dir = item.is_dir()
            if kind == "file" and is_dir or kind == "directory" and not is_dir:
                continue
            info = item.stat()
            rows.append({"path": str(item), "relative_path": rel, "type": "directory" if is_dir else "file",
                         "size_bytes": info.st_size if not is_dir else None, "modified_unix": info.st_mtime})
            if len(rows) >= cap:
                reason = "max_results"
                break
    except (TimeoutError, OverflowError) as exc:
        reason = str(exc)
    return {"root": str(base), "pattern": pattern, "entries": rows, "count": len(rows), "truncated": reason is not None, "stop_reason": reason}


def copy_path(source: str, destination: str, overwrite: bool = False) -> dict[str, Any]:
    src = core.guard_path(source, must_exist=True)
    dst = core.guard_path(destination)
    if src == dst or src.is_dir() and core.path_is_within(dst, src):
        raise ValueError("Destination must differ from source and cannot be inside the source directory")
    _root_guard(dst)
    if dst.exists() and (not overwrite or src.is_dir() or dst.is_dir()):
        raise FileExistsError("Destination exists; directory copies require a new destination")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        for folder, dirs, files in os.walk(src, followlinks=False):
            for name in [*dirs, *files]:
                child = Path(folder) / name
                if _skip_link(child):
                    raise ValueError(f"Directory copy refuses reparse points: {child}")
                core.guard_path(str(child), must_exist=True)
        temp = Path(tempfile.mkdtemp(prefix=".windows-mcp-copy-", dir=dst.parent))
        try:
            shutil.copytree(src, temp, dirs_exist_ok=True)
            os.rename(temp, dst)
        finally:
            if temp.exists():
                shutil.rmtree(temp)
    else:
        fd, name = tempfile.mkstemp(prefix=".windows-mcp-copy-", dir=dst.parent)
        os.close(fd)
        temp = Path(name)
        try:
            shutil.copy2(src, temp)
            if overwrite:
                os.replace(temp, dst)
            else:
                os.rename(temp, dst)
        finally:
            temp.unlink(missing_ok=True)
    return {"source": str(src), "destination": str(dst), "type": "directory" if src.is_dir() else "file"}


def read_file_chunk(path: str, offset: int = 0, length: int = 262144) -> dict[str, Any]:
    file = core.guard_path(path, must_exist=True)
    pos = int(offset)
    if pos < 0:
        raise ValueError("offset cannot be negative")
    cap = _limit(length, 1, int(core.CONFIG["max_transfer_bytes"]))
    with file.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if pos > size:
            raise ValueError("offset is beyond the end of the file")
        stream.seek(pos)
        data = stream.read(cap)
    return {"path": str(file), "offset": pos, "bytes_read": len(data), "next_offset": pos + len(data),
            "total_bytes": size, "eof": pos + len(data) >= size, "encoding": "base64",
            "data": base64.b64encode(data).decode("ascii"), "chunk_sha256": hashlib.sha256(data).hexdigest()}


def write_file_chunk(path: str, data: str, offset: int = 0, overwrite: bool = False,
                     expected_size: int | None = None, truncate: bool = False) -> dict[str, Any]:
    file = core.guard_path(path)
    cap = int(core.CONFIG["max_transfer_bytes"])
    if len(data) > (cap + 2) // 3 * 4:
        raise ValueError("Base64 data exceeds max_transfer_bytes")
    raw = base64.b64decode(data, validate=True)
    if len(raw) > cap:
        raise ValueError("Chunk exceeds max_transfer_bytes")
    pos = int(offset)
    if pos < 0:
        raise ValueError("offset cannot be negative")
    file.parent.mkdir(parents=True, exist_ok=True)
    exists = file.exists()
    mode = "r+b" if exists else "x+b"
    with file.open(mode) as stream:
        size = os.fstat(stream.fileno()).st_size
        if expected_size is not None and size != int(expected_size):
            raise ValueError(f"File size changed: expected {expected_size}, found {size}")
        if pos > size:
            raise ValueError("offset cannot leave a gap; upload chunks in order")
        if (pos < size or truncate and pos + len(raw) < size) and not overwrite:
            raise FileExistsError("Set overwrite=true to replace existing bytes or truncate")
        stream.seek(pos)
        stream.write(raw)
        if truncate:
            stream.truncate()
        stream.flush()
        os.fsync(stream.fileno())
        size = os.fstat(stream.fileno()).st_size
    return {"path": str(file), "offset": pos, "bytes_written": len(raw), "next_offset": pos + len(raw),
            "total_bytes": size, "chunk_sha256": hashlib.sha256(raw).hexdigest()}


def edit_file(path: str, edits: list[dict[str, Any]], expected_sha256: str = "", dry_run: bool = False,
              encoding: str = "utf-8") -> dict[str, Any]:
    file = core.guard_path(path, must_exist=True)
    if not edits or len(edits) > 100:
        raise ValueError("Provide between 1 and 100 exact edits")
    if file.stat().st_size > int(core.CONFIG["max_file_bytes"]):
        raise ValueError("File exceeds max_file_bytes; use binary chunks for large files")
    raw = file.read_bytes()
    if len(raw) > int(core.CONFIG["max_file_bytes"]):
        raise ValueError("File grew past max_file_bytes")
    before = hashlib.sha256(raw).hexdigest()
    if expected_sha256 and expected_sha256.casefold() != before:
        raise ValueError("File changed since it was read; read it again before editing")
    text = raw.decode(encoding, "strict")
    results = []
    for i, edit in enumerate(edits):
        old, new = edit.get("old_text"), edit.get("new_text")
        if not isinstance(old, str) or not old or not isinstance(new, str):
            raise ValueError(f"Edit {i} requires non-empty old_text and string new_text")
        count = text.count(old)
        expected = int(edit.get("expected_count", 1))
        if count != expected or expected < 1:
            raise ValueError(f"Edit {i}: expected {expected} occurrence(s), found {count}; nothing was written")
        text = text.replace(old, new)
        results.append({"index": i, "replacements": count})
    data = text.encode(encoding)
    if not dry_run:
        if hashlib.sha256(file.read_bytes()).hexdigest() != before:
            raise ValueError("File changed while preparing the edit; nothing was written")
        _atomic_write(file, data)
    return {"path": str(file), "dry_run": dry_run, "edits": results, "before_sha256": before,
            "after_sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data), "changed": data != raw}


def tail_file(path: str, lines: int = 100, max_bytes: int = 262144, encoding: str = "utf-8") -> dict[str, Any]:
    file = core.guard_path(path, must_exist=True)
    cap = _limit(max_bytes, 1024, int(core.CONFIG["max_transfer_bytes"]))
    with file.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        offset = max(0, size - cap)
        stream.seek(offset)
        data = stream.read(cap)
    if offset and b"\n" in data:
        data = data.split(b"\n", 1)[1]
    selected = data.decode(encoding, "replace").splitlines()[-_limit(lines, 1, 10000):]
    text, trunc = core.clamp_text("\n".join(selected))
    return {"path": str(file), "text": text, "lines": len(selected), "total_bytes": size,
            "read_offset": offset, "byte_limit_reached": offset > 0, "truncated": trunc}


def _zip_target(base: Path, name: str) -> Path:
    clean = name.replace("\\", "/")
    posix = PurePosixPath(clean)
    win = PureWindowsPath(clean)
    if not clean or "\x00" in clean or win.drive or win.root or posix.is_absolute() or ".." in posix.parts:
        raise ValueError(f"Unsafe ZIP entry: {name!r}")
    devices = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    if any(":" in part or part.rstrip(" .") != part or part.split(".")[0].upper() in devices for part in posix.parts):
        raise ValueError(f"Unsupported Windows ZIP entry: {name!r}")
    target = core.guard_path(str(base.joinpath(*posix.parts)))
    if target == base or not core.path_is_within(target, base):
        raise ValueError(f"ZIP entry escapes its destination: {name!r}")
    return target


def create_archive(source: str, destination: str, overwrite: bool = False,
                   exclude_dirs: list[str] | None = None) -> dict[str, Any]:
    src = core.guard_path(source, must_exist=True)
    dst = core.guard_path(destination)
    _root_guard(dst)
    if src == dst or src.is_dir() and core.path_is_within(dst, src):
        raise ValueError("ZIP destination cannot be the source or inside its source directory")
    if dst.exists() and not overwrite:
        raise FileExistsError(str(dst))
    cap = int(core.CONFIG["max_archive_bytes"])
    entries = int(core.CONFIG["max_archive_entries"])
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".windows-mcp-zip-", dir=dst.parent)
    os.close(fd)
    temp = Path(name)
    count, total = 0, 0
    try:
        with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            items = _walk(src, exclude_dirs or [], entries, 60) if src.is_dir() else [src]
            for item in items:
                total += item.stat().st_size if item.is_file() else 0
                count += 1
                if total > cap or count > entries:
                    raise ValueError("Archive exceeds configured size or entry limit")
                archive.write(item, (Path(src.name) / item.relative_to(src)).as_posix() if src.is_dir() else src.name)
        if overwrite:
            os.replace(temp, dst)
        else:
            os.rename(temp, dst)
    finally:
        temp.unlink(missing_ok=True)
    return {"path": str(dst), "entries": count, "source_bytes": total, "archive_bytes": dst.stat().st_size}


def extract_archive(path: str, destination: str) -> dict[str, Any]:
    src = core.guard_path(path, must_exist=True)
    dst = core.guard_path(destination)
    _root_guard(dst)
    if dst.exists():
        raise FileExistsError("Extract into a new destination directory")
    cap = int(core.CONFIG["max_archive_bytes"])
    limit = int(core.CONFIG["max_archive_entries"])
    dst.parent.mkdir(parents=True, exist_ok=True)
    temp = Path(tempfile.mkdtemp(prefix=".windows-mcp-extract-", dir=dst.parent))
    total = 0
    try:
        with zipfile.ZipFile(src) as archive:
            infos = archive.infolist()
            if len(infos) > limit or sum(info.file_size for info in infos) > cap:
                raise ValueError("ZIP exceeds configured entry or decompressed size limit")
            targets = []
            seen: set[str] = set()
            for info in infos:
                target = _zip_target(temp, info.filename)
                key = str(target).casefold()
                if key in seen or stat.S_ISLNK(info.external_attr >> 16):
                    raise ValueError("ZIP contains duplicate paths or symbolic links")
                seen.add(key)
                targets.append((info, target))
            for info, target in targets:
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as reader, target.open("xb") as writer:
                    while chunk := reader.read(1024 * 1024):
                        total += len(chunk)
                        if total > cap:
                            raise ValueError("Decompressed data exceeds max_archive_bytes")
                        writer.write(chunk)
        os.rename(temp, dst)
    finally:
        if temp.exists():
            shutil.rmtree(temp)
    return {"path": str(src), "destination": str(dst), "entries": len(infos), "extracted_bytes": total}


class RecycleSink(DesignatedWrapPolicy):
    _com_interfaces_ = [shell.IID_IFileOperationProgressSink]
    _public_methods_ = ["StartOperations", "FinishOperations", "PreRenameItem", "PostRenameItem", "PreMoveItem",
                        "PostMoveItem", "PreCopyItem", "PostCopyItem", "PreDeleteItem", "PostDeleteItem",
                        "PreNewItem", "PostNewItem", "UpdateProgress", "ResetTimer", "PauseTimer", "ResumeTimer"]

    def __init__(self):
        self._wrap_(self)
        self.blocked = False
        self.path: str | None = None

    def _ok(self, *args):
        return 0

    StartOperations = FinishOperations = PreRenameItem = PostRenameItem = _ok
    PreMoveItem = PostMoveItem = PreCopyItem = PostCopyItem = _ok
    PreNewItem = PostNewItem = UpdateProgress = ResetTimer = PauseTimer = ResumeTimer = _ok

    def PreDeleteItem(self, flags, item):
        if not flags & shellcon.TSF_DELETE_RECYCLE_IF_POSSIBLE:
            self.blocked = True
            raise COMException(desc="Recycle Bin is unavailable; permanent deletion was refused", scode=-2147467260)
        return 0

    def PostDeleteItem(self, flags, item, hr_delete, newly_created):
        if newly_created:
            self.path = newly_created.GetDisplayName(shellcon.SIGDN_FILESYSPATH)
        return 0


def recycle_path(path: str) -> dict[str, Any]:
    file = core.guard_path(path, must_exist=True)
    _root_guard(file)
    core.pythoncom.CoInitialize()
    operation = item = callback = None
    sink = RecycleSink()
    try:
        operation = core.pythoncom.CoCreateInstance(shell.CLSID_FileOperation, None, core.pythoncom.CLSCTX_ALL, shell.IID_IFileOperation)
        operation.SetOperationFlags(0x00080000 | 0x00100000 | 0x20000000 | 0x40 | 0x10 | 0x400 | 0x04)
        item = shell.SHCreateItemFromParsingName(str(file), None, shell.IID_IShellItem)
        callback = core.pythoncom.WrapObject(sink, shell.IID_IFileOperationProgressSink)
        operation.DeleteItem(item, callback)
        try:
            result = operation.PerformOperations()
        except Exception:
            if sink.blocked:
                raise OSError("Recycle Bin is unavailable for this path; permanent deletion was refused") from None
            raise
        if sink.blocked:
            raise OSError("Recycle Bin is unavailable for this path; permanent deletion was refused")
        if result or operation.GetAnyOperationsAborted() or file.exists() or not sink.path:
            raise OSError("Recycle Bin operation failed or was cancelled")
    finally:
        operation = item = callback = None
        core.pythoncom.CoUninitialize()
    return {"recycled": str(file), "recycle_bin_path": sink.path, "exists": file.exists()}


def get_network_adapters() -> dict[str, Any]:
    counters = psutil.net_io_counters(pernic=True)
    statuses = psutil.net_if_stats()
    rows = []
    for name, addrs in psutil.net_if_addrs().items():
        status = statuses.get(name)
        count = counters.get(name)
        rows.append({"name": name, "is_up": status.isup if status else None,
                     "speed_mbps": status.speed if status else None, "mtu": status.mtu if status else None,
                     "addresses": [{"family": str(addr.family), "address": addr.address, "netmask": addr.netmask,
                                    "broadcast": addr.broadcast} for addr in addrs],
                     "io": count._asdict() if count else None})
    return {"adapters": rows, "count": len(rows)}


def list_network_connections(pid: int = 0, port: int = 0, status: str = "", max_entries: int = 300) -> dict[str, Any]:
    if not 0 <= int(port) <= 65535 or int(pid) < 0:
        raise ValueError("Invalid port or PID")
    rows = []
    cap = _limit(max_entries, 1, 5000)
    source = psutil.Process(int(pid)).net_connections(kind="inet") if pid else psutil.net_connections(kind="inet")
    names: dict[int, str | None] = {}
    truncated = False
    for conn in source:
        if port and (not conn.laddr or conn.laddr.port != int(port)) and (not conn.raddr or conn.raddr.port != int(port)):
            continue
        if status and conn.status.casefold() != status.casefold():
            continue
        owner = int(pid) if pid else getattr(conn, "pid", None)
        if owner and owner not in names:
            try:
                names[owner] = psutil.Process(owner).name()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                names[owner] = None
        if len(rows) >= cap:
            truncated = True
            break
        rows.append({"pid": owner, "process_name": names.get(owner), "family": str(conn.family),
                     "type": str(conn.type), "local": list(conn.laddr) if conn.laddr else None,
                     "remote": list(conn.raddr) if conn.raddr else None, "status": conn.status})
    return {"connections": rows, "count": len(rows), "truncated": truncated}


def test_tcp_connection(host: str, port: int, timeout_seconds: float = 3) -> dict[str, Any]:
    if not host.strip() or not 1 <= int(port) <= 65535:
        raise ValueError("Provide a host and port from 1 to 65535")
    start = time.monotonic()
    try:
        with socket.create_connection((host.strip(), int(port)), timeout=max(0.1, min(float(timeout_seconds), 10))) as conn:
            return {"host": host, "port": port, "connected": True, "remote": list(conn.getpeername()),
                    "elapsed_ms": round((time.monotonic() - start) * 1000, 2)}
    except OSError as exc:
        return {"host": host, "port": port, "connected": False, "error": str(exc),
                "elapsed_ms": round((time.monotonic() - start) * 1000, 2)}


def _ps_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _ps_json(command: str, timeout: int = 20) -> Any:
    result = run_command(_ps_args(command)[0], _ps_args(command)[1:], timeout_seconds=timeout)
    if result["timed_out"] or result["exit_code"] != 0:
        raise RuntimeError(result["stderr"] or "PowerShell operation failed or timed out")
    if not result["stdout"].strip():
        return []
    if result["truncated"]:
        raise ValueError("Diagnostic output exceeded the limit; narrow the filter")
    return json.loads(result["stdout"].lstrip("\ufeff"))


def get_event_logs(log_name: str = "Application", levels: list[int] | None = None,
                   provider: str = "", hours: int = 24, max_entries: int = 50) -> dict[str, Any]:
    if log_name not in {"Application", "System", "Security", "Setup"}:
        raise ValueError("log_name must be Application, System, Security, or Setup")
    vals = levels if levels is not None else [1, 2, 3]
    if not vals or any(int(level) not in range(1, 6) for level in vals):
        raise ValueError("levels must contain Windows event levels from 1 through 5")
    filt = "@{LogName=" + _ps_quote(log_name) + ";StartTime=(Get-Date).AddHours(-" + str(_limit(hours, 1, 720)) + ");Level=@(" + ",".join(str(int(x)) for x in vals) + ")"
    if provider:
        filt += ";ProviderName=" + _ps_quote(provider)
    filt += "}"
    cmd = "$ErrorActionPreference='Stop'; try { $items=@(Get-WinEvent -FilterHashtable " + filt + " -MaxEvents " + str(_limit(max_entries, 1, 300)) + " -ErrorAction Stop); $rows=@($items | ForEach-Object { [pscustomobject]@{time=$_.TimeCreated.ToString('o');id=$_.Id;level=$_.LevelDisplayName;provider=$_.ProviderName;message=$_.Message;record_id=$_.RecordId} }); ConvertTo-Json -InputObject $rows -Depth 4 -Compress } catch { if ($_.FullyQualifiedErrorId -like 'NoMatchingEventsFound*') { '[]' } else { [Console]::Error.WriteLine($_.Exception.Message); exit 1 } }"
    events = _ps_json(cmd)
    return {"log_name": log_name, "events": events, "count": len(events)}


def control_service(name: str, action: str) -> dict[str, Any]:
    if not name.strip() or any(ch in name for ch in "*?[]"):
        raise ValueError("Provide one exact service name without wildcards")
    verbs = {"start": "Start-Service", "stop": "Stop-Service", "restart": "Restart-Service"}
    if action not in verbs:
        raise ValueError("action must be start, stop, or restart")
    quoted = _ps_quote(name)
    return _ps_json("$ErrorActionPreference='Stop'; " + verbs[action] + " -Name " + quoted + "; Get-Service -Name " + quoted + " | Select-Object Name,DisplayName,@{n='Status';e={$_.Status.ToString()}} | ConvertTo-Json -Compress")


def _git(repo: str, args: list[str]) -> str:
    folder = core.guard_path(repo, must_exist=True)
    if not folder.is_dir():
        raise NotADirectoryError(str(folder))
    result = run_command("git.exe", ["--no-optional-locks", "--literal-pathspecs", "-C", str(folder), *args],
                         cwd=str(folder), timeout_seconds=15, env={"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"})
    if result["exit_code"] or result["timed_out"]:
        raise RuntimeError(result["stderr"] or "Git command failed or timed out")
    if result["truncated"]:
        raise ValueError("Git output exceeds the limit; narrow the path filter")
    return result["stdout"]


def git_status(repo: str) -> dict[str, Any]:
    top = _git(repo, ["rev-parse", "--show-toplevel"]).strip()
    core.guard_path(top, must_exist=True)
    branch = _git(top, ["status", "--porcelain=v1", "--branch", "-z", "--untracked-files=normal"])
    tokens = branch.split("\x00")
    rows = []
    head = tokens.pop(0) if tokens and tokens[0].startswith("##") else ""
    i = 0
    while i < len(tokens):
        item = tokens[i]
        i += 1
        if not item:
            continue
        row: dict[str, Any] = {"index_status": item[0], "worktree_status": item[1], "path": item[3:]}
        if "R" in item[:2] or "C" in item[:2]:
            if i < len(tokens):
                row["original_path"] = tokens[i]
                i += 1
        rows.append(row)
    return {"repo": top, "branch": head.removeprefix("## "), "clean": not rows, "changes": rows, "count": len(rows)}


def git_diff(repo: str, paths: list[str] | None = None, staged: bool = False, stat_only: bool = False) -> dict[str, Any]:
    top = _git(repo, ["rev-parse", "--show-toplevel"]).strip()
    root = core.guard_path(top, must_exist=True)
    clean = []
    for raw in paths or []:
        file = core.guard_path(str(root / raw))
        if not core.path_is_within(file, root):
            raise ValueError("Diff paths must remain inside the repository")
        clean.append(str(file.relative_to(root)))
    args = ["-c", "core.quotepath=false", "diff", "--no-ext-diff", "--no-textconv", "--no-color"]
    if staged:
        args.append("--cached")
    if stat_only:
        args.append("--stat")
    return {"repo": str(root), "staged": staged, "diff": _git(str(root), [*args, "--", *clean])}


def git_log(repo: str, max_entries: int = 20) -> dict[str, Any]:
    text = _git(repo, ["log", "-n", str(_limit(max_entries, 1, 200)), "--format=%H%x00%an%x00%aI%x00%s%x00", "--no-show-signature"])
    parts = text.split("\x00")
    rows = [{"hash": parts[i].strip(), "author": parts[i + 1], "date": parts[i + 2], "subject": parts[i + 3]}
            for i in range(0, len(parts) - 3, 4)]
    return {"repo": repo, "commits": rows, "count": len(rows)}


def wait_for_window(title: str = "", process: str = "", timeout_seconds: float = 10,
                    visible_only: bool = True) -> dict[str, Any]:
    if not title.strip() and not process.strip():
        raise ValueError("Provide a title or process filter")
    start = time.monotonic()
    deadline = start + max(0, min(float(timeout_seconds), 30))
    while True:
        rows = core.list_windows(title_filter=title, process_filter=process, visible_only=visible_only, max_entries=50)
        if rows or time.monotonic() >= deadline:
            return {"found": bool(rows), "windows": rows, "elapsed_seconds": round(time.monotonic() - start, 3)}
        time.sleep(0.2)


def wait_for_ui_element(hwnd: int = 0, name: str = "", control_type: str = "", automation_id: str = "",
                        timeout_seconds: float = 10, state: str = "exists") -> dict[str, Any]:
    if state not in {"exists", "visible", "enabled", "absent"}:
        raise ValueError("state must be exists, visible, enabled, or absent")
    if not any([name.strip(), control_type.strip(), automation_id.strip()]):
        raise ValueError("Provide a UI selector")
    start = time.monotonic()
    deadline = start + max(0, min(float(timeout_seconds), 20))
    last_error = None
    core.pythoncom.CoInitialize()
    try:
        while True:
            try:
                handle, root = core._uia_root(hwnd)
                matches = core._find_uia_matches(root, name, control_type, automation_id, 50)
                rows = [core._uia_row(wrapper, 0) for wrapper in matches]
                ready = not rows if state == "absent" else any(row.get(state, True) for row in rows)
                last_error = None
                if ready:
                    return {"ready": True, "state": state, "hwnd": handle, "matches": rows,
                            "elapsed_seconds": round(time.monotonic() - start, 3)}
            except Exception as exc:
                last_error = str(exc)
            if time.monotonic() >= deadline:
                return {"ready": False, "state": state, "hwnd": hwnd, "matches": [], "last_error": last_error,
                        "elapsed_seconds": round(time.monotonic() - start, 3)}
            time.sleep(0.25)
    finally:
        core.pythoncom.CoUninitialize()


def get_ui_at_point(x: int, y: int) -> dict[str, Any]:
    core._ui_guard()
    core.pythoncom.CoInitialize()
    try:
        wrapper = core.Desktop(backend="uia").from_point(int(x), int(y))
        return {"x": int(x), "y": int(y), "element": core._uia_row(wrapper, 0)}
    finally:
        core.pythoncom.CoUninitialize()


def get_desktop_state(include_screenshot: bool = True, include_ui: bool = True, max_elements: int = 100) -> list[Any]:
    foreground = core._foreground_hwnd()
    data: dict[str, Any] = {"foreground_hwnd": foreground, "windows": core.list_windows(max_entries=100),
                            "monitors": core.list_monitors(), "cursor": core.get_cursor_position()}
    if include_ui and foreground:
        try:
            data["ui"] = core.inspect_window_ui(hwnd=foreground, max_depth=4, max_elements=_limit(max_elements, 1, 500))
        except Exception as exc:
            data["ui_error"] = str(exc)
    result: list[Any] = [data]
    if include_screenshot and core.CONFIG.get("screenshots_enabled", True):
        shot = core.take_screenshot(image_format="jpeg", jpeg_quality=85, max_width=1920)
        data["screenshot"] = shot[0]
        result.extend(shot[1:])
    return result


def open_path(path: str) -> dict[str, Any]:
    core._desktop_control_guard()
    file = core.guard_path(path, must_exist=True)
    os.startfile(str(file))
    return {"opened": str(file)}


STARTED = time.time()
TOOL_NAMES: list[str] = []


def get_server_status() -> dict[str, Any]:
    import importlib.metadata
    dependencies = {}
    for package in ("mcp", "psutil", "Pillow", "pywinauto", "pywin32", "av"):
        try:
            dependencies[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            dependencies[package] = "missing"
    with JOB_LOCK:
        active_jobs = sum(not job.done.is_set() for job in JOBS.values())
    return {"version": VERSION, "pid": os.getpid(), "uptime_seconds": round(time.time() - STARTED, 1),
            "python": core.platform.python_version(), "is_admin": bool(ctypes.windll.shell32.IsUserAnAdmin()),
            "allowed_roots": [str(root) for root in core.ROOTS],
            "allow_all_filesystem": bool(core.CONFIG.get("allow_all_filesystem")),
            "shell_enabled": bool(core.CONFIG.get("shell_enabled")),
            "desktop_control_enabled": bool(core.CONFIG.get("desktop_control_enabled")),
            "ui_automation_enabled": bool(core.CONFIG.get("ui_automation_enabled")),
            "git_available": shutil.which("git.exe") is not None,
            "powershell_available": shutil.which("powershell.exe") is not None,
            "dependencies": dependencies, "new_tools": TOOL_NAMES + ["inspect_video", "get_video_frames", "capture_screen_video", "get_live_frames", "detect_motion", "compare_frames"] + core._diagnostics.TOOL_NAMES,
            "permissions": {key: value for key, value in core.CONFIG.items() if key.endswith("_enabled") or key == "allow_all_filesystem"},
            "limits": {key: value for key, value in core.CONFIG.items() if key.startswith("max_") or key.endswith("timeout_seconds")},
            "active_jobs": active_jobs,
            "job_output_offset_unit": "bytes", "job_output_retention": "bounded in-memory tail"}


def register(server: Any, module: Any) -> None:
    global core, TOOL_NAMES
    core = module
    read = core.READ
    write = core.WRITE
    shell = core.SHELL
    registrations = [
        (get_server_status, "Server status", "Inspect server version, permissions, available capabilities, dependency versions, and configured limits.", read),
        (create_directory, "Create directory", "Create a directory and optional missing parents inside the configured roots.", write),
        (find_files, "Find files by name", "Find files and directories with a wildcard pattern, exclusions, and bounded traversal; skips reparse points.", read),
        (copy_path, "Copy file or directory", "Copy a file atomically or a directory to a new destination. File replacement requires overwrite=true.", write),
        (read_file_chunk, "Read binary file chunk", "Read a bounded base64 chunk at a byte offset, with a chunk SHA-256 and next offset. Supports large files.", read),
        (write_file_chunk, "Write binary file chunk", "Upload base64 bytes in chunks. Appending requires the next byte offset; replacing bytes requires overwrite=true.", write),
        (edit_file, "Apply exact file edits", "Validate all exact replacements before an atomic write. Supports expected SHA-256, expected counts, encoding, and dry-run.", write),
        (tail_file, "Tail log file", "Read the last lines of a large text file without loading the entire file.", read),
        (create_archive, "Create ZIP archive", "Compress a file or directory to ZIP with optional exclusions, configured entry/size limits, and atomic publication.", write),
        (extract_archive, "Extract ZIP archive", "Extract a ZIP into a new directory after path, link, duplicate, and decompressed-size validation.", write),
        (recycle_path, "Move path to Recycle Bin", "Ask Windows to move a file or directory to the Recycle Bin. Protects configured roots and their ancestors.", write),
        (run_command, "Run executable with captured output", "Run an executable without a shell. Capture bounded UTF-8 output and clean up its process tree on timeout.", shell),
        (start_job, "Start background job", "Start a managed PowerShell/cmd command or executable. Returns immediately with job_id. Use get_job for output and write_job_input for stdin.", shell),
        (get_job, "Read background job output", "Poll a job with separate stdout/stderr byte offsets. Returns next offsets and reports dropped output. Optional wait is capped at 10 seconds.", read),
        (list_jobs, "List managed jobs", "List running and retained completed jobs. Finished jobs expire automatically from bounded history.", read),
        (write_job_input, "Send background job input", "Send UTF-8 text to a managed job and optionally close stdin. Limited to 4096 bytes per call.", shell),
        (cancel_job, "Cancel background job", "Cancel a managed job and terminate its Windows Job Object process tree.", shell),
        (forget_job, "Forget completed job", "Remove a completed job and its captured output from history. Running jobs must first finish or be cancelled.", write),
        (get_network_adapters, "Inspect network adapters", "List local network adapters, addresses, connection state, speed, MTU, and I/O counters.", read),
        (list_network_connections, "Inspect network sockets", "List TCP/UDP sockets with optional PID, port, or state filters and owning process names.", read),
        (test_tcp_connection, "Test TCP connection", "Attempt a TCP connection to a host and port with a bounded socket timeout and elapsed timing.", core.PROCESS_WRITE),
        (get_event_logs, "Read Windows event logs", "Read recent Application, System, Security, or Setup events with severity/provider filters. OS permissions apply.", read),
        (control_service, "Control Windows service", "Start, stop, or restart one exact Windows service. Requires appropriate Windows permissions.", shell),
        (git_status, "Inspect Git working tree", "Read repository branch, staged/unstaged changes, untracked paths, and rename sources. Performs no fetch or mutation.", read),
        (git_diff, "Read Git diff", "Read staged or unstaged changes, optionally restricted to literal repository paths or a diff summary.", read),
        (git_log, "Read Git history", "Read recent commit hashes, authors, dates, and subjects from a local repository.", read),
        (wait_for_window, "Wait for window", "Poll for a window matching a title or process filter, up to 30 seconds.", read),
        (wait_for_ui_element, "Wait for UI element", "Poll a UI Automation selector until it exists, is visible, is enabled, or is absent. Uses the given HWND or foreground window.", read),
        (get_ui_at_point, "Inspect UI at screen point", "Inspect the UI Automation element at an absolute virtual desktop coordinate.", read),
        (get_desktop_state, "Inspect desktop in one call", "Return open windows, monitors, cursor, foreground UI controls, and an optional compressed desktop screenshot with coordinate metadata.", read),
        (open_path, "Open file or folder", "Open an existing local file or folder in its Windows default application.", core.PROCESS_WRITE),
    ]
    TOOL_NAMES = [func.__name__ for func, *_ in registrations]
    for func, title, description, annotations in registrations:
        server.tool(title=title, description=description, annotations=annotations,
                    structured_output=False if func is get_desktop_state else None)(func)
