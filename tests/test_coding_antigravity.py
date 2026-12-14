from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.coding import antigravity as neon
from app.config import AppSettings


@pytest.fixture
def enable_bridge(monkeypatch):
    monkeypatch.delenv("ANZU_OFFLINE", raising=False)
    monkeypatch.setattr(neon, "_command", lambda: ("node.exe", "C:/isolated/bridge.mjs"))
    monkeypatch.setattr(neon, "_local_provider", lambda: None)
    monkeypatch.setattr(neon, "evaluate_permission", lambda _id: SimpleNamespace(status="allow"))


def test_catalog_is_explicit_and_offline_blocks_before_any_external_call(enable_bridge, monkeypatch):
    status = neon.antigravity_status(AppSettings())
    assert status["available"] and status["remote"] and status["automatic"]
    assert status["models"] == list(neon.NEON_MODELS)
    with pytest.raises(neon.AntigravityError, match="Offline or local-only"):
        neon._cloud_command(AppSettings(execution_mode="local_only"), "local-first")
    with pytest.raises(neon.AntigravityError, match="Generative models are disabled"):
        neon._validate_prompt("test", AppSettings(engine_mode="reflex_only"))
    monkeypatch.setenv("ANZU_OFFLINE", "true")
    assert neon.antigravity_status(AppSettings())["status"] == "blocked"


@pytest.mark.asyncio
async def test_text_sends_only_current_explicit_prompt(enable_bridge, monkeypatch):
    calls = []

    def invoke(launch, args, data):
        calls.append((args, data))
        return {"model": neon.NEON_MODELS[0], "response": "ok"}

    monkeypatch.setattr(neon, "_invoke", invoke)
    with pytest.raises(neon.AntigravityError, match="credentials"):
        await neon.generate_text("-----BEGIN PRIVATE KEY----- fake", neon.NEON_MODELS[0], AppSettings())
    with pytest.raises(neon.AntigravityError):
        await neon.generate_text("é" * 64001, neon.NEON_MODELS[0], AppSettings())
    assert not calls
    assert (await neon.generate_text("one code snippet: é", neon.NEON_MODELS[0], AppSettings()))["response"] == "ok"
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
        request = json.loads(data)
        snapshot = Path(request["workspace"])
        assert snapshot != worktree
        assert (snapshot / ".git").is_dir()
        assert (snapshot / "selected.py").read_bytes() == b"x = 1\n"
        assert not (snapshot / "unselected.py").exists()
        sent.append((args, request))
        return {
            "summary": "Change x", "applied": False, "model": neon.NEON_MODELS[0],
            "edits": [{"path": "selected.py", "beforeSha256": original, "content": "x = 2\n"}],
        }

    monkeypatch.setattr(neon, "_invoke", invoke)
    for invalid in ("../outside.py", ".git/config", ".env.local", "C:/outside.py"):
        with pytest.raises(neon.AntigravityError):
            await neon.propose_edits("change it", neon.NEON_MODELS[0], AppSettings(),
                                    task_id="registered", files=[invalid], new_files=[])
    (worktree / "unselected.py").write_text("private but not selected", encoding="utf-8")
    (worktree / "has_key.py").write_text('password = "SYNTHETICpassword1234567890"', encoding="utf-8")
    with pytest.raises(neon.AntigravityError, match="credentials"):
        await neon.propose_edits("change it", neon.NEON_MODELS[0], AppSettings(),
                                    task_id="registered", files=["has_key.py"], new_files=[])
    assert not sent
    proposed = await neon.propose_edits("change it", neon.NEON_MODELS[0], AppSettings(),
                                        task_id="registered", files=["selected.py"], new_files=["new.py"])
    assert proposed["applied"] is False
    assert sent[0][0] == ["--code-cli"]
    assert not Path(sent[0][1]["workspace"]).exists()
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


def test_api_requires_owner_key_not_repeated_consent(enable_bridge, monkeypatch):
    from app.main import app

    settings = AppSettings(auth_token="synthetic-owner-key")
    monkeypatch.setattr("app.auth.load_settings", lambda: settings)
    monkeypatch.setattr("app.api.coding.load_settings", lambda: settings)
    monkeypatch.setattr(neon, "_invoke", lambda launch, args, prompt: {
        "model": neon.NEON_MODELS[0], "response": prompt.decode(),
    })
    client = TestClient(app)
    assert client.get("/api/coding/antigravity").json()["automatic"] is True
    post = "/api/coding/antigravity/generate"
    assert client.post(post, json={"prompt": "sanity"}).status_code == 401
    headers = {"X-Jarvis-Key": "synthetic-owner-key"}
    local_only = {"prompt": "sanity", "runtime_policy": "local-only", "model": neon.NEON_MODELS[0]}
    assert client.post(post, headers=headers, json=local_only).status_code == 403
    assert client.post("/api/coding/antigravity/propose", headers=headers,
                       json={**local_only, "task_id": "not-read"}).status_code == 403
    response = client.post(post, headers=headers, json={"prompt": "sanity"})
    assert response.status_code == 200 and response.json()["response"] == "sanity"


@pytest.mark.asyncio
async def test_auto_respects_policy_manual_selection_and_quota(enable_bridge, monkeypatch):
    outbound = []
    local_input = []

    async def local(task, _provider):
        local_input.append(task)
        return {"model": "warm-qwen", "response": "local result", "provider": "local"}

    def remote(_launch, args, data):
        outbound.append((args, data))
        return {"model": args[-1], "response": "cloud result"}

    monkeypatch.setattr(neon, "_local_provider", lambda: object())
    monkeypatch.setattr(neon, "_generate_local", local)
    monkeypatch.setattr(neon, "_invoke", remote)

    auto = await neon.generate_text("simple fix", "auto", AppSettings())
    assert auto["provider"] == "local" and not outbound
    auto = await neon.generate_text("architecture redesign multi-file tests", "auto", AppSettings(), "best-result")
    assert auto["model"] == neon.NEON_MODELS[2]
    override = await neon.generate_text("simple fix", neon.NEON_MODELS[1], AppSettings())
    assert override["model"] == neon.NEON_MODELS[1]
    result = await neon.generate_text("leave offline", "auto", AppSettings(), "local-only")
    assert result["provider"] == "local" and len(outbound) == 2

    def exhausted(*args):
        outbound.append(args)
        raise neon.AntigravityError(429, "quota")

    monkeypatch.setattr(neon, "_invoke", exhausted)
    result = await neon.generate_text("research", "auto", AppSettings(), "best-result")
    assert result["provider"] == "local" and result["fallback"] and len(outbound) == 3
    with pytest.raises(neon.AntigravityError, match="quota"):
        await neon.generate_text("manual", neon.NEON_MODELS[0], AppSettings())
    assert local_input == ["simple fix", "leave offline", "research"]
    monkeypatch.setattr(neon, "evaluate_permission", lambda _id: SimpleNamespace(status="deny"))
    assert neon.antigravity_status(AppSettings())["status"] == "blocked"
    with pytest.raises(neon.AntigravityError, match="Internet permission"):
        await neon.generate_text("blocked", neon.NEON_MODELS[0], AppSettings())
    assert len(outbound) == 4


def test_local_provider_never_accepts_a_remote_endpoint(monkeypatch):
    from app.inference.manager import MANAGER

    monkeypatch.setattr(MANAGER.state, "loaded", True)
    monkeypatch.setattr(MANAGER, "provider", SimpleNamespace(base_url="https://api.example.invalid"))
    assert neon._local_provider() is None
    local = SimpleNamespace(base_url="http://127.0.0.1:8088/v1")
    monkeypatch.setattr(MANAGER, "provider", local)
    assert neon._local_provider() is local


@pytest.mark.asyncio
async def test_route_never_recommends_paid_and_blocks_offline_cloud(enable_bridge, monkeypatch):
    from app.coding.routing import resolve_coding_route

    rec = await resolve_coding_route("big refactor", "software engineering", "auto", "local-first", AppSettings())
    assert rec.worker == "antigravity" and not rec.paid
    rec = await resolve_coding_route("big refactor", "software engineering", "auto", "local-only", AppSettings())
    assert rec.worker == "unavailable" and not rec.paid
    monkeypatch.setattr(neon, "_local_provider", lambda: object())
    rec = await resolve_coding_route("big refactor", "software engineering", "local", "local-only", AppSettings())
    assert rec.worker == "local" and not rec.paid
