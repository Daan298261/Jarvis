"""Explicit, owner-directed Antigravity provider; never an automatic fallback."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import threading
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

from ..config import AppSettings
from ..engine_mode import model_enabled
from ..agent.worktrees import (
    WorktreeError, current_branch, get_coding_task, get_worktree, listed_worktrees,
)

NEON_MODELS = (
    "gemini-4-neon-medium",
    "gemini-4-neon-high",
    "gemini-4-neon-xhigh",
)
MAX_PROMPT_BYTES = 128000
MAX_OUTPUT_BYTES = 750000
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
    return {
        "available": ready,
        "status": "blocked" if blocked else ("configured" if ready else "not_connected"),
        "detail": blocked or (
            "Bridge installed. Google login and quota are checked when you run a task."
            if ready else "Install the local Antigravity bridge on this computer."
        ),
        "models": list(NEON_MODELS),
        "remote": True,
        "automatic": False,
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


def _authorize(task: str, model: str, consent: bool, settings: AppSettings) -> tuple[tuple[str, str], bytes]:
    blocked = _blocked(settings)
    if blocked:
        raise AntigravityError(403, blocked)
    if consent is not True:
        raise AntigravityError(403, "Confirm that the selected contents may be sent to Google.")
    if model not in NEON_MODELS:
        raise AntigravityError(400, "Select a supported Gemini 4 Neon model.")
    try:
        payload = task.encode("utf-8")
    except UnicodeError as exc:
        raise AntigravityError(400, "The request text is not valid UTF-8.") from exc
    if not task.strip() or "\0" in task or len(payload) > MAX_PROMPT_BYTES:
        raise AntigravityError(400, f"Enter nonempty UTF-8 text up to {MAX_PROMPT_BYTES:,} bytes.")
    command = _command()
    if not command:
        raise AntigravityError(503, "The local Antigravity bridge is not installed.")
    return command, payload


async def generate_text(task: str, model: str, consent: bool, settings: AppSettings) -> dict[str, Any]:
    launch, payload = _authorize(task, model, consent, settings)
    result = await asyncio.to_thread(_invoke, launch, ["--text", model], payload)
    answer = result.get("response")
    if result.get("model") != model or not isinstance(answer, str) or not answer.strip():
        raise AntigravityError(502, "Neon did not return text for the selected model.")
    return {"model": model, "response": answer}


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
    forbidden = {".git", ".env", ".ssh", ".npmrc", ".pypirc", "credentials", "secrets"}
    for raw in paths:
        path = PurePosixPath(raw)
        if (
            not raw or len(raw) > 240 or path.is_absolute() or path.as_posix() != raw
            or any(ord(c) < 32 or c in '<>:"|?*' for c in raw)
            or "\\" in raw or any(p in {"..", "."} for p in path.parts)
            or any(p.lower() in forbidden or p.lower().startswith(".env.") for p in path.parts)
            or path.suffix.lower() in {".pem", ".key", ".pfx", ".p12", ".kdbx"}
        ):
            raise AntigravityError(400, "Only explicitly named project-relative, non-secret files are accepted.")
        disk_path = target.joinpath(*path.parts)
        if disk_path.is_symlink() or not disk_path.resolve().is_relative_to(target):
            raise AntigravityError(403, "The file resolves outside the isolated worktree.")
        if raw in files and not disk_path.is_file():
            raise AntigravityError(400, "An existing file selected for Antigravity could not be found.")
        if raw in new_files and (disk_path.exists() or not disk_path.parent.is_dir()):
            raise AntigravityError(400, "A new file must not exist and must have an existing parent directory.")
    return target


async def propose_edits(
    task: str, model: str, consent: bool, settings: AppSettings, *,
    task_id: str, files: list[str], new_files: list[str],
) -> dict[str, Any]:
    launch, _ = _authorize(task, model, consent, settings)
    workspace = await asyncio.to_thread(_scope, task_id, files, new_files)
    payload = json.dumps({
        "task": task, "model": model, "workspace": str(workspace), "files": files, "newFiles": new_files,
    }, ensure_ascii=False).encode("utf-8")
    result = await asyncio.to_thread(_invoke, launch, ["--code-cli"], payload)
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