"""Leader-side Remote Desktop client launch (RFC-0079).

Opens the local RDP client to a worker-node address. This is not a remote
UI-Automation protocol and does not send credentials.
"""
from __future__ import annotations

import ctypes
import platform
from pathlib import Path
import re
from typing import Any

_HOST_OK = re.compile(r"^[A-Za-z0-9._:-]+$")


def validate_rdp_host(host: str) -> str:
    value = (host or "").strip()
    if not value:
        raise ValueError("RDP host is required")
    if len(value) > 253 or not _HOST_OK.fullmatch(value):
        raise ValueError("RDP host looks invalid")
    return value


def rdp_command(host: str) -> list[str]:
    target = validate_rdp_host(host)
    if platform.system() == "Windows":
        return ["mstsc", f"/v:{target}"]
    return ["xfreerdp", f"/v:{target}", "/cert:ignore"]


def launch_rdp(host: str) -> dict[str, Any]:
    command = rdp_command(host)
    if platform.system() != "Windows":
        return {
            "started": False,
            "host": validate_rdp_host(host),
            "command": command,
            "reason": "RDP client launch from the leader is Windows-only (mstsc).",
        }
    try:
        system_dir = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetSystemDirectoryW(system_dir, len(system_dir))
        if not 0 < length < len(system_dir):
            raise OSError("Could not locate the Windows system directory")
        executable = str(Path(system_dir.value) / "mstsc.exe")
        shell_execute = ctypes.windll.shell32.ShellExecuteW
        shell_execute.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                  ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int]
        shell_execute.restype = ctypes.c_ssize_t
        result = shell_execute(None, "open", executable, f"/v:{validate_rdp_host(host)}", None, 1)
        if result <= 32:
            raise OSError(f"Remote Desktop could not be opened (Windows error {result})")
    except OSError as exc:
        return {
            "started": False,
            "host": validate_rdp_host(host),
            "command": command,
            "reason": str(exc)[:400],
        }
    return {
        "started": True,
        "host": validate_rdp_host(host),
        "command": command,
        "reason": "Opened the local Remote Desktop client.",
    }
