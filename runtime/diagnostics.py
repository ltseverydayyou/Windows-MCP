from __future__ import annotations

import os
import shutil
import socket
import struct
import zipfile
from pathlib import Path
from typing import Any

import pefile
import psutil
import win32api
import win32con
import win32process

from tools_v3 import _limit, _ps_json, _ps_quote

core: Any = None
TOOL_NAMES: list[str] = []


def get_crash_events(process: str = "", hours: int = 24, max_entries: int = 15) -> dict:
    count = _limit(max_entries, 1, 25)
    needle = _ps_quote(Path(process).name)
    cmd = f"""
$ErrorActionPreference='Stop'
try {{
    $target={needle}
    $filter=@{{LogName='Application'; Id=@(1000,1001,1002,1026); StartTime=(Get-Date).AddHours(-{_limit(hours, 1, 720)})}}
    $providers=@('Application Error','Windows Error Reporting','Application Hang','.NET Runtime')
    $rows=@(Get-WinEvent -FilterHashtable $filter -MaxEvents 500 |
        Where-Object {{ $_.ProviderName -in $providers -and (!$target -or ($_.Message -and $_.Message.IndexOf($target,[StringComparison]::OrdinalIgnoreCase) -ge 0)) }} |
        Select-Object -First {count} | ForEach-Object {{
            $msg=[string]$_.Message
            [pscustomobject]@{{time=$_.TimeCreated.ToString('o');id=$_.Id;provider=$_.ProviderName;record_id=$_.RecordId;message=$msg.Substring(0,[Math]::Min(2500,$msg.Length));message_truncated=$msg.Length -gt 2500}}
        }})
    ConvertTo-Json -InputObject $rows -Compress -Depth 4
}} catch {{
    if ($_.FullyQualifiedErrorId -like 'NoMatchingEventsFound*') {{ '[]' }}
    else {{ [Console]::Error.WriteLine($_.Exception.Message); exit 1 }}
}}
"""
    rows = _ps_json(cmd)
    return {"process_filter": process, "events": rows, "count": len(rows), "scan_limit": 500}


def inspect_authenticode(path: str) -> dict:
    file = core.guard_path(path, must_exist=True)
    if not file.is_file():
        raise ValueError("Provide a regular file")
    cmd = f"""
$ErrorActionPreference='Stop'
$sig=Get-AuthenticodeSignature -LiteralPath {_ps_quote(str(file))}
$cert=$sig.SignerCertificate
[pscustomobject]@{{status=$sig.Status.ToString();status_message=$sig.StatusMessage;signature_type=$sig.SignatureType.ToString();subject=$cert.Subject;issuer=$cert.Issuer;thumbprint=$cert.Thumbprint}} | ConvertTo-Json -Compress
"""
    return {"path": str(file), **_ps_json(cmd)}


def inspect_binary(path: str, max_symbols: int = 80) -> dict:
    file = core.guard_path(path, must_exist=True)
    if not file.is_file():
        raise ValueError("Provide an EXE, DLL, SYS, or other PE file")
    size = file.stat().st_size
    if size > 256 * 1024 * 1024:
        raise ValueError("PE inspection is limited to 256 MiB")
    cap = _limit(max_symbols, 1, 200)
    dirs = pefile.DIRECTORY_ENTRY
    pe = pefile.PE(str(file), fast_load=True)
    try:
        pe.parse_data_directories(directories=[dirs["IMAGE_DIRECTORY_ENTRY_IMPORT"], dirs["IMAGE_DIRECTORY_ENTRY_EXPORT"]])
        budget = cap
        imports = []
        dependencies = getattr(pe, "DIRECTORY_ENTRY_IMPORT", [])
        for dll in dependencies[:128]:
            symbols = dll.imports[:budget]
            budget -= len(symbols)
            imports.append({"module": _label(dll.dll), "symbols": [_label(imp.name) or imp.ordinal for imp in symbols],
                            "symbol_count": len(dll.imports)})
        export_directory = getattr(pe, "DIRECTORY_ENTRY_EXPORT", None)
        exports = export_directory.symbols if export_directory else []
        tables = pe.OPTIONAL_HEADER.DATA_DIRECTORY
        def table_present(name: str) -> bool:
            index = dirs[name]
            return index < len(tables) and bool(tables[index].VirtualAddress and tables[index].Size)

        return {"path": str(file), "format": "PE", "size_bytes": size,
                "machine": pefile.MACHINE_TYPE.get(pe.FILE_HEADER.Machine, hex(pe.FILE_HEADER.Machine)),
                "bits": 64 if pe.PE_TYPE == pefile.OPTIONAL_HEADER_MAGIC_PE_PLUS else 32,
                "image_base": pe.OPTIONAL_HEADER.ImageBase, "entry_point_rva": pe.OPTIONAL_HEADER.AddressOfEntryPoint,
                "dotnet": table_present("IMAGE_DIRECTORY_ENTRY_COM_DESCRIPTOR"),
                "certificate_table_present": table_present("IMAGE_DIRECTORY_ENTRY_SECURITY"),
                "sections": [{"name": _label(s.Name), "rva": s.VirtualAddress, "raw_size": s.SizeOfRawData,
                              "virtual_size": s.Misc_VirtualSize, "characteristics": s.Characteristics} for s in pe.sections[:96]],
                "imports": imports, "import_module_count": len(dependencies),
                "exports": [{"name": _label(e.name), "ordinal": e.ordinal, "rva": e.address} for e in exports[:cap]],
                "export_count": len(exports), "truncated": len(dependencies) > 128 or len(exports) > cap or
                sum(len(dll.imports) for dll in dependencies) > cap or len(pe.sections) > 96}
    finally:
        pe.close()


def _label(value: bytes | None) -> str:
    return value.split(b"\0", 1)[0].decode("utf-8", "replace")[:240] if value else ""


def inspect_archive(path: str, prefix: str = "", max_entries: int = 100, offset: int = 0) -> dict:
    file = core.guard_path(path, must_exist=True)
    if not file.is_file():
        raise ValueError("Provide a ZIP-compatible file")
    limit = _limit(max_entries, 1, 250)
    offset = _limit(offset, 0, 1000000)
    with zipfile.ZipFile(file) as archive:
        entries = [item for item in archive.infolist() if item.filename.startswith(prefix)]
        page = entries[offset:offset + limit]
        more = offset + len(page) < len(entries)
        return {"path": str(file), "offset": offset, "next_offset": offset + len(page) if more else None,
                "total_matches": len(entries), "entries": [{"name": item.filename[:300],
                "name_truncated": len(item.filename) > 300, "size_bytes": item.file_size,
                "compressed_bytes": item.compress_size, "crc32": f"{item.CRC:08x}", "directory": item.is_dir()}
                for item in page]}


def inspect_minidump(path: str) -> dict:
    file = core.guard_path(path, must_exist=True)
    if not file.is_file():
        raise ValueError("Provide a Windows minidump file")
    with file.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        header = stream.read(32)
        if len(header) != 32 or header[:4] != b"MDMP":
            raise ValueError("Invalid Windows minidump header")
        _, version, count, directory, _, timestamp, flags = struct.unpack("<4sIIIIIQ", header)
        if directory < 32 or count > 4096 or directory + count * 12 > size:
            raise ValueError("Invalid minidump stream directory")
        stream.seek(directory)
        rows = list(struct.iter_unpack("<III", stream.read(count * 12)))
        exception = None
        for kind, length, offset in rows:
            if length and offset + length > size:
                raise ValueError("Minidump stream exceeds file size")
            if kind == 6 and length >= 32:
                stream.seek(offset)
                thread, _, code, ex_flags, _, address = struct.unpack("<IIIIQQ", stream.read(32))
                exception = {"thread_id": thread, "code": f"0x{code:08x}", "flags": ex_flags, "address": f"0x{address:x}"}
        return {"path": str(file), "size_bytes": size, "format": "MDMP", "version": version,
                "timestamp_unix": timestamp, "flags": flags, "stream_count": count,
                "streams": [{"type": kind, "size_bytes": length} for kind, length, _ in rows[:128]], "exception": exception}


def list_process_modules(pid: int, max_entries: int = 150) -> dict:
    if pid <= 0:
        raise ValueError("Provide a positive process ID")
    limit = _limit(max_entries, 1, 300)
    handle = win32api.OpenProcess(win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ, False, pid)
    try:
        modules = win32process.EnumProcessModules(handle)
        rows = []
        for module in modules[:limit]:
            try:
                path = win32process.GetModuleFileNameEx(handle, module)
                rows.append({"name": Path(path).name, "path": path})
            except win32api.error as exc:
                rows.append({"error": str(exc)})
    finally:
        handle.Close()
    return {"pid": pid, "modules": rows, "total_modules": len(modules), "truncated": len(modules) > limit}


def get_process_tree(pid: int, max_entries: int = 200) -> dict:
    if pid <= 0:
        raise ValueError("Provide a positive process ID")
    limit = _limit(max_entries, 1, 500)
    root = psutil.Process(pid)
    rows = []
    pending = [root]
    visited = set()
    while pending and len(rows) < limit:
        proc = pending.pop()
        if proc.pid in visited:
            continue
        visited.add(proc.pid)
        try:
            rows.append(proc.as_dict(attrs=["pid", "ppid", "name", "status", "create_time"], ad_value=None))
            pending.extend(reversed(proc.children()))
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            if not rows or rows[-1]["pid"] != proc.pid:
                rows.append({"pid": proc.pid, "access_denied": True})
    return {"root_pid": pid, "processes": rows, "truncated": bool(pending)}


def discover_toolchains() -> dict:
    names = ("git", "python", "py", "node", "npm", "bun", "dotnet", "msbuild", "cmake", "ninja", "cl",
             "clang", "rustc", "cargo", "java", "gradle", "adb", "apksigner", "apktool", "jadx", "ilspycmd",
             "rojo", "luau", "luau-analyze", "ffmpeg", "wpr", "windbg", "procdump", "pwsh")
    tools = {name: shutil.which(name) for name in names}
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    sdk = Path(sdk) if sdk else Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk"
    if not tools["adb"] and (adb := sdk / "platform-tools" / "adb.exe").is_file():
        tools["adb"] = str(adb)
    if not tools["java"] and (java := Path(os.environ.get("JAVA_HOME", "")) / "bin" / "java.exe").is_file():
        tools["java"] = str(java)
    return {"tools": tools, "android_sdk": str(sdk) if sdk.is_dir() else None}


def resolve_dns(host: str, family: str = "any") -> dict:
    families = {"any": socket.AF_UNSPEC, "ipv4": socket.AF_INET, "ipv6": socket.AF_INET6}
    if family not in families or not host or len(host) > 253 or any(c.isspace() for c in host):
        raise ValueError("Provide a hostname or IP address and an optional IP family")
    try:
        addresses = socket.getaddrinfo(host, None, families[family], socket.SOCK_STREAM)
    except socket.gaierror as exc:
        return {"host": host, "family": family, "addresses": [], "error": str(exc)}
    rows = sorted({("ipv6" if item[0] == socket.AF_INET6 else "ipv4", item[4][0]) for item in addresses})
    return {"host": host, "family": family, "addresses": [{"family": kind, "address": addr} for kind, addr in rows]}


def register(server: Any, module: Any) -> None:
    global core
    core = module
    registrations = [
        (get_crash_events, "Find Windows application crashes, hangs, and .NET failures, optionally matching an executable name."),
        (inspect_authenticode, "Check a local file's Authenticode status and signer certificate metadata."),
        (inspect_binary, "Inspect a Windows PE binary's architecture, sections, imports, and exports without executing it."),
        (inspect_archive, "Page through the central directory of a ZIP-compatible file such as an APK, MSIX, JAR, or ZIP."),
        (inspect_minidump, "Read a Windows minidump's metadata, stream directory, and recorded exception without returning memory content."),
        (list_process_modules, "List the DLL and executable paths loaded by a selected local process."),
        (get_process_tree, "List a local process and its descendants with parent IDs and creation times."),
        (discover_toolchains, "Discover installed development and diagnostics tools without running them."),
        (resolve_dns, "Resolve an exact hostname using Windows DNS, with optional IPv4 or IPv6 filtering."),
    ]
    for fn, description in registrations:
        server.tool(description=description, annotations=module.READ)(fn)
    TOOL_NAMES[:] = [fn.__name__ for fn, _ in registrations]
