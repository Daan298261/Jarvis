"""Opt-in BGM access to ANZU's existing local inference worker."""
from __future__ import annotations

import asyncio
import os
import time
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from ..auth import require_owner_private_key
from ..inference.backends import LlamaCppBackend
from ..inference.idle_unload import warm_blocked
from ..inference.keep_alive import is_denied
from ..inference.manager import MANAGER
from ..providers.base import ChatMessage

MODEL = "anzu-bgm-text"
_LOCAL = {"127.0.0.1", "::1"}


def _authorize(request: Request) -> None:
    if request.client is None or request.client.host not in _LOCAL:
        raise HTTPException(403, "BGM inference is loopback-only")
    require_owner_private_key(request)


router = APIRouter(prefix="/consumers/bgm", dependencies=[Depends(_authorize)])


class TextMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["system", "user", "assistant"]
    content: Annotated[str, Field(strict=True, min_length=1, max_length=24000)]


class Completion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: Literal["anzu-bgm-text"] = MODEL
    messages: Annotated[list[TextMessage], Field(min_length=1, max_length=24)]
    stream: Literal[False] = False
    max_tokens: Annotated[int, Field(ge=1, le=4096)] = 1024
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None


def _selected():
    approved = os.environ.get("ANZU_BGM_TEXT_PROFILE", "").strip()
    state, provider = MANAGER.state, MANAGER.provider
    if not approved or state.profile != approved:
        raise HTTPException(409, "No approved active BGM text profile")
    if (provider is None or not state.loaded or state.loading or state.manually_unloaded
            or not state.manages_process or not state.pid or state.backend != "llama.cpp" or warm_blocked()):
        raise HTTPException(409, "Approved BGM text profile is not available")
    if not isinstance(MANAGER.backend, LlamaCppBackend) or not MANAGER.backend.owns_running_pid(state.pid):
        raise HTTPException(409, "ANZU does not own the active worker process")
    try:
        url = urlsplit(provider.base_url)
        verified = (
            url.scheme == "http" and url.hostname in _LOCAL
            and url.hostname == state.host and url.port == state.port
            and url.username is None and url.password is None and not url.query and not url.fragment
            and url.path.rstrip("/") == "/v1" and not is_denied(provider.model)
        )
    except (AttributeError, TypeError, ValueError):
        verified = False
    if not verified:
        raise HTTPException(409, "BGM requires an ANZU-owned loopback text model")
    return approved, provider


@router.get("/profile")
async def bgm_profile():
    name, _ = _selected()
    return {"id": MODEL, "profile": name, "text": True, "vision": False, "streaming": False}


@router.post("/chat/completions")
async def bgm_chat_completion(body: Completion):
    if sum(len(message.content) for message in body.messages) > 48000:
        raise HTTPException(413, "BGM request is too large")
    _selected()
    try:
        async with asyncio.timeout(120):
            async with MANAGER._request_lease.shared():
                _, provider = _selected()  # A load or unload may have won the race before acquisition.
                MANAGER._mark_used()
                try:
                    result = await provider.chat(
                        [ChatMessage(role=message.role, content=message.content) for message in body.messages],
                        temperature=body.temperature,
                        max_tokens=body.max_tokens,
                        thinking=False,
                    )
                finally:
                    MANAGER._mark_used()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, "BGM text inference is unavailable") from exc
    return {
        "id": f"chatcmpl-{uuid4().hex}", "object": "chat.completion", "created": int(time.time()),
        "model": MODEL, "choices": [{
            "index": 0, "message": {"role": "assistant", "content": result.content}, "finish_reason": "stop",
        }],
    }

