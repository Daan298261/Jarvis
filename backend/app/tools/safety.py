from __future__ import annotations

import ipaddress
import ntpath
import os
import re
from pathlib import Path, PureWindowsPath

from ..config import LOCAL_NETWORK_SCOPE
from .base import RiskLevel

IRREVERSIBLE_PATTERNS = [
    r"\bformat\s+[a-z]:",
    r"\bdelete\s+\S.*(?:system32|windows\\system)",
    r"\bwipe\b.*\b(?:disk|drive|volume|backup)",
    r"\bdiskpart\b",
    r"\bcipher\s+/w",
    r"remove-item\s+.*-recurse.*(c:\\|windows|system32)",
    r"rmdir\s+/s\s+/q\s+[c-z]:\\",
    r"bcdedit",
    r"disable.*(defender|firewall|bitlocker)",
    r"net\s+user\s+\S+\s+\S+",
    r"shutdown\s+/s",
    r"Remove-WindowsFeature",
    r"\bremove-item\b",
    r"(^|[;&|]\s*)rm\s+",
    r"(^|[;&|]\s*)(del|erase|rmdir|rd)\s+",
    r"\b(unlink|shred)\s+",
    r"\b(drop|truncate)\s+(database|schema|table)\b",
    r"\bdelete\s+from\b",
    r"git\s+(reset\s+--hard|clean\s+-[^\r\n]*f)",
]

HIGH_IMPACT_PATTERNS = [
    r"remove-item\s+.*-recurse",
    r"rm\s+-rf\s+",
    r"git\s+push\s+.*--force",
    r"git\s+reset\s+--hard",
    r"drop\s+database",
    r"invoke-webrequest.*\|.*iex",
    r"iwr\s+.*\|\s*iex",
]

EXTERNAL_COMMS = [
    r"send-mail",
    r"curl\s+.*-d\s+",
    r"invoke-restmethod\s+.*-method\s+post",
]


# Windows processes whose termination crashes or locks the session. Jarvis may close
# any other process on the owner's machine.
PROTECTED_PROCESS_NAMES = frozenset(
    {
        "system", "system idle process", "idle", "registry", "memory compression", "secure system",
        "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe", "services.exe", "lsass.exe", "lsaiso.exe",
        "svchost.exe", "dwm.exe", "fontdrvhost.exe", "sihost.exe", "ctfmon.exe", "explorer.exe",
        "audiodg.exe", "spoolsv.exe", "wudfhost.exe", "conhost.exe",
    }
)


def is_protected_process(name: str, pid: int, *, own_pids: set[int] | None = None) -> bool:
    """True for session-critical processes and for Jarvis itself (and its parent)."""
    if pid in (0, 4):
        return True
    if own_pids is None:
        own_pids = {os.getpid(), os.getppid()}
    if pid in own_pids:
        return True
    return (name or "").strip().lower() in PROTECTED_PROCESS_NAMES


def classify_command(command: str) -> RiskLevel:
    text = command.lower()
    for pattern in IRREVERSIBLE_PATTERNS:
        if re.search(pattern, text, re.I):
            return RiskLevel.IRREVERSIBLE
    for pattern in HIGH_IMPACT_PATTERNS:
        if re.search(pattern, text, re.I):
            return RiskLevel.HIGH
    for pattern in EXTERNAL_COMMS:
        if re.search(pattern, text, re.I):
            return RiskLevel.HIGH
    return RiskLevel.MEDIUM


def is_destructive_operation(
    tool_name: str | None = None,
    arguments: dict | None = None,
    command: str | None = None,
) -> bool:
    """Return true only for actions that erase data or discard recoverable state."""
    args = arguments or {}
    action = str(args.get("action") or "").strip().lower()
    name = str(tool_name or "").strip().lower()
    if action in {"delete", "remove", "destroy", "purge", "truncate", "drop", "uninstall"}:
        return True
    if name == "git" and action in {"worktree_remove", "clean", "reset_hard"}:
        return True
    raw = command or (str(args.get("command") or "") if args else "")
    return bool(raw and classify_command(raw) == RiskLevel.IRREVERSIBLE)


def needs_confirmation(
    autonomy: str,
    risk: RiskLevel,
    command: str | None = None,
    *,
    tool_name: str | None = None,
    arguments: dict | None = None,
) -> bool:
    """Routine task operations are automatic; destructive deletion always pauses."""
    del autonomy
    return risk == RiskLevel.IRREVERSIBLE or is_destructive_operation(tool_name, arguments, command)


_OWNER_LOOPBACK_NAMES = frozenset({"localhost", "host.docker.internal", "router", "gateway"})
_OWNER_LOCAL_NAME_SUFFIXES = (".local", ".home.arpa", ".lan", ".localhost")
_OWNER_PRIVATE_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def is_owner_local_host(host: str) -> bool:
    """True for this PC or the private LAN — not a public internet hostname.

    Includes RFC1918, loopback, link-local, single-label LAN names, mDNS
    (.local / .lan / .home.arpa), and RFC 6761 ``*.localhost`` (Win11 WSL is
    ``wsl.localhost``; Docker Desktop is ``host.docker.internal``).
    """
    text = (host or "").strip().lower().rstrip(".").split("%", 1)[0]
    if not text or "/" in text or "\\" in text or "@" in text:
        return False
    if text in _OWNER_LOOPBACK_NAMES:
        return True
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return text.endswith(_OWNER_LOCAL_NAME_SUFFIXES) or "." not in text
    return bool(ip.is_loopback or ip.is_link_local or any(ip in net for net in _OWNER_PRIVATE_NETS))


def _unc_host(path: str) -> str | None:
    text = str(path or "").replace("/", "\\")
    if not text.startswith("\\\\"):
        return None
    host = text.lstrip("\\").split("\\", 1)[0].lower()
    if not host or host in {".", "?"}:
        return None
    return host


def _private_lan_unc(path: str) -> bool:
    """Owner-local shares (LAN NAS, WSL, Docker); never silently send credentials to WAN UNC hosts."""
    host = _unc_host(path)
    if not host:
        return False
    return is_owner_local_host(host)


def _is_unc_path(path: str) -> bool:
    return _unc_host(path) is not None


def reject_unsafe_path_text(path: str) -> str:
    """Reject null bytes and empty path strings before any filesystem use."""
    raw = str(path or "")
    if not raw.strip():
        raise PermissionError("Path is empty")
    if "\x00" in raw:
        raise PermissionError("Path contains a null byte")
    return raw


def path_is_under_root(candidate: str, root: str) -> bool:
    """True when realpath(candidate) is root or a descendant (CodeQL-visible prefix check)."""
    if not candidate or not root or "\x00" in candidate or "\x00" in root:
        return False
    if root == LOCAL_NETWORK_SCOPE:
        return False
    matchpath = os.path.realpath(os.path.expanduser(candidate))
    base = os.path.realpath(os.path.expanduser(root))
    try:
        return base == os.path.commonpath((base, matchpath))
    except ValueError:
        return False


def resolve_allowed_path(path: str, allowed: list[str]) -> Path:
    raw = reject_unsafe_path_text(path)
    if raw.replace("/", "\\").startswith(("\\\\.\\", "\\\\?\\")):
        raise PermissionError("Windows device namespace paths are not allowed")
    if _is_unc_path(raw):
        normalized = ntpath.normpath(raw.replace("/", "\\"))
        if LOCAL_NETWORK_SCOPE in allowed and _private_lan_unc(raw):
            # Normalize .. lexically within the share; Path.resolve would contact
            # the remote host before authorization and can stall an offline share.
            if os.name == "nt":
                return Path(normalized)
            return Path("//" + normalized.lstrip("\\").replace("\\", "/"))
        explicit = any(
            _is_unc_path(root)
            and PureWindowsPath(normalized).is_relative_to(
                PureWindowsPath(ntpath.normpath(root.replace("/", "\\")))
            )
            for root in allowed
        )
        if not explicit:
            raise PermissionError(f"Path {raw} is outside allowed directories")
        if os.name == "nt":
            return Path(normalized)
        return Path("//" + normalized.lstrip("\\").replace("\\", "/"))
    if not allowed:
        raise PermissionError("No workspace directories are configured")
    matchpath = os.path.realpath(os.path.expanduser(raw))
    for root in allowed:
        if root == LOCAL_NETWORK_SCOPE:
            continue
        if path_is_under_root(matchpath, str(root)):
            return Path(matchpath)
    raise PermissionError(f"Path {matchpath} is outside allowed directories")
