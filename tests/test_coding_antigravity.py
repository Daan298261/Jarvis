from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.coding import antigravity as neon
from app.config import AppSettings


@pytest.fixture
def enable_bridge(monkeypatch):
    monkeypatch.delenv("ANZU_OFFLINE", raising=False)
    monkeypatch.setattr(neon, "_command", lambda: ("node.exe", "C:/isolated/bridge.mjs"))


def test_catalog_is_explicit_and_offline_blocks_before_any_external_call(enable_bridge, monkeypatch):
    status = neon.antigravity_status(AppSettings())
    assert status["available"] and status["remote"] and not status["automatic"]
    assert status["models"] == list(neon.NEON_MODELS)
    with pytest.raises(neon.AntigravityError, match="Offline or local-only"):
        neon._authorize("test", neon.NEON_MODELS[0], True, AppSettings(execution_mode="local_only"))
    with pytest.raises(neon.AntigravityError, match="Generative models are disabled"):
        neon._authorize("test", neon.NEON_MODELS[0], True, AppSettings(engine_mode="reflex_only"))
    monkeypatch.setenv("ANZU_OFFLINE", "true")
    assert neon.antigravity_status(AppSettings())["status"] == "blocked"


@pytest.mark.asyncio
async def test_text_sends_only_current_explicit_prompt(enable_bridge, monkeypatch):
    calls = []

    def invoke(launch, args, data):
        calls.append((args, data))
        return {"model": neon.NEON_MODELS[0], "response": "ok"}

    monkeypatch.setattr(neon, "_invoke", invoke)
    with pytest.raises(neon.AntigravityError) as no_consent:
        await neon.generate_text("unapproved", neon.NEON_MODELS[0], False, AppSettings())
    assert no_consent.value.status == 403
    with pytest.raises(neon.AntigravityError):
        await neon.generate_text("é" * 64001, neon.NEON_MODELS[0], True, AppSettings())
    assert not calls
    assert (await neon.generate_text("one code snippet: é", neon.NEON_MODELS[0], True, AppSettings()))["response"] == "ok"
    assert calls == [(["--text", neon.NEON_MODELS[0]], "one code snippet: é".encode("utf-8"))]


@pytest.fixture
def worktree(tmp_path, monkeypatch):
    source, work = tmp_path / "source", tmp_path / "work"
    source.mkdir()
    work.mkdir()
    (work / "selected.py").write_bytes(b"x = 1\n")
    spec = SimpleNamespace(path=str(work), source_repo=str(source), branch="candidate", status="active")
    record = SimpleNamespace(
        status="active", worktree_id="registered", cleaned_up=False, worktree_path=str(work), branch="candidate",
    )
    monkeypatch.setattr(neon, "get_coding_task", lambda task: record)
    monkeypatch.setattr(neon, "get_worktree", lambda wid: spec)
    monkeypatch.setattr(neon, "listed_worktrees", lambda src: [source, work])
    monkeypatch.setattr(neon, "current_branch", lambda src: "candidate")
    return work


@pytest.mark.asyncio
async def test_only_named_worktree_files_proposed_and_explicitly_applied(worktree, enable_bridge, monkeypatch):
    original = hashlib.sha256(b"x = 1\n").hexdigest()
    sent = []

    def invoke(launch, args, data):
        sent.append((args, json.loads(data)))
        return {
            "summary": "Change x", "applied": False, "model": neon.NEON_MODELS[0],
            "edits": [{"path": "selected.py", "beforeSha256": original, "content": "x = 2\n"}],
        }

    monkeypatch.setattr(neon, "_invoke", invoke)
    for invalid in ("../outside.py", ".git/config", ".env.local", "C:/outside.py"):
        with pytest.raises(neon.AntigravityError):
            await neon.propose_edits("change it", neon.NEON_MODELS[0], True, AppSettings(),
                                    task_id="registered", files=[invalid], new_files=[])
    assert not sent
    proposed = await neon.propose_edits("change it", neon.NEON_MODELS[0], True, AppSettings(),
                                        task_id="registered", files=["selected.py"], new_files=["new.py"])
    assert proposed["applied"] is False
    assert sent[0][0] == ["--code-cli"]
    assert sent[0][1]["workspace"] == str(worktree)
    assert sent[0][1]["files"] == ["selected.py"]
    assert (worktree / "selected.py").read_bytes() == b"x = 1\n"
    with pytest.raises(neon.AntigravityError) as not_approved:
        await neon.apply_edit("registered", "selected.py", original, "x = 2\n", False)
    assert not_approved.value.status == 403
    assert (await neon.apply_edit("registered", "selected.py", original, "x = 2\n", True))["applied"]
    with pytest.raises(neon.AntigravityError) as stale:
        await neon.apply_edit("registered", "selected.py", original, "x = 3\n", True)
    assert stale.value.status == 409
    assert (worktree / "selected.py").read_bytes() == b"x = 2\n"
    assert (await neon.apply_edit("registered", "new.py", None, "x = 1\n", True))["applied"]
    assert (worktree / "new.py").read_bytes() == b"x = 1\n"


def test_api_requires_owner_key_and_explicit_consent(enable_bridge, monkeypatch):
    from app.main import app

    settings = AppSettings(auth_token="synthetic-owner-key")
    monkeypatch.setattr("app.auth.load_settings", lambda: settings)
    monkeypatch.setattr("app.api.coding.load_settings", lambda: settings)
    monkeypatch.setattr(neon, "_invoke", lambda launch, args, prompt: {
        "model": neon.NEON_MODELS[0], "response": prompt.decode(),
    })
    client = TestClient(app)
    assert client.get("/api/coding/antigravity").json()["automatic"] is False
    post = "/api/coding/antigravity/generate"
    assert client.post(post, json={"prompt": "sanity"}).status_code == 401
    headers = {"X-Jarvis-Key": "synthetic-owner-key"}
    assert client.post(post, headers=headers, json={"prompt": "sanity"}).status_code == 403
    local_only = {"prompt": "sanity", "consent_send_to_google": True, "runtime_policy": "local-only"}
    assert client.post(post, headers=headers, json=local_only).status_code == 403
    assert client.post("/api/coding/antigravity/propose", headers=headers,
                       json={**local_only, "task_id": "not-read"}).status_code == 403
    response = client.post(post, headers=headers, json={"prompt": "sanity", "consent_send_to_google": True})
    assert response.status_code == 200 and response.json()["response"] == "sanity"