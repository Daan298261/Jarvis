from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.inference import bgm_consumer as api
from app.inference.loaded_models import LOADED, OLLAMA
from app.inference.request_lease import RequestLease


@pytest.fixture()
def consumer(monkeypatch):
    api._BGM_LOADS.clear()
    LOADED.clear()
    backend = object.__new__(api.LlamaCppBackend)
    backend._process = SimpleNamespace(pid=123, returncode=None)
    manager = SimpleNamespace(
        backend=backend,
        state=SimpleNamespace(
            profile="production-text",
            loaded=True,
            loading=False,
            manually_unloaded=False,
            manages_process=True,
            pid=123,
            backend="llama.cpp",
            host="127.0.0.1",
            port=8088,
            vision_loaded=False,
        ),
        provider=SimpleNamespace(base_url="http://127.0.0.1:8088/v1", model="local-model"),
        _request_lease=RequestLease(),
        _mark_used=lambda: None,
        load=AsyncMock(),
        unload=AsyncMock(),
    )

    async def complete(messages, **kwargs):
        assert manager._request_lease.in_flight
        first = messages[0].content
        if isinstance(first, list):
            assert first[0]["type"] == "text"
        else:
            assert first == "Write a title."
        return SimpleNamespace(content="A clear title")

    manager.provider.chat = AsyncMock(side_effect=complete)
    monkeypatch.setattr(api, "MANAGER", manager)
    monkeypatch.setattr(api, "warm_blocked", lambda: False)
    monkeypatch.setattr(api, "get_effective_private_key", lambda _=None: "owner-secret")
    monkeypatch.setattr(api, "load_settings", lambda: SimpleNamespace())
    monkeypatch.setenv("ANZU_BGM_CONSUMER_TOKEN", "consumer-token")
    monkeypatch.setenv("ANZU_BGM_TEXT_PROFILE", "production-text")
    monkeypatch.delenv("ANZU_BGM_VISION_PROFILE", raising=False)
    monkeypatch.delenv("ANZU_BGM_TAGGING_PROFILE", raising=False)

    app = FastAPI()
    app.include_router(api.router, prefix="/api/model")
    return manager, TestClient(app, client=("127.0.0.1", 50000)), app


ROOT = "/api/model/consumers/bgm"
KEY = {"authorization": "Bearer consumer-token"}
OWNER = {"authorization": "Bearer owner-secret"}
MESSAGE = {"messages": [{"role": "user", "content": "Write a title."}]}


def test_bgm_resolves_and_completes_under_the_same_lease(consumer):
    manager, client, _ = consumer
    assert client.get(ROOT + "/profile", headers=KEY).json()["vision"] is False
    response = client.post(ROOT + "/chat/completions", json=MESSAGE, headers=KEY)
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "A clear title"
    assert not manager._request_lease.in_flight


def test_bgm_rejects_owner_token_missing_auth_and_remote_clients(consumer):
    manager, client, app = consumer
    assert client.post(ROOT + "/chat/completions", json=MESSAGE).status_code == 401
    assert client.post(ROOT + "/chat/completions", json=MESSAGE, headers=OWNER).status_code == 403
    assert TestClient(app, client=("192.0.2.10", 50000)).get(ROOT + "/profile", headers=KEY).status_code == 403
    manager.provider.chat.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        {"stream": True},
        {"model": "other-model"},
        {"tools": []},
        {"messages": [{"role": "user", "content": [{"type": "text", "text": "Hi"}]}]},
    ],
)
def test_bgm_only_accepts_bounded_plain_text(consumer, changes):
    manager, client, _ = consumer
    assert client.post(ROOT + "/chat/completions", json={**MESSAGE, **changes}, headers=KEY).status_code == 422
    manager.provider.chat.assert_not_called()


def test_bgm_fails_closed_for_model_state_and_nonlocal_provider(consumer):
    manager, client, _ = consumer
    manager.state.manually_unloaded = True
    assert client.post(ROOT + "/chat/completions", json=MESSAGE, headers=KEY).status_code == 409
    manager.state.manually_unloaded = False
    manager.provider.base_url = "https://example.org/v1"
    assert client.post(ROOT + "/chat/completions", json=MESSAGE, headers=KEY).status_code == 409
    manager.provider.chat.assert_not_called()


def test_capabilities_list_vision_unavailable_without_side_effects(consumer, monkeypatch):
    manager, client, _ = consumer
    pulls = []
    monkeypatch.setattr(api, "_ollama_slot", lambda approved: pulls.append(approved) or None)
    payload = client.get(ROOT + "/capabilities", headers=KEY).json()
    by_name = {row["capability"]: row for row in payload["capabilities"]}
    assert by_name["text"]["available"] is True
    assert by_name["vision"]["available"] is False
    assert by_name["vision"]["download"] is False
    assert by_name["vision"]["cloud"] is False
    assert by_name["tagging"]["available"] is False
    assert pulls == []
    manager.provider.chat.assert_not_called()


def test_unavailable_vision_chat_refuses_without_download_or_cloud(consumer, monkeypatch):
    manager, client, _ = consumer
    monkeypatch.setenv("ANZU_BGM_VISION_PROFILE", "vision-qa")
    side_effects = {"download": 0, "cloud": 0, "switch": 0}

    def fake_load(*_a, **_k):
        side_effects["download"] += 1
        raise AssertionError("load must not run during chat refusal")

    monkeypatch.setattr(manager, "load", AsyncMock(side_effect=fake_load))
    response = client.post(
        ROOT + "/capabilities/vision/chat/completions",
        json={
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": "Describe"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,aa"}},
                ],
            }],
        },
        headers=KEY,
    )
    assert response.status_code == 409
    assert side_effects == {"download": 0, "cloud": 0, "switch": 0}
    manager.provider.chat.assert_not_called()


def test_shared_ollama_tagging_worker_and_safe_refusal(consumer, monkeypatch):
    manager, client, _ = consumer
    monkeypatch.setenv("ANZU_BGM_TAGGING_PROFILE", "tag-model")
    LOADED.record(OLLAMA, "tag-model", port=11434)
    shared = SimpleNamespace(base_url="http://127.0.0.1:11434/v1", model="tag-model")
    shared.chat = AsyncMock(return_value=SimpleNamespace(content='{"tags":["noir"]}'))

    def slot(approved):
        if approved != "tag-model":
            return None
        return approved, shared

    monkeypatch.setattr(api, "_ollama_slot", slot)
    # Text still uses the manager worker; tagging uses the shared Ollama slot.
    text = client.post(ROOT + "/chat/completions", json=MESSAGE, headers=KEY)
    tagged = client.post(
        ROOT + "/capabilities/tagging/chat/completions",
        json=MESSAGE,
        headers=KEY,
    )
    assert text.status_code == 200
    assert tagged.status_code == 200
    assert tagged.json()["model"] == "anzu-bgm-tagging"
    assert tagged.json()["choices"][0]["message"]["content"] == '{"tags":["noir"]}'
    assert shared.chat.await_count == 1
    manager.provider.chat.assert_awaited()

    monkeypatch.setenv("ANZU_BGM_TAGGING_PROFILE", "missing-model")
    LOADED.clear()
    refused = client.post(
        ROOT + "/capabilities/tagging/chat/completions",
        json=MESSAGE,
        headers=KEY,
    )
    assert refused.status_code == 409


def test_load_already_ready_and_busy_refuse(consumer, monkeypatch):
    manager, client, _ = consumer
    ready = client.post(ROOT + "/capabilities/text/load", headers=KEY)
    assert ready.status_code == 200
    assert ready.json()["action"] == "already_loaded"
    assert ready.json()["download"] is False

    monkeypatch.setenv("ANZU_BGM_VISION_PROFILE", "vision-qa")
    manager.state.vision_loaded = False
    manager.state.profile = "other"

    class BusyLease:
        @property
        def in_flight(self):
            return True

        def shared(self):
            raise AssertionError("shared lease should not run")

        def exclusive(self):
            class _Ctx:
                async def __aenter__(self):
                    return False

                async def __aexit__(self, *args):
                    return False

            return _Ctx()

    manager._request_lease = BusyLease()
    busy = client.post(ROOT + "/capabilities/vision/load", headers=KEY)
    assert busy.status_code == 409
    assert "busy" in busy.json()["detail"].lower() or "active" in busy.json()["detail"].lower()


def test_unload_clears_bgm_tracked_manager_profile(consumer):
    manager, client, _ = consumer
    api._BGM_LOADS["text"] = "production-text"
    response = client.post(ROOT + "/capabilities/text/unload", headers=KEY)
    assert response.status_code == 200
    assert response.json()["action"] == "unloaded"
    manager.unload.assert_awaited()
    assert "text" not in api._BGM_LOADS
