"""Opt-in BGM access to ANZU-owned local inference profiles (consumer token only)."""
from __future__ import annotations

import asyncio
import os
import secrets
import time
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..auth import extract_key_from_request, get_effective_private_key, verify_key
from ..config import load_settings
from ..inference.backends import LlamaCppBackend
from ..inference.idle_unload import warm_blocked
from ..inference.keep_alive import is_denied
from ..inference.loaded_models import LOADED, OLLAMA
from ..inference.manager import MANAGER
from ..providers.base import ChatMessage, ModelProvider

CapabilityId = Literal["text", "vision", "tagging"]

CAPABILITIES: dict[str, dict[str, Any]] = {
    "text": {
        "id": "anzu-bgm-text",
        "env": "ANZU_BGM_TEXT_PROFILE",
        "label": "text/script",
        "vision": False,
        "streaming": False,
    },
    "vision": {
        "id": "anzu-bgm-vision",
        "env": "ANZU_BGM_VISION_PROFILE",
        "label": "vision/QA",
        "vision": True,
        "streaming": False,
    },
    "tagging": {
        "id": "anzu-bgm-tagging",
        "env": "ANZU_BGM_TAGGING_PROFILE",
        "label": "tagging",
        "vision": False,
        "streaming": False,
    },
}

_LOCAL = {"127.0.0.1", "::1", "localhost"}
_CONSUMER_ENV = "ANZU_BGM_CONSUMER_TOKEN"
# Tracks which BGM capability last asked ANZU to load a given LOADED ledger key, so unload stays scoped.
_BGM_LOADS: dict[str, str] = {}


def consumer_token() -> str:
    return os.environ.get(_CONSUMER_ENV, "").strip()


def _authorize(request: Request) -> None:
    if request.client is None or request.client.host not in _LOCAL:
        raise HTTPException(403, "BGM inference is loopback-only")
    expected = consumer_token()
    if not expected:
        raise HTTPException(403, "BGM consumer token is not configured")
    provided = extract_key_from_request(request)
    if not provided:
        raise HTTPException(401, "BGM consumer token required")
    owner = get_effective_private_key(load_settings())
    if owner and verify_key(provided, owner):
        raise HTTPException(403, "Owner token is not accepted on BGM consumer routes")
    if not secrets.compare_digest(provided, expected):
        raise HTTPException(401, "Valid BGM consumer token required")


router = APIRouter(prefix="/consumers/bgm", dependencies=[Depends(_authorize)])


class TextPart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["text"]
    text: Annotated[str, Field(strict=True, min_length=1, max_length=24000)]


class ImageUrl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: Annotated[str, Field(strict=True, min_length=1, max_length=6_000_000)]


class ImagePart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["image_url"]
    image_url: ImageUrl


class TextMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["system", "user", "assistant"]
    content: Annotated[str, Field(strict=True, min_length=1, max_length=24000)]


class VisionMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["system", "user", "assistant"]
    content: str | list[TextPart | ImagePart]

    @field_validator("content")
    @classmethod
    def _bounded(cls, value: str | list[TextPart | ImagePart]):
        if isinstance(value, str):
            if not (1 <= len(value) <= 24000):
                raise ValueError("text content length out of bounds")
            return value
        if not value or len(value) > 16:
            raise ValueError("vision content parts out of bounds")
        return value


class Completion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str | None = None
    messages: Annotated[list[TextMessage], Field(min_length=1, max_length=24)]
    stream: Literal[False] = False
    max_tokens: Annotated[int, Field(ge=1, le=4096)] = 1024
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None


class VisionCompletion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str | None = None
    messages: Annotated[list[VisionMessage], Field(min_length=1, max_length=24)]
    stream: Literal[False] = False
    max_tokens: Annotated[int, Field(ge=1, le=4096)] = 1024
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None


def _approved(capability: str) -> str:
    meta = CAPABILITIES.get(capability)
    if meta is None:
        raise HTTPException(404, "Unknown BGM capability")
    return os.environ.get(str(meta["env"]), "").strip()


def _loopback_provider(provider: Any, host: str, port: int) -> bool:
    try:
        url = urlsplit(provider.base_url)
        return (
            url.scheme == "http"
            and (url.hostname or "") in _LOCAL
            and (url.hostname or "") in {host, "localhost"}
            and url.port == port
            and url.username is None
            and url.password is None
            and not url.query
            and not url.fragment
            and url.path.rstrip("/") == "/v1"
            and not is_denied(provider.model)
        )
    except (AttributeError, TypeError, ValueError):
        return False


def _manager_slot(capability: str, approved: str) -> tuple[str, Any] | None:
    state, provider = MANAGER.state, MANAGER.provider
    if not approved or state.profile != approved:
        return None
    if (
        provider is None
        or not state.loaded
        or state.loading
        or state.manually_unloaded
        or warm_blocked()
    ):
        return None
    needs_vision = bool(CAPABILITIES[capability]["vision"])
    if needs_vision and not state.vision_loaded:
        return None
    if state.manages_process:
        if (
            not state.pid
            or state.backend != "llama.cpp"
            or not isinstance(MANAGER.backend, LlamaCppBackend)
            or not MANAGER.backend.owns_running_pid(state.pid)
        ):
            return None
        if not _loopback_provider(provider, state.host, state.port):
            return None
        return approved, provider
    # Shared Ollama / remote OpenAI-compatible worker already attached to MANAGER.
    if state.backend not in {"ollama", "remote", "lmstudio", "openai-compat"}:
        return None
    if not _loopback_provider(provider, state.host, state.port):
        return None
    return approved, provider


def _ollama_slot(approved: str) -> tuple[str, Any] | None:
    """Reuse an ANZU-ledger Ollama model already resident on loopback — never pull."""
    if not approved or is_denied(approved):
        return None
    entry = LOADED.match(OLLAMA, [approved])
    if entry is None:
        return None
    port = int(entry.port or 11434)
    provider = ModelProvider(
        base_url=f"http://127.0.0.1:{port}/v1",
        api_key="local",
        model=entry.model,
        timeout=180,
    )
    if not _loopback_provider(provider, "127.0.0.1", port):
        return None
    return approved, provider


def _selected(capability: str) -> tuple[str, Any]:
    approved = _approved(capability)
    if not approved:
        raise HTTPException(409, f"No approved BGM {capability} profile")
    found = _manager_slot(capability, approved) or _ollama_slot(approved)
    if found is None:
        raise HTTPException(409, f"Approved BGM {capability} profile is not available")
    return found


def _capability_status(capability: str) -> dict[str, Any]:
    meta = CAPABILITIES[capability]
    approved = _approved(capability)
    available = False
    reason = "profile not configured"
    active = None
    if approved:
        reason = "approved profile is not loaded"
        try:
            name, provider = _selected(capability)
            available = True
            reason = "ready"
            active = {"profile": name, "model": getattr(provider, "model", None)}
        except HTTPException as exc:
            reason = str(exc.detail)
    return {
        "capability": capability,
        "label": meta["label"],
        "id": meta["id"],
        "profile_env": meta["env"],
        "profile": approved or None,
        "available": available,
        "reason": reason,
        "active": active,
        "text": not meta["vision"],
        "vision": bool(meta["vision"]),
        "streaming": False,
        "download": False,
        "cloud": False,
    }


def _to_chat_messages(messages: list[Any]) -> list[ChatMessage]:
    out: list[ChatMessage] = []
    for message in messages:
        content = message.content
        if isinstance(content, list):
            parts: list[dict[str, Any]] = []
            for part in content:
                if part.type == "text":
                    parts.append({"type": "text", "text": part.text})
                else:
                    parts.append({"type": "image_url", "image_url": {"url": part.image_url.url}})
            out.append(ChatMessage(role=message.role, content=parts))
        else:
            out.append(ChatMessage(role=message.role, content=content))
    return out


def _content_size(messages: list[Any]) -> int:
    total = 0
    for message in messages:
        content = message.content
        if isinstance(content, str):
            total += len(content)
            continue
        for part in content:
            if part.type == "text":
                total += len(part.text)
            else:
                total += len(part.image_url.url)
    return total


async def _complete(capability: str, messages: list[Any], *, temperature: float | None, max_tokens: int) -> dict[str, Any]:
    if _content_size(messages) > 48000:
        raise HTTPException(413, "BGM request is too large")
    _selected(capability)
    model_id = CAPABILITIES[capability]["id"]
    try:
        async with asyncio.timeout(120):
            async with MANAGER._request_lease.shared():
                _, provider = _selected(capability)
                MANAGER._mark_used()
                try:
                    result = await provider.chat(
                        _to_chat_messages(messages),
                        temperature=temperature,
                        max_tokens=max_tokens,
                        thinking=False,
                    )
                finally:
                    MANAGER._mark_used()
                    model = str(getattr(provider, "model", "") or "")
                    if model:
                        LOADED.touch(OLLAMA, model)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, f"BGM {capability} inference is unavailable") from exc
    return {
        "id": f"chatcmpl-{uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model_id,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": result.content},
            "finish_reason": "stop",
        }],
    }


@router.get("/capabilities")
async def list_capabilities():
    return {"capabilities": [_capability_status(name) for name in CAPABILITIES]}


@router.get("/capabilities/{capability}")
async def get_capability(capability: CapabilityId):
    return _capability_status(capability)


@router.get("/profile")
async def bgm_profile():
    """Backward-compatible text profile probe used by Studio."""
    status = _capability_status("text")
    if not status["available"]:
        raise HTTPException(409, status["reason"])
    return {
        "id": status["id"],
        "profile": status["profile"],
        "text": True,
        "vision": False,
        "streaming": False,
    }


@router.post("/chat/completions")
async def bgm_chat_completion(body: Completion):
    if body.model not in {None, CAPABILITIES["text"]["id"]}:
        raise HTTPException(422, "BGM text route only serves anzu-bgm-text")
    return await _complete("text", body.messages, temperature=body.temperature, max_tokens=body.max_tokens)


@router.post("/capabilities/{capability}/chat/completions")
async def capability_chat_completion(capability: CapabilityId, request: Request):
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(422, "JSON object required")
    if capability == "vision":
        body = VisionCompletion.model_validate(payload)
        expected = CAPABILITIES["vision"]["id"]
    else:
        body = Completion.model_validate(payload)
        expected = CAPABILITIES[capability]["id"]
    if body.model not in {None, expected}:
        raise HTTPException(422, f"BGM {capability} route only serves {expected}")
    return await _complete(capability, body.messages, temperature=body.temperature, max_tokens=body.max_tokens)


@router.post("/capabilities/{capability}/load")
async def load_capability(capability: CapabilityId):
    """Ensure the approved profile is resident. Never downloads, never calls cloud, never starts duplicates."""
    approved = _approved(capability)
    if not approved:
        raise HTTPException(409, f"No approved BGM {capability} profile")
    if is_denied(approved):
        raise HTTPException(409, "This model is denied for ANZU-managed loads")

    # Already available — no restart, no switch.
    try:
        name, provider = _selected(capability)
        return {
            "ok": True,
            "capability": capability,
            "profile": name,
            "model": getattr(provider, "model", None),
            "action": "already_loaded",
            "download": False,
            "cloud": False,
        }
    except HTTPException:
        pass

    async with MANAGER._request_lease.exclusive() as acquired:
        if not acquired:
            raise HTTPException(409, "ANZU is busy; load refused during active jobs")
        # Re-check after acquiring exclusive — another path may have won.
        try:
            name, provider = _selected(capability)
            return {
                "ok": True,
                "capability": capability,
                "profile": name,
                "model": getattr(provider, "model", None),
                "action": "already_loaded",
                "download": False,
                "cloud": False,
            }
        except HTTPException:
            pass

        from .idle_unload import IDLE_UNLOAD
        from .profiles import declared_profiles

        settings = load_settings()
        needs_vision = bool(CAPABILITIES[capability]["vision"])
        known = {profile.name for profile in declared_profiles()}
        # Prefer attaching the configured MANAGER profile when it matches the approval.
        if settings.inference.profile == approved or approved in known:
            try:
                IDLE_UNLOAD.explicit_load()
                state = await MANAGER.load(settings, profile_name=approved, vision=True if needs_vision else None)
            except Exception as exc:
                # Missing weights / unavailable backend — refuse without download or cloud fallback.
                raise HTTPException(409, f"BGM {capability} load refused without download or cloud: {exc}") from exc
            if state.profile != approved or not state.loaded:
                raise HTTPException(409, "BGM load did not activate the approved profile")
            if needs_vision and not state.vision_loaded:
                raise HTTPException(409, "Approved vision profile loaded without vision projector")
            _BGM_LOADS[capability] = approved
            return {
                "ok": True,
                "capability": capability,
                "profile": approved,
                "model": getattr(MANAGER.provider, "model", None),
                "action": "loaded",
                "download": False,
                "cloud": False,
            }

        # Ollama shared profile: only load a model already present; never pull.
        from .model_launch import ModelStart
        from .ollama_runtime import _model_present
        from .running_models import RUNNING_MODELS

        try:
            await RUNNING_MODELS.scan(force=True)
            profiles = (await RUNNING_MODELS.profiles())["profiles"]
            profile = next((row for row in profiles if row["id"] == approved or row.get("model") == approved), None)
            if profile is None:
                raise HTTPException(409, "Approved Ollama/vision profile is not installed; pull is refused")
            if profile["backend"] != "ollama":
                raise HTTPException(409, "BGM consumer load only auto-starts shared Ollama profiles")
            server = next((s for s in RUNNING_MODELS.inventory if s["port"] == profile["port"]), None)
            available = [p.get("name") for p in (server or {}).get("available_models", [])]
            if server is None or not _model_present(available, profile["model"]):
                raise HTTPException(409, "Approved Ollama model is not downloaded; pull is refused")
            # Duplicate worker guard is inside start_model / _launch_profile.
            result = await RUNNING_MODELS.start_model(
                ModelStart(profile_id=profile["id"], confirm=True, confirm_over_budget=False),
                preview=False,
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(409, f"BGM {capability} load refused: {exc}") from exc
        _BGM_LOADS[capability] = profile["model"]
        return {
            "ok": True,
            "capability": capability,
            "profile": approved,
            "model": profile["model"],
            "action": "loaded",
            "download": False,
            "cloud": False,
            "running": result.get("start"),
        }


@router.post("/capabilities/{capability}/unload")
async def unload_capability(capability: CapabilityId):
    """Release a BGM-requested residency. Refuses during active jobs; never touches denied models."""
    approved = _approved(capability)
    if not approved:
        raise HTTPException(409, f"No approved BGM {capability} profile")
    if is_denied(approved):
        raise HTTPException(409, "This model is denied for ANZU-managed unload")

    async with MANAGER._request_lease.exclusive() as acquired:
        if not acquired:
            raise HTTPException(409, "ANZU is busy; unload refused during active jobs")

        tracked = _BGM_LOADS.get(capability)
        # Manager-owned llama.cpp slot only when this capability loaded it (or it matches approval).
        if MANAGER.state.loaded and MANAGER.state.profile == approved and MANAGER.state.manages_process:
            if tracked not in {None, approved} and tracked != approved:
                raise HTTPException(409, "BGM did not load this manager profile")
            await MANAGER.unload()
            _BGM_LOADS.pop(capability, None)
            return {"ok": True, "capability": capability, "action": "unloaded", "profile": approved}

        entry = LOADED.match(OLLAMA, [approved, tracked or ""])
        if entry is None:
            _BGM_LOADS.pop(capability, None)
            return {"ok": True, "capability": capability, "action": "already_clear", "profile": approved}

        from .running_models import RUNNING_MODELS, unload_native

        await RUNNING_MODELS.scan(force=True)
        row = next(
            (
                item
                for item in RUNNING_MODELS.rows
                if item.get("backend") == "ollama" and item.get("model") in entry.ids()
            ),
            None,
        )
        if row is None:
            LOADED.forget(entry)
            _BGM_LOADS.pop(capability, None)
            return {"ok": True, "capability": capability, "action": "already_clear", "profile": approved}
        if not row.get("can_stop"):
            raise HTTPException(409, "Shared worker cannot be unloaded safely from BGM")
        await unload_native(row)
        _BGM_LOADS.pop(capability, None)
        return {"ok": True, "capability": capability, "action": "unloaded", "profile": approved, "model": row.get("model")}
