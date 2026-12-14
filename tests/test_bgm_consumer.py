from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.inference import bgm_consumer as api
from app.inference.request_lease import RequestLease


@pytest.fixture()
def consumer(monkeypatch):
    backend = object.__new__(api.LlamaCppBackend)
    backend._process = SimpleNamespace(pid=123, returncode=None)
    manager = SimpleNamespace(
        backend=backend,
        state=SimpleNamespace(profile="production-text", loaded=True, loading=False,
                              manually_unloaded=False, manages_process=True, pid=123,
                              backend="llama.cpp", host="127.0.0.1", port=8088),
        provider=SimpleNamespace(base_url="http://127.0.0.1:8088/v1", model="local-model"),
        _request_lease=RequestLease(),
        _mark_used=lambda: None,
    )

    async def complete(messages, **kwargs):
        assert manager._request_lease.in_flight
        assert messages[0].content == "Write a title."
        return SimpleNamespace(content="A clear title")

    manager.provider.chat = AsyncMock(side_effect=complete)
    monkeypatch.setattr(api, "MANAGER", manager)
    monkeypatch.setattr(api, "warm_blocked", lambda: False)
    monkeypatch.setenv("ANZU_BGM_TEXT_PROFILE", "production-text")

    def require_test_key(request):
        if request.headers.get("authorization") != "Bearer test-key":
            raise HTTPException(401, "Authentication required")

    monkeypatch.setattr(api, "require_owner_private_key", require_test_key)
    app = FastAPI()
    app.include_router(api.router, prefix="/api/model")
    return manager, TestClient(app, client=("127.0.0.1", 50000)), app


ROOT = "/api/model/consumers/bgm"
KEY = {"authorization": "Bearer test-key"}
MESSAGE = {"messages": [{"role": "user", "content": "Write a title."}]}


def test_bgm_resolves_and_completes_under_the_same_lease(consumer):
    manager, client, _ = consumer
    assert client.get(ROOT + "/profile", headers=KEY).json()["vision"] is False
    response = client.post(ROOT + "/chat/completions", json=MESSAGE, headers=KEY)
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "A clear title"
    assert not manager._request_lease.in_flight


def test_bgm_rejects_missing_auth_and_remote_clients(consumer):
    manager, client, app = consumer
    assert client.post(ROOT + "/chat/completions", json=MESSAGE).status_code == 401
    assert TestClient(app, client=("192.0.2.10", 50000)).get(ROOT + "/profile", headers=KEY).status_code == 403
    manager.provider.chat.assert_not_called()


@pytest.mark.parametrize("changes", [{"stream": True}, {"model": "other-model"}, {"tools": []},
                                   {"messages": [{"role": "user", "content": [{"type": "text", "text": "Hi"}]}]}])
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

