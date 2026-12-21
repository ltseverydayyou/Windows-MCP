from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import time
import os
import subprocess
import sys
import threading
import winreg
from pathlib import Path

from .runtime import is_admin, resource_root
from .service import BridgeAPI, Service
from .interface import Interface
from .storage import home_path, write_json


def claim(home):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateMutexW
    create.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    create.restype = ctypes.c_void_p
    name = "Local\\WindowsMCP-" + hashlib.sha256(str(home.resolve()).casefold().encode()).hexdigest()
    for _ in range(25 if is_admin() else 1):
        ctypes.set_last_error(0)
        handle = create(None, 0, name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if ctypes.get_last_error() != 183:
            return handle
        kernel.CloseHandle(ctypes.c_void_p(handle))
        time.sleep(0.1)
    return None


def webview_present() -> bool:
    subpath = r"Software\Microsoft\EdgeUpdate\Clients"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
            try:
                with winreg.OpenKey(hive, subpath, 0, winreg.KEY_READ | view) as key:
                    for i in range(winreg.QueryInfoKey(key)[0]):
                        try:
                            with winreg.OpenKey(key, winreg.EnumKey(key, i)) as sub:
                                name = str(winreg.QueryValueEx(sub, "name")[0])
                                version = str(winreg.QueryValueEx(sub, "pv")[0])
                                if "webview2" in name.lower() and version not in {"", "0.0.0.0"}:
                                    return True
                        except OSError:
                            continue
            except OSError:
                continue
    return False


def run() -> None:
    parser = argparse.ArgumentParser(description="Windows MCP desktop manager")
    parser.add_argument("--home", default="")
    parser.add_argument("--start-minimized", action="store_true")
    parser.add_argument("--auto-start", action="store_true")
    parser.add_argument("--safe-mode", action="store_true")
    parser.add_argument("--ui-test-report", default="")
    parser.add_argument("--check-install", default="")
    args = parser.parse_args()
    if args.home:
        os.environ["WINDOWS_MCP_MANAGER_HOME"] = str(Path(args.home).resolve())
    owner = claim(home_path())
    if not owner:
        ctypes.windll.user32.MessageBoxW(None, "Windows MCP is already open for this profile.", "Windows MCP", 0x40)
        return
    service = Service()
    try:
        service.interface = Interface(resource_root() / "assets")
    except (OSError, RuntimeError) as exc:
        service.close()
        ctypes.windll.user32.MessageBoxW(None, str(exc), "Windows MCP interface", 0x10)
        raise SystemExit(1) from exc
    if args.check_install:
        try:
            info = service.runtime.preflight()
            tunnel = service.runtime._tunnel()
            report = {"version": service.status()["version"], "tools": len(service.tools()),
                      "assets": service.interface.digest, "stdio": json.loads(service.stdio_config()),
                      "runtime": info, "tunnel": tunnel}
            write_json(Path(args.check_install), report)
        except Exception as exc:
            write_json(Path(args.check_install), {"error": service.secrets.redact(str(exc))})
            raise SystemExit(1)
        finally:
            service.close()
        return
    if service.settings.snapshot()["admin_mode"] and not is_admin() and not args.safe_mode:
        try:
            service.elevate()
            service.close()
            return
        except Exception as exc:
            service.logs.add(str(exc), "warn")
    import webview
    browser_args = os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "")
    if "--force-renderer-accessibility" not in browser_args:
        os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (browser_args + " --force-renderer-accessibility").strip()
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
    webview.settings["ALLOW_DOWNLOADS"] = False
    webview.settings["REMOTE_DEBUGGING_PORT"] = None
    root = resource_root()
    if not webview_present():
        bootstrap = root / "assets" / "MicrosoftEdgeWebview2Setup.exe"
        if bootstrap.is_file():
            choice = ctypes.windll.user32.MessageBoxW(None,
                "Microsoft Edge WebView2 Runtime is required for the desktop interface. Install it from the bundled Microsoft-signed setup now?",
                "Windows MCP setup", 0x24)
            if choice != 6:
                service.close()
                return
            try:
                result = subprocess.run([str(bootstrap), "/silent", "/install"], timeout=240,
                                        creationflags=subprocess.CREATE_NO_WINDOW)
                if result.returncode not in {0, 3010}:
                    raise RuntimeError("WebView2 installation returned code " + str(result.returncode))
            except Exception as exc:
                service.close()
                ctypes.windll.user32.MessageBoxW(None, str(exc), "WebView2 setup", 0x10)
                return
    window = webview.create_window("Windows MCP Manager", url=service.interface,
                                   js_api=BridgeAPI(service), width=1100, height=790, min_size=(900, 620),
                                   background_color="#0a0a0a", text_select=True, minimized=args.start_minimized)
    service.window = window
    window.events.closed += service.close

    loaded = threading.Event()

    def on_loaded():
        if loaded.is_set():
            return
        loaded.set()
        config = service.settings.snapshot()
        if not args.safe_mode and (args.auto_start or config["auto_start"]):
            if config["tunnel_id"] and service.secrets.get():
                service.operation("start", service.runtime.start)
            else:
                service.logs.add("Saved tunnel identity or credential unavailable. Local stdio remains available.", "warn")
        if args.ui_test_report:
            def check():
                try:
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        report = window.evaluate_js("window.WindowsMCP ? window.WindowsMCP.inspect() : null")
                        if report and report.get("connected") and report.get("catalogCount") == 85:
                            report["layout_checks"] = window.evaluate_js("window.WindowsMCP.inspectLayouts()")
                            Path(args.ui_test_report).write_text(json.dumps(report, indent=2), encoding="utf-8")
                            return
                        time.sleep(0.2)
                    Path(args.ui_test_report).write_text(json.dumps({"error": "UI bridge did not become ready"}), encoding="utf-8")
                except Exception as exc:
                    Path(args.ui_test_report).write_text(json.dumps({"error": str(exc)}), encoding="utf-8")
            threading.Thread(target=check, daemon=True).start()
    window.events.loaded += on_loaded
    try:
        webview.start(gui="edgechromium", debug=False, private_mode=False,
                      storage_path=str(service.home / "WebView2"), icon=str(root / "assets" / "windows-mcp.ico"))
    except Exception as exc:
        service.close()
        if not webview_present():
            choice = ctypes.windll.user32.MessageBoxW(None,
                "Microsoft Edge WebView2 Runtime is required for the desktop UI. Open its official download page?",
                "Windows MCP setup", 0x24)
            if choice == 6:
                import webbrowser
                webbrowser.open("https://developer.microsoft.com/microsoft-edge/webview2/")
        else:
            ctypes.windll.user32.MessageBoxW(None, str(exc), "Windows MCP could not start", 0x10)
        raise SystemExit(1)
