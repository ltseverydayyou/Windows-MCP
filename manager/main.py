from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys
import threading
import winreg
from pathlib import Path

from .runtime import is_admin, resource_root
from .service import BridgeAPI, Service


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
    args = parser.parse_args()
    if args.home:
        os.environ["WINDOWS_MCP_MANAGER_HOME"] = str(Path(args.home).resolve())
    service = Service()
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
    window = webview.create_window("Windows MCP Manager", url=str(root / "assets" / "index.html"),
                                   js_api=BridgeAPI(service), width=1100, height=790, min_size=(900, 620),
                                   background_color="#0a0a0a", text_select=True, minimized=args.start_minimized)
    service.window = window
    window.events.closed += service.close

    def on_loaded():
        if args.auto_start or service.settings.snapshot()["auto_start"]:
            if service.secrets.get():
                service.operation("start", service.runtime.start)
            else:
                service.logs.add("Automatic start needs a remembered runtime key; enter it in the Tunnel tab", "warn")
        if args.ui_test_report:
            import json
            import time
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
