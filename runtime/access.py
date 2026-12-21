from __future__ import annotations

import functools
import inspect
import sys
from typing import Any
from mcp.server import MCPServer

FILES = {"list_directory", "stat_path", "read_text_file", "search_text", "write_text_file", "replace_in_file",
         "move_path", "delete_path", "hash_file", "create_directory", "find_files", "copy_path", "read_file_chunk",
         "write_file_chunk", "edit_file", "tail_file", "create_archive", "extract_archive", "recycle_path", "open_path",
         "inspect_authenticode", "inspect_binary", "inspect_archive", "inspect_minidump"}
WRITES = {"write_text_file", "replace_in_file", "move_path", "delete_path", "create_directory", "copy_path",
          "write_file_chunk", "edit_file", "create_archive", "extract_archive", "recycle_path"}
COMMANDS = {"run_powershell", "run_command", "start_job", "write_job_input", "start_process", "stop_process", "control_service",
            "inspect_authenticode", "get_crash_events"}
INPUT = {"focus_window", "set_window_state", "move_resize_window", "move_cursor", "click_mouse", "scroll_mouse",
         "drag_mouse", "press_hotkey", "type_text", "set_clipboard_text", "act_on_ui_element", "open_path"}
UI = {"inspect_window_ui", "find_ui_elements", "act_on_ui_element", "read_ui_element_text", "wait_for_ui_element", "get_ui_at_point"}
NETWORK = {"get_network_adapters", "list_network_connections", "test_tcp_connection", "resolve_dns"}


def required_permissions(name: str) -> list[str]:
    result = []
    for names, key in [(FILES, "filesystem_enabled"), (WRITES, "file_write_enabled"), (COMMANDS, "shell_enabled"),
                       (INPUT, "desktop_control_enabled"), (UI, "ui_automation_enabled"), (NETWORK, "network_enabled")]:
        if name in names:
            result.append(key)
    if name.startswith("git_"):
        result.extend(["git_enabled", "shell_enabled"])
    if name in {"get_clipboard_text", "set_clipboard_text"}:
        result.append("clipboard_enabled")
    if name in {"take_screenshot", "get_live_frames", "capture_screen_video"}:
        result.append("screenshots_enabled")
    if name in {"inspect_video", "get_video_frames", "detect_motion", "compare_frames", "capture_screen_video"}:
        result.append("filesystem_enabled")
    if name == "capture_screen_video":
        result.append("file_write_enabled")
    if name == "control_service":
        result.append("service_control_enabled")
    return result


class GuardedMCP(MCPServer):
    def tool(self, *args, **kwargs):
        register = super().tool(*args, **kwargs)

        def decorate(func):
            signature = inspect.signature(func)

            @functools.wraps(func)
            def guarded(*call_args, **call_kwargs):
                module = sys.modules.get("server") or sys.modules.get("__main__")
                config = getattr(module, "CONFIG", {})
                for key in required_permissions(func.__name__):
                    if not config.get(key, True):
                        raise PermissionError(f"{func.__name__} is disabled by the local {key} permission")
                if func.__name__ == "take_screenshot":
                    values = signature.bind_partial(*call_args, **call_kwargs).arguments
                    if values.get("save_path") and not all(config.get(key, True) for key in ("filesystem_enabled", "file_write_enabled")):
                        raise PermissionError("Saving screenshots requires local filesystem and file write permissions")
                return func(*call_args, **call_kwargs)

            register(guarded)
            return guarded

        return decorate
