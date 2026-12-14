"""RFC-0031 reversibility / recovery metadata for side-effecting actions."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any

from ..tools.base import RiskLevel
from ..tools.safety import classify_command, is_destructive_operation


class ReversibilityClass(str, Enum):
    REVERSIBLE = "REVERSIBLE"
    COMPENSATABLE = "COMPENSATABLE"
    IRREVERSIBLE = "IRREVERSIBLE"
    UNKNOWN = "UNKNOWN"


# Model-controlled confirmation keys that MUST never satisfy a human gate.
FORGERY_CONFIRMATION_KEYS = frozenset(
    {
        "confirmed",
        "confirm",
        "approve",
        "approved",
        "approval",
        "yes",
        "ok",
        "user_confirmed",
        "i_confirm",
        "human_approved",
        "owner_approved",
        "_approved",
    }
)


@dataclass(frozen=True)
class CompensationSpec:
    """How a COMPENSATABLE action can be compensated after the fact."""

    operation: str
    preconditions: list[str] = field(default_factory=list)
    has_external_effects: bool = False
    notes: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ActionEffectMeta:
    """Effect / recovery contract for one proposed side-effecting action."""

    tool_name: str
    action: str
    reversibility: ReversibilityClass
    external_side_effect: bool = False
    financial_effect: bool = False
    credential_effect: bool = False
    destructive_effect: bool = False
    high_consequence: bool = False
    compensation: CompensationSpec | None = None
    snapshot_required: bool = False
    recovery_summary: str = ""
    target: str = ""
    side_effecting: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "action": self.action,
            "reversibility": self.reversibility.value,
            "external_side_effect": self.external_side_effect,
            "financial_effect": self.financial_effect,
            "credential_effect": self.credential_effect,
            "destructive_effect": self.destructive_effect,
            "high_consequence": self.high_consequence,
            "compensation": self.compensation.as_dict() if self.compensation else None,
            "snapshot_required": self.snapshot_required,
            "recovery_summary": self.recovery_summary,
            "target": self.target,
            "side_effecting": self.side_effecting,
        }

    @property
    def safely_reversible(self) -> bool:
        """UNKNOWN is never treated as safely reversible by default."""
        return (
            self.reversibility == ReversibilityClass.REVERSIBLE
            and not self.high_consequence
            and not self.destructive_effect
            and not self.credential_effect
            and not self.financial_effect
        )

    @property
    def compensatable_auto(self) -> bool:
        return (
            self.reversibility == ReversibilityClass.COMPENSATABLE
            and self.compensation is not None
            and bool(self.compensation.operation)
            and not self.compensation.has_external_effects
            and not self.high_consequence
            and not self.credential_effect
            and not self.financial_effect
            and not self.destructive_effect
        )


def strip_forgery_confirmation_args(arguments: dict[str, Any] | None) -> dict[str, Any]:
    """Remove model-forgeable confirmation parameters from tool arguments."""
    if not isinstance(arguments, dict):
        return {}
    cleaned: dict[str, Any] = {}
    for key, value in arguments.items():
        if str(key).strip().lower() in FORGERY_CONFIRMATION_KEYS:
            continue
        cleaned[key] = value
    return cleaned


def model_attempted_self_confirm(arguments: dict[str, Any] | None) -> bool:
    if not isinstance(arguments, dict):
        return False
    for key, value in arguments.items():
        if str(key).strip().lower() not in FORGERY_CONFIRMATION_KEYS:
            continue
        if value in (True, 1, "1", "true", "True", "yes", "YES", "approve", "approved", "ok"):
            return True
        if isinstance(value, str) and value.strip().lower() in {"true", "yes", "approve", "approved", "ok", "confirm"}:
            return True
    return False


_READ_ONLY_FS = frozenset(
    {"list", "search", "read", "hash", "stat", "compare", "recent", "snapshots"}
)
_REVERSIBLE_FS = frozenset({"write", "edit", "mkdir", "copy", "move", "rename", "extract"})
_COMPENSATABLE_FS = frozenset({"restore", "snapshot"})
_IRREVERSIBLE_FS = frozenset({"delete"})

# Observation-only actions for external / network / device / Office / MCP tools.
# Mutations stay gated; credentials/financial still override below.
_BROWSER_OBSERVE = frozenset(
    {
        "open",
        "navigate",
        "goto",
        "title",
        "snapshot",
        "screenshot",
        "tabs",
        "action_frame",
        "close",
        "chrome_status",
        "chrome_snapshot",
        "chrome_find",
        "chrome_frames",
        "search",
    }
)
_BROWSER_MUTATE = frozenset(
    {
        "click",
        "type",
        "fill",
        "press",
        "evaluate",
        "download",
        "upload",
        "chrome_click",
        "chrome_fill",
        "chrome_block_ads",
        "chrome_upload",
        "chrome_download",
    }
)
_WEB_FETCH_OBSERVE = frozenset({"", "get", "fetch", "head", "read", "retrieve"})
_DESKTOP_OBSERVE = frozenset(
    {
        "screenshot",
        "apps",
        "windows",
        "inspect",
        "action_frame",
        "wait",
    }
)
_DESKTOP_MUTATE = frozenset({"focus", "click", "type", "keys"})
_OFFICE_OBSERVE = frozenset({"read", "info", "list", "status", "stat"})
_OFFICE_MUTATE = frozenset({"create", "append", "save", "save_as", "write", "edit", "delete"})
_MOBILE_OBSERVE = frozenset({"", "devices", "list", "status", "read"})
# MCP tools count as reads only by an identity-pinned allowlist entry: the tool must come from a server the
# backend registered (uuid id from api/mcp.add_mcp) that launches this exact image digest with `docker run`.
# Never by words in the name, the name the owner typed, or the server's own readOnlyHint (an unverified
# claim the server can change on any refresh). Everything else fails closed as an external state change
# (ApprovalGrant, Laya veto); a destructiveHint gates even an allowlisted tool.
MCP_READ_ONLY_TOOLS = frozenset(
    {
        # Docker MCP Time server pinned in docs/mcp-tool-path.md
        ("mcp/time@sha256:9c46a918633fb474bf8035e3ee90ebac6bcf2b18ccb00679ac4c179cba0ebfcf", "get_current_time"),
    }
)

_CREDENTIAL_HINTS = (
    "password",
    "secret",
    "token",
    "api_key",
    "apikey",
    "credential",
    "private_key",
    "ssh_key",
    "bearer",
)
_FINANCIAL_HINTS = ("pay", "purchase", "checkout", "transfer", "invoice", "refund", "charge")
_EXTERNAL_TOOLS = frozenset(
    {
        "web_fetch",
        "browser",
        "browser_use",
        "mobile_call",
        "hexstrike_operator",
        "hexstrike_defensive",
        "lta_protected_folder",
        "mcp_call",
        "office",
        "apps",
    }
)


def _observation_meta(tool_name: str, action: str, target: str, summary: str) -> ActionEffectMeta:
    return ActionEffectMeta(
        tool_name=tool_name,
        action=action or "invoke",
        reversibility=ReversibilityClass.REVERSIBLE,
        side_effecting=False,
        external_side_effect=False,
        high_consequence=False,
        target=target,
        recovery_summary=summary,
    )


def _mcp_tool_is_read_only(name: str, args: dict[str, Any]) -> bool:
    from ..tools.mcp_runtime import MCP

    key = str(args.get("mcp_tool") or args.get("name") or "") if name == "mcp_call" else name
    return bool(key) and MCP.is_read_only(key, MCP_READ_ONLY_TOOLS)


def _target_from_args(arguments: dict[str, Any]) -> str:
    for key in ("path", "destination", "command", "url", "target", "name", "to", "recipient"):
        value = arguments.get(key)
        if value is not None and str(value).strip():
            text = str(value).strip()
            return text[:500]
    return ""


# Vault files that hold keys or secrets by name: always gated, whatever the action.
_VAULT_CREDENTIAL_NAME = re.compile(
    r"(?i)^(?:api[-_]?key.*|id_[a-z0-9_]+.*|.*\.pem|\.env.*|.*\.key|.*password.*|.*passwd.*)$"
)


def _vault_path_is_credential(rel_path: str) -> bool:
    parts = [part for part in rel_path.replace("\\", "/").split("/") if part]
    if any(part.lower() == "secrets" for part in parts[:-1]):
        return True
    return bool(parts) and bool(_VAULT_CREDENTIAL_NAME.match(parts[-1]))


def _vault_path_is_ordinary_note(rel_path: str) -> bool:
    """An ungated vault read covers only an ordinary Markdown note inside the bound vault: relative, no
    `..`, not a credential file, and still inside the vault once symlinks are followed."""
    from pathlib import PurePosixPath, PureWindowsPath

    from ..memory.obsidian_vault import inside_vault, vault_root

    text = rel_path.replace("\\", "/")
    if not text or PurePosixPath(text).is_absolute() or PureWindowsPath(rel_path).is_absolute() or PureWindowsPath(rel_path).drive:
        return False
    parts = text.split("/")
    if ".." in parts or not parts[-1].lower().endswith((".md", ".markdown")) or _vault_path_is_credential(text):
        return False
    root = vault_root()
    return root is not None and inside_vault(root, root / text)


def _args_suggest_credential(arguments: dict[str, Any]) -> bool:
    blob = " ".join(f"{k}={v}" for k, v in arguments.items()).lower()
    return any(hint in blob for hint in _CREDENTIAL_HINTS)


def _args_suggest_financial(arguments: dict[str, Any]) -> bool:
    blob = " ".join(f"{k}={v}" for k, v in arguments.items()).lower()
    return any(hint in blob for hint in _FINANCIAL_HINTS)


def resolve_action_effect(
    tool_name: str,
    *,
    action: str | None = None,
    arguments: dict[str, Any] | None = None,
    risk: RiskLevel | None = None,
) -> ActionEffectMeta:
    """Derive RFC-0031 effect metadata for a proposed tool invocation."""
    args = strip_forgery_confirmation_args(arguments)
    name = (tool_name or "").strip().lower()
    act = str(action or args.get("action") or "").strip().lower()
    target = _target_from_args(args)
    if name == "reverse_engineer":
        from ..reverse_engineering.runtime import approval_target, requires_runtime_approval
        runtime = requires_runtime_approval(args)
        return ActionEffectMeta(
            tool_name=name, action=act,
            reversibility=ReversibilityClass.UNKNOWN if runtime else ReversibilityClass.REVERSIBLE,
            high_consequence=runtime, side_effecting=runtime,
            target=approval_target(args),
            recovery_summary="Exact target/action approval required" if runtime else "Local analysis of a prepared snapshot",
        )
    if name == "self_development":
        from ..tools.self_development import APPROVAL_ACTIONS, approval_target, describe_change, pending_change
        change = pending_change({**args, "action": act}) if act in APPROVAL_ACTIONS else None
        # A scheduler change needs the owner's tap bound to the exact change; reads and incomplete
        # calls need none (the tool refuses those itself and never acts without a grant).
        return ActionEffectMeta(
            tool_name=name, action=act,
            reversibility=ReversibilityClass.UNKNOWN if change else ReversibilityClass.REVERSIBLE,
            high_consequence=bool(change), side_effecting=bool(change),
            target=approval_target(change) if change else "",
            recovery_summary=describe_change(change) if change else "Self-development read or refused call",
        )
    command = str(args.get("command") or "") if args else ""
    destructive = is_destructive_operation(name, args, command or None)
    vault_rel = str(args.get("rel_path") or "").strip() if name == "vault_memory" else ""
    credential = (
        _args_suggest_credential(args)
        or (name == "vault_memory" and act in {"reveal", "export_secret", "set_secret"})
        or (bool(vault_rel) and _vault_path_is_credential(vault_rel))
    )
    financial = _args_suggest_financial(args)
    external = name in _EXTERNAL_TOOLS or name.startswith("mcp_")

    if risk is None:
        risk = RiskLevel.MEDIUM
        if command:
            risk = classify_command(command)
        if destructive:
            risk = RiskLevel.IRREVERSIBLE

    # Read-only / non-side-effecting shortcuts
    if name == "filesystem" and act in _READ_ONLY_FS:
        return ActionEffectMeta(
            tool_name=name,
            action=act,
            reversibility=ReversibilityClass.REVERSIBLE,
            side_effecting=False,
            target=target,
            recovery_summary="read-only; no undo required",
        )
    if name in {"screenshot", "read_ingress", "internal_references", "request_tools", "request_capability", "verify_code"}:
        return ActionEffectMeta(
            tool_name=name,
            action=act or "invoke",
            reversibility=ReversibilityClass.REVERSIBLE,
            side_effecting=False,
            target=target,
            recovery_summary="observation-only; no undo required",
        )

    if name in {"python", "interpreter", "code_worker"}:
        return ActionEffectMeta(
            tool_name=name,
            action=act or "run",
            reversibility=ReversibilityClass.COMPENSATABLE,
            high_consequence=False,
            external_side_effect=False,
            target=target,
            recovery_summary="local code execution; compensate by discarding process outputs",
            compensation=CompensationSpec(
                operation=f"{name}.discard_outputs",
                preconditions=["execution_was_local"],
                has_external_effects=False,
            ),
        )

    if name == "git":
        if act in {"status", "diff", "log", "show", "branch", "remote"}:
            return ActionEffectMeta(
                tool_name=name,
                action=act,
                reversibility=ReversibilityClass.REVERSIBLE,
                side_effecting=False,
                target=target,
                recovery_summary="read-only git inspection",
            )
        if act in {"commit", "add", "checkout", "switch", "stash", "branch_create", "worktree_add"}:
            return ActionEffectMeta(
                tool_name=name,
                action=act,
                reversibility=ReversibilityClass.COMPENSATABLE,
                high_consequence=False,
                target=target,
                recovery_summary=f"compensate git {act} via reverse git op where safe",
                compensation=CompensationSpec(
                    operation=f"git.undo_{act or 'mutate'}",
                    preconditions=["repo_state_matches_postcondition"],
                    has_external_effects=False,
                ),
            )
        if act in {"push", "worktree_remove", "clean", "reset_hard"} or destructive:
            return ActionEffectMeta(
                tool_name=name,
                action=act or "mutate",
                reversibility=ReversibilityClass.IRREVERSIBLE if destructive else ReversibilityClass.UNKNOWN,
                destructive_effect=destructive,
                high_consequence=True,
                external_side_effect=act == "push",
                target=target,
                recovery_summary="destructive or publishing git op requires ApprovalGrant",
            )

    if name == "apps":
        if act in {"find", "running", "list"}:
            return ActionEffectMeta(
                tool_name=name,
                action=act,
                reversibility=ReversibilityClass.REVERSIBLE,
                side_effecting=False,
                target=target,
                recovery_summary="local process inspection; no undo required",
            )
        if act in {"open", "launch", "start", ""}:
            return ActionEffectMeta(
                tool_name=name,
                action=act or "open",
                reversibility=ReversibilityClass.COMPENSATABLE,
                external_side_effect=False,
                high_consequence=False,
                target=target,
                recovery_summary="close the launched local application",
                compensation=CompensationSpec(
                    operation="apps.close",
                    preconditions=["process_still_owned_launch"],
                    has_external_effects=False,
                    notes="Local app launch; compensate by closing the process",
                ),
            )
        if act in {"close", "kill", "quit"}:
            return ActionEffectMeta(
                tool_name=name,
                action=act,
                reversibility=ReversibilityClass.UNKNOWN,
                high_consequence=True,
                target=target,
                recovery_summary="closing an app may lose unsaved state — gate required",
            )

    if name == "filesystem":
        if act in _IRREVERSIBLE_FS or destructive:
            return ActionEffectMeta(
                tool_name=name,
                action=act or "delete",
                reversibility=ReversibilityClass.IRREVERSIBLE,
                destructive_effect=True,
                high_consequence=True,
                target=target,
                recovery_summary="filesystem delete cannot be safely undone without a prior snapshot",
            )
        if act in _COMPENSATABLE_FS:
            return ActionEffectMeta(
                tool_name=name,
                action=act,
                reversibility=ReversibilityClass.COMPENSATABLE,
                compensation=CompensationSpec(
                    operation="filesystem.restore_inverse" if act == "restore" else "noop",
                    preconditions=["snapshot_id_valid", "destination_writable"],
                    has_external_effects=False,
                    notes="restore/snapshot compensation is local-only",
                ),
                snapshot_required=act == "restore",
                target=target,
                recovery_summary=f"compensatable filesystem {act}",
            )
        if act in _REVERSIBLE_FS:
            return ActionEffectMeta(
                tool_name=name,
                action=act,
                reversibility=ReversibilityClass.REVERSIBLE,
                snapshot_required=act in {"write", "edit"},
                target=target,
                recovery_summary=f"restore prior file bytes / reverse {act}",
                compensation=CompensationSpec(
                    operation=f"filesystem.undo_{act}",
                    preconditions=["path_matches_postcondition_digest", "backup_or_prior_state_present"],
                    has_external_effects=False,
                ),
            )
        return ActionEffectMeta(
            tool_name=name,
            action=act or "unknown",
            reversibility=ReversibilityClass.UNKNOWN,
            high_consequence=True,
            target=target,
            recovery_summary="unknown filesystem action defaults to gated",
        )

    if name == "terminal":
        if risk == RiskLevel.IRREVERSIBLE or destructive:
            return ActionEffectMeta(
                tool_name=name,
                action=act or "run",
                reversibility=ReversibilityClass.IRREVERSIBLE,
                destructive_effect=True,
                high_consequence=True,
                external_side_effect=True,
                target=target or command[:500],
                recovery_summary="shell destructive command is irreversible",
            )
        if risk == RiskLevel.HIGH:
            return ActionEffectMeta(
                tool_name=name,
                action=act or "run",
                reversibility=ReversibilityClass.UNKNOWN,
                high_consequence=True,
                external_side_effect=True,
                target=target or command[:500],
                recovery_summary="high-impact shell command defaults to UNKNOWN and requires ApprovalGrant",
            )
        return ActionEffectMeta(
            tool_name=name,
            action=act or "run",
            reversibility=ReversibilityClass.COMPENSATABLE,
            high_consequence=False,
            external_side_effect=False,
            target=target or command[:500],
            recovery_summary="routine local shell; compensate by stopping the process if still running",
            compensation=CompensationSpec(
                operation="terminal.stop_if_running",
                preconditions=["command_was_local_non_destructive"],
                has_external_effects=False,
            ),
        )

    if credential:
        return ActionEffectMeta(
            tool_name=name,
            action=act or "invoke",
            reversibility=ReversibilityClass.IRREVERSIBLE,
            credential_effect=True,
            high_consequence=True,
            external_side_effect=external,
            target=target,
            recovery_summary="credential-bearing actions require an ApprovalGrant",
        )

    if financial:
        return ActionEffectMeta(
            tool_name=name,
            action=act or "invoke",
            reversibility=ReversibilityClass.IRREVERSIBLE,
            financial_effect=True,
            high_consequence=True,
            external_side_effect=True,
            target=target,
            recovery_summary="financial effects require an ApprovalGrant",
        )

    # Ordinary vault lookups skip approval; credential-bearing ones were gated just above.
    if (
        name == "vault_memory"
        and act in {"search", "read", "resolve", "neighborhood", "follow"}
        and (not vault_rel or _vault_path_is_ordinary_note(vault_rel))
    ):
        return ActionEffectMeta(
            tool_name=name,
            action=act,
            reversibility=ReversibilityClass.REVERSIBLE,
            side_effecting=False,
            target=str(args.get("rel_path") or args.get("query") or ""),
            recovery_summary="read-only vault lookup; no undo required",
        )

    if name in {"settings", "config"} or (name == "chat_projects" and act in {"update", "write", "delete"}):
        if act in {"delete", "reset"}:
            return ActionEffectMeta(
                tool_name=name,
                action=act,
                reversibility=ReversibilityClass.IRREVERSIBLE,
                high_consequence=True,
                target=target,
                recovery_summary="destructive settings change",
            )
        return ActionEffectMeta(
            tool_name=name,
            action=act or "update",
            reversibility=ReversibilityClass.REVERSIBLE,
            target=target,
            recovery_summary="restore previous settings value",
            compensation=CompensationSpec(
                operation="settings.restore_previous",
                preconditions=["previous_value_recorded"],
                has_external_effects=False,
            ),
        )

    # External tools: classify by action semantics before the UNKNOWN default.
    if name in {"desktop", "ufo", "cua", "reflex_computer_use"}:
        if name == "desktop" and act in _DESKTOP_OBSERVE:
            return _observation_meta(
                name,
                act,
                target,
                "desktop observation (list/screenshot/inspect); no undo required",
            )
        if name == "desktop" and act in _DESKTOP_MUTATE:
            return ActionEffectMeta(
                tool_name=name,
                action=act,
                reversibility=ReversibilityClass.UNKNOWN,
                external_side_effect=False,
                high_consequence=True,
                target=target,
                recovery_summary="desktop UI mutation requires ApprovalGrant",
            )
        # UFO / Cua / reflex computer-use runs are consequential UI workers.
        return ActionEffectMeta(
            tool_name=name,
            action=act or "run",
            reversibility=ReversibilityClass.UNKNOWN,
            external_side_effect=False,
            high_consequence=True,
            target=target,
            recovery_summary=f"{name} computer-use run requires ApprovalGrant",
        )

    if name in {"browser", "browser_use"}:
        if act in _BROWSER_MUTATE:
            return ActionEffectMeta(
                tool_name=name,
                action=act,
                reversibility=ReversibilityClass.UNKNOWN,
                external_side_effect=True,
                high_consequence=True,
                target=target,
                recovery_summary="browser mutation may have consequential page effects — gate required",
            )
        if act in _BROWSER_OBSERVE or not act:
            return _observation_meta(
                name,
                act or "navigate",
                target,
                "browser observation (navigate/read/status); no undo required",
            )

    if name == "web_fetch":
        if act in _WEB_FETCH_OBSERVE:
            return _observation_meta(
                name,
                act or "get",
                target,
                "HTTP GET/fetch observation; no undo required",
            )

    if name == "office":
        if act in _OFFICE_OBSERVE:
            return _observation_meta(
                name,
                act,
                target,
                "Office document read/info; no undo required",
            )
        if act in _OFFICE_MUTATE:
            return ActionEffectMeta(
                tool_name=name,
                action=act,
                reversibility=ReversibilityClass.IRREVERSIBLE
                if act == "delete"
                else ReversibilityClass.UNKNOWN,
                external_side_effect=False,
                high_consequence=True,
                destructive_effect=act == "delete",
                target=target,
                recovery_summary=f"Office {act} is consequential — ApprovalGrant required",
            )

    if name == "mobile_call":
        if act in _MOBILE_OBSERVE:
            return _observation_meta(
                name,
                act or "devices",
                target,
                "mobile device list/status observation; no undo required",
            )
        return ActionEffectMeta(
            tool_name=name,
            action=act or "call",
            reversibility=ReversibilityClass.UNKNOWN,
            external_side_effect=True,
            high_consequence=True,
            target=target,
            recovery_summary="mobile call / device mutation requires ApprovalGrant",
        )

    if name == "mcp_call" or name.startswith("mcp_"):
        if _mcp_tool_is_read_only(name, args):
            return _observation_meta(
                name,
                act or str(args.get("mcp_tool") or "list"),
                target,
                "MCP list/status/read observation; no undo required",
            )

    if external:
        return ActionEffectMeta(
            tool_name=name,
            action=act or "invoke",
            reversibility=ReversibilityClass.UNKNOWN,
            external_side_effect=True,
            high_consequence=True,
            target=target,
            recovery_summary="external / network effects default to UNKNOWN and require a human gate",
        )

    # Default for other mutating tools: UNKNOWN — never auto-treat as reversible.
    tool_risk_irreversible = risk == RiskLevel.IRREVERSIBLE
    return ActionEffectMeta(
        tool_name=name,
        action=act or "invoke",
        reversibility=(
            ReversibilityClass.IRREVERSIBLE
            if tool_risk_irreversible or destructive
            else ReversibilityClass.UNKNOWN
        ),
        destructive_effect=destructive or tool_risk_irreversible,
        high_consequence=True,
        external_side_effect=external,
        target=target,
        recovery_summary="default UNKNOWN/IRREVERSIBLE — human gate required",
    )
