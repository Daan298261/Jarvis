"""Owner-directed coding route with automatic local or Antigravity selection."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

from ..config import AppSettings
from ..engine_mode import model_enabled
from ..policy.computer_permissions import evaluate_permission
from ..providers.base import ChatMessage
from ..agent.worktrees import (
    WorktreeError, current_branch, get_coding_task, get_worktree, listed_worktrees,
)

NEON_MODELS = (
    "gemini-4-neon-medium",
    "gemini-4-neon-high",
    "gemini-4-neon-xhigh",
)
AUTO_MODEL = "auto"
LOCAL_MODEL = "local"
MAX_PROMPT_BYTES = 128000
_SECRET_CONTENT = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|\bgh[pousr]_[A-Za-z0-9]{20,}\b"
    r"|\bAIza[0-9A-Za-z_-]{35}\b|\bxox[baprs]-[0-9A-Za-z-]{15,}\b"
    r"|\bAKIA[0-9A-Z]{16}\b|\bsk-[A-Za-z0-9_\-]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
    r"|\bjarvis_pk_[0-9a-f]{36,}\b|\bBearer\s+[A-Za-z0-9._~+/=-]{20,}"
    r"|\b(?:api[_-]?key|password|passwd|secret|access[_-]?token)\s*[:=]\s*"
    r"[\x22\x27][A-Za-z0-9]{16,}[A-Za-z0-9+/=_-]*[\x22\x27]",
    re.IGNORECASE,
)
MAX_OUTPUT_BYTES = 750000
_SOURCE_PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\/\-]*\Z")
_WINDOWS_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.IGNORECASE)
_SENSITIVE_SEGMENT = re.compile(
    r"(?:^|[-_.])(?:secrets?|credentials?|tokens?|passwd|password|private[-_]?key)(?:[-_.]|$)",
    re.IGNORECASE,
)
_SOURCE_EXTENSIONS = {
    ".js", ".jsx", ".ts", ".tsx", ".cjs", ".mjs", ".cts", ".mts", ".py", ".cs", ".java", ".kt",
    ".go", ".rs", ".rb", ".php", ".swift", ".cpp", ".hpp", ".c", ".h", ".sql", ".css", ".scss",
    ".html", ".vue", ".svelte", ".md",
}
_SUBSCRIPTION_SLOT = threading.BoundedSemaphore(1)
_APPLY_LOCK = threading.Lock()


class AntigravityError(RuntimeError):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status


def _blocked(settings: AppSettings) -> str | None:
    mode = str(settings.execution_mode).strip().lower().replace("_", "-")
    offline = os.getenv("ANZU_OFFLINE", "").strip().lower() in {"1", "true", "yes", "on"}
    if offline or mode in {"offline", "local-only", "grid-down"}:
        return "Offline or local-only mode forbids sending text to Antigravity."
    if not model_enabled(settings):
        return "Generative models are disabled in this ANZU session."
    if evaluate_permission("network.internet").status != "allow":
        return "ANZU's Internet permission does not allow Antigravity."
    return None


def _command() -> tuple[str, str] | None:
    configured = os.getenv("ANZU_ANTIGRAVITY_BRIDGE")
    bridge = Path(configured).expanduser() if configured else (
        Path.home() / "agent-tools" / "antigravity-bridge" / "bridge.mjs"
    )
    if not bridge.is_absolute() or not bridge.is_file() or bridge.suffix.lower() != ".mjs":
        return None
    node = shutil.which("node")
    if not node and os.name == "nt":
        candidate = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "nodejs" / "node.exe"
        if candidate.is_file():
            node = str(candidate)
    if not node or not Path(node).is_absolute():
        return None
    return node, str(bridge.resolve())


def antigravity_status(settings: AppSettings) -> dict[str, Any]:
    blocked = _blocked(settings)
    ready = bool(_command()) and not blocked
    local_ready = bool(model_enabled(settings) and _local_provider())
    return {
        "available": ready,
        "local_available": local_ready,
        "status": "blocked" if blocked else ("configured" if ready else "not_connected"),
        "detail": blocked or (
            "Bridge installed. Google login and quota are checked when you run a task."
            if ready else "Install the local Antigravity bridge on this computer."
        ),
        "models": list(NEON_MODELS),
        "remote": True,
        "automatic": True,
        "billing": "google_antigravity_subscription",
    }


def _invoke(launch: tuple[str, str], args: list[str], payload: bytes) -> dict[str, Any]:
    if not _SUBSCRIPTION_SLOT.acquire(blocking=False):
        raise AntigravityError(409, "An Antigravity request is already in progress.")
    try:
        try:
            proc = subprocess.run(
                [*launch, *args], input=payload, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, timeout=165, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as exc:
            raise AntigravityError(504, "The Antigravity bridge timed out.") from exc
        except OSError as exc:
            raise AntigravityError(503, "Could not start the local Antigravity bridge.") from exc
        if proc.returncode:
            diagnostic = proc.stderr[:4000].decode("utf-8", errors="replace").lower()
            if "quota" in diagnostic or "rate limit" in diagnostic:
                raise AntigravityError(429, "Your Antigravity quota or rate limit was reached.")
            if "sign in" in diagnostic or "authentication" in diagnostic or "log in" in diagnostic:
                raise AntigravityError(503, "Sign in to Antigravity on this computer.")
            raise AntigravityError(502, "Antigravity did not complete the request.")
        if len(proc.stdout) > MAX_OUTPUT_BYTES:
            raise AntigravityError(502, "Antigravity returned too much data.")
        try:
            result = json.loads(proc.stdout)
        except (ValueError, UnicodeError) as exc:
            raise AntigravityError(502, "Antigravity returned an invalid response.") from exc
        if not isinstance(result, dict):
            raise AntigravityError(502, "Antigravity returned an invalid response.")
        return result
    finally:
        _SUBSCRIPTION_SLOT.release()


def _validate_prompt(task: str, settings: AppSettings) -> bytes:
    if not model_enabled(settings):
        raise AntigravityError(403, "Generative models are disabled in this ANZU session.")
    try:
        payload = task.encode("utf-8")
    except UnicodeError as exc:
        raise AntigravityError(400, "The request text is not valid UTF-8.") from exc
    if not task.strip() or "\0" in task or len(payload) > MAX_PROMPT_BYTES:
        raise AntigravityError(400, f"Enter nonempty UTF-8 text up to {MAX_PROMPT_BYTES:,} bytes.")
    return payload


def _check_cloud_content(text: str) -> None:
    if _SECRET_CONTENT.search(text):
        raise AntigravityError(403, "Potential credentials detected. Remove them or select the local model.")


def choose_neon_model(task: str, runtime_policy: str) -> str:
    """Pick a concrete Neon tier for the current coding task, not its history."""
    from .routing import estimate_complexity

    complexity = estimate_complexity(task, "software engineering")
    if runtime_policy == "best-result" and complexity >= 82:
        return NEON_MODELS[2]
    if runtime_policy != "cost-optimized" and complexity >= 58:
        return NEON_MODELS[1]
    return NEON_MODELS[0]


def _cloud_command(settings: AppSettings, runtime_policy: str) -> tuple[str, str]:
    if runtime_policy == "local-only":
        raise AntigravityError(403, "The selected runtime policy stays on this PC.")
    blocked = _blocked(settings)
    if blocked:
        raise AntigravityError(403, blocked)
    command = _command()
    if not command:
        raise AntigravityError(503, "The local Antigravity bridge is not installed.")
    return command


def _local_provider() -> Any | None:
    # Freeze the exact provider before validating its destination. Calling
    # MANAGER.chat after the check would race a profile switch to a remote API.
    from ..inference.manager import MANAGER

    provider = MANAGER.provider
    if not MANAGER.state.loaded or provider is None:
        return None
    try:
        url = urlparse(provider.base_url)
        if url.scheme in {"http", "https"} and url.hostname in {"127.0.0.1", "::1", "localhost"}:
            return provider
    except (AttributeError, ValueError):
        pass
    return None


async def _generate_local(task: str, provider: Any) -> dict[str, Any]:
    try:
        result = await asyncio.wait_for(
            provider.chat([ChatMessage(role="user", content=task)], max_tokens=2048, tools=None,
                          call_deadline_ms=60000, stream_lane="coding"),
            timeout=65,
        )
        answer = result.content
    except Exception as exc:
        raise AntigravityError(503, "The loaded local model did not complete this request.") from exc
    if not isinstance(answer, str) or not answer.strip():
        raise AntigravityError(503, "The loaded local model returned no usable text.")
    return {"model": str(provider.model), "response": answer, "provider": "local"}


async def generate_text(
    task: str, model: str, settings: AppSettings, runtime_policy: str = "local-first",
) -> dict[str, Any]:
    payload = _validate_prompt(task, settings)
    if model not in {*NEON_MODELS, AUTO_MODEL, LOCAL_MODEL}:
        raise AntigravityError(400, "Select Auto, the loaded local model, or a supported Neon model.")
    automatic = model == AUTO_MODEL
    local = _local_provider() if automatic or model == LOCAL_MODEL else None
    local_checked = False
    failure: AntigravityError | None = None

    if model == LOCAL_MODEL or (automatic and runtime_policy != "best-result" and local is not None):
        if local is None:
            raise AntigravityError(503, "No local coding model is loaded on this computer.")
        local_checked = True
        try:
            return await _generate_local(task, local)
        except AntigravityError as exc:
            if not automatic:
                raise
            failure = exc

    if not automatic or runtime_policy != "local-only":
        try:
            launch = _cloud_command(settings, runtime_policy)
            _check_cloud_content(task)
            selected = choose_neon_model(task, runtime_policy) if automatic else model
            result = await asyncio.to_thread(_invoke, launch, ["--text", selected], payload)
            answer = result.get("response")
            if result.get("model") != selected or not isinstance(answer, str) or not answer.strip():
                raise AntigravityError(502, "Neon did not return text for the selected model.")
            return {"model": selected, "response": answer, "provider": "antigravity"}
        except AntigravityError as exc:
            if not automatic:
                raise
            failure = exc

    if local is not None and not local_checked:
        response = await _generate_local(task, local)
        response["fallback"] = True
        return response
    if failure:
        raise failure
    raise AntigravityError(503, "No usable local coding model is loaded; the policy stays on this PC.")


def _scope(task_id: str, files: list[str], new_files: list[str]) -> Path:
    paths = [*files, *new_files]
    if not paths or len(paths) > 12 or len({p.casefold() for p in paths}) != len(paths):
        raise AntigravityError(400, "Name 1 to 12 distinct files.")
    try:
        record = get_coding_task(task_id)
        spec = get_worktree(record.worktree_id)
        target = Path(spec.path).resolve(strict=True)
        source = Path(spec.source_repo).resolve(strict=True)
        known = listed_worktrees(source)
    except (OSError, WorktreeError) as exc:
        raise AntigravityError(404, "ANZU could not find this coding worktree.") from exc
    if (
        record.status != "active" or record.cleaned_up or spec.status != "active"
        or target != Path(record.worktree_path).resolve() or target == source
        or not known or target == known[0] or target not in known
        or spec.branch != record.branch or current_branch(target) != record.branch
    ):
        raise AntigravityError(403, "Select an active isolated ANZU coding task, not the primary checkout.")
    for raw in paths:
        path = PurePosixPath(raw)
        if (
            len(raw) > 200 or not _SOURCE_PATH.fullmatch(raw) or path.as_posix() != raw
            or any(p.startswith(".") or p.endswith(".") or _WINDOWS_DEVICE.match(p)
                   or _SENSITIVE_SEGMENT.search(p) for p in path.parts)
            or path.suffix.lower() not in _SOURCE_EXTENSIONS
        ):
            raise AntigravityError(400, "Only explicitly named project-relative, non-secret source files are accepted.")
        disk_path = target.joinpath(*path.parts)
        if disk_path.is_symlink() or not disk_path.resolve().is_relative_to(target):
            raise AntigravityError(403, "The file resolves outside the isolated worktree.")
        if raw in files and not disk_path.is_file():
            raise AntigravityError(400, "An existing file selected for Antigravity could not be found.")
        if raw in new_files and (disk_path.exists() or not disk_path.parent.is_dir()):
            raise AntigravityError(400, "A new file must not exist and must have an existing parent directory.")
    return target


def _snapshot_cloud_files(
    workspace: Path, files: list[str], new_files: list[str], snapshot: Path,
) -> None:
    """Stage exact checked bytes so a file cannot change before cloud dispatch."""
    try:
        subprocess.run(["git", "init", "--quiet", "--template=", str(snapshot)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise AntigravityError(503, "Could not prepare an isolated Antigravity snapshot.") from exc
    remaining = 32000
    try:
        for name in files:
            path = workspace.joinpath(*PurePosixPath(name).parts)
            if path.is_symlink() or not path.resolve().is_relative_to(workspace):
                raise AntigravityError(403, "A selected file moved outside its worktree.")
            with path.open("rb") as stream:
                raw = stream.read(remaining + 1)
            if len(raw) > remaining:
                raise AntigravityError(400, "Selected files exceed the 32 KB source limit.")
            remaining -= len(raw)
            text = raw.decode("utf-8")
            if "\0" in text:
                raise AntigravityError(400, "Select UTF-8 source files only.")
            _check_cloud_content(text)
            copy = snapshot.joinpath(*PurePosixPath(name).parts)
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(raw)
        for name in new_files:
            snapshot.joinpath(*PurePosixPath(name).parts).parent.mkdir(parents=True, exist_ok=True)
    except (OSError, UnicodeError) as exc:
        raise AntigravityError(400, "Could not safely read the selected UTF-8 files.") from exc


def _invoke_proposal(
    launch: tuple[str, str], task: str, model: str, workspace: Path,
    files: list[str], new_files: list[str],
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="anzu-antigravity-scope-") as directory:
        snapshot = Path(directory)
        _snapshot_cloud_files(workspace, files, new_files, snapshot)
        payload = json.dumps({
            "task": task, "model": model, "workspace": str(snapshot), "files": files, "newFiles": new_files,
        }, ensure_ascii=False).encode("utf-8")
        return _invoke(launch, ["--code-cli"], payload)


async def propose_edits(
    task: str, model: str, settings: AppSettings, *,
    task_id: str, files: list[str], new_files: list[str], runtime_policy: str = "local-first",
) -> dict[str, Any]:
    _validate_prompt(task, settings)
    if model == AUTO_MODEL:
        model = choose_neon_model(task, runtime_policy)
    if model not in NEON_MODELS:
        raise AntigravityError(400, "Select Auto or a supported Neon model for file proposals.")
    if len(task) > 7000:
        raise AntigravityError(400, "File proposal instructions must fit in 7,000 characters.")
    launch = _cloud_command(settings, runtime_policy)
    _check_cloud_content(task)
    workspace = await asyncio.to_thread(_scope, task_id, files, new_files)
    result = await asyncio.to_thread(_invoke_proposal, launch, task, model, workspace, files, new_files)
    edits = result.get("edits")
    summary = result.get("summary")
    if (
        result.get("model") != model or result.get("applied") is not False
        or not isinstance(summary, str) or not isinstance(edits, list) or len(edits) > 12
    ):
        raise AntigravityError(502, "Antigravity did not return a valid unapplied edit proposal.")
    seen: set[str] = set()
    for edit in edits:
        if not isinstance(edit, dict) or "beforeSha256" not in edit or not isinstance(edit.get("content"), str):
            raise AntigravityError(502, "Antigravity returned a malformed edit.")
        path, before = edit.get("path"), edit.get("beforeSha256")
        if not isinstance(path, str) or path in seen or (
            path in new_files and before is not None
        ) or (
            path not in new_files and (
                path not in files or not isinstance(before, str)
                or len(before) != 64 or any(c not in "0123456789abcdef" for c in before)
            )
        ):
            raise AntigravityError(502, "Antigravity proposed an edit outside the approved file scope.")
        seen.add(path)
    return {
        "model": model, "summary": summary, "task_id": task_id, "applied": False,
        "edits": [{key: edit[key] for key in ("path", "beforeSha256", "content")} for edit in edits],
    }


def _apply_edit(task_id: str, file: str, before: str | None, content: str) -> dict[str, Any]:
    """Apply one owner-reviewed edit, only if its source still matches the proposal."""
    try:
        data = content.encode("utf-8")
    except UnicodeError as exc:
        raise AntigravityError(400, "The edited text is not valid UTF-8.") from exc
    if len(data) > 128000 or b"\0" in data:
        raise AntigravityError(400, "The edit is not valid bounded UTF-8 text.")
    if before is not None and (len(before) != 64 or any(c not in "0123456789abcdef" for c in before)):
        raise AntigravityError(400, "The original SHA-256 is invalid.")
    with _APPLY_LOCK:
        target = _scope(task_id, [file] if before else [], [] if before else [file])
        dest = target.joinpath(*PurePosixPath(file).parts)
        temp: str | None = None
        try:
            if before is not None:
                with dest.open("rb") as source:
                    original = source.read(128001)
                if len(original) > 128000 or hashlib.sha256(original).hexdigest() != before:
                    raise AntigravityError(409, "The file changed after Neon read it. Request a fresh proposal.")
            with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as staged:
                temp = staged.name
                staged.write(data)
            if dest.is_symlink() or not dest.resolve().is_relative_to(target):
                raise AntigravityError(409, "The target path changed after the proposal.")
            if before is None:
                # A hard link installs a new file without overwriting a concurrent creation.
                os.link(temp, dest)
            else:
                with dest.open("rb") as source:
                    latest = source.read(128001)
                if hashlib.sha256(latest).hexdigest() != before:
                    raise AntigravityError(409, "The file changed after Neon read it. Request a fresh proposal.")
                shutil.copymode(dest, temp)
                os.replace(temp, dest)
                temp = None
        except FileExistsError as exc:
            raise AntigravityError(409, "The destination already exists. Request a fresh proposal.") from exc
        except OSError as exc:
            raise AntigravityError(409, "Could not write safely to the selected worktree file.") from exc
        finally:
            if temp is not None:
                try:
                    Path(temp).unlink(missing_ok=True)
                except OSError:
                    pass
    return {"task_id": task_id, "path": file, "applied": True, "committed": False}


async def apply_edit(
    task_id: str, file: str, before: str | None, content: str, confirmed: bool
) -> dict[str, Any]:
    if confirmed is not True:
        raise AntigravityError(403, "Confirm the local worktree edit after reviewing the proposal.")
    return await asyncio.to_thread(_apply_edit, task_id, file, before, content)