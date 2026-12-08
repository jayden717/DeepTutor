import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from family_gateway.app import create_app, prepare
from family_gateway.auth import AuthStore
from family_gateway.storage import read_json, write_json


@pytest.fixture
def state(tmp_path):
    write_json(tmp_path / "config.json", {
        "api_key": "test-key", "default_model": "gpt-6.2-sol",
        "models": ["gpt-6.2-sol"], "concurrency": 2,
    })
    write_json(tmp_path / "credentials.json", {
        "access_token": "subscription-secret", "refresh_token": "refresh-secret",
        "account_id": "test-owner", "expires_at": time.time() + 3600,
    })
    return tmp_path


def sse(*items):
    return "".join("data: " + json.dumps(item) + "\n\n" for item in items)


def test_request_isolation_and_tool_replay(state):
    config = read_json(state / "config.json")
    felix = {"input": [{"type": "function_call_output", "call_id": "call-felix", "output": "Felix private answer"}], "store": True}
    jayden = {"input": "Jayden private answer"}
    first = prepare(felix, config, [])
    second = prepare(jayden, config, [])
    assert first["prompt_cache_key"] != second["prompt_cache_key"]
    assert "Felix" not in json.dumps(second)
    assert first["input"][0]["call_id"] == "call-felix"
    assert first["store"] is False
    assert felix["store"] is True  # no mutation of the caller's history


def test_key_rejected_before_upstream(state):
    def upstream(_):
        pytest.fail("Unauthenticated request reached upstream")
    with TestClient(create_app(state, httpx.AsyncClient(transport=httpx.MockTransport(upstream)))) as client:
        assert client.get("/v1/models").status_code == 401
        assert client.post("/v1/responses", json={"input": "test"}).status_code == 401


def test_stream_preserves_tools_and_completion(state):
    tool = {"type": "response.output_item.done", "item": {"type": "function_call", "call_id": "call_1", "name": "lookup", "arguments": "{}"}}
    completion = {"type": "response.completed", "response": {"id": "resp_1", "output": [tool["item"]]}}
    def upstream(request):
        assert request.headers["authorization"] == "Bearer subscription-secret"
        assert "test-key" not in request.content.decode()
        return httpx.Response(200, text=sse(tool, completion))
    with TestClient(create_app(state, httpx.AsyncClient(transport=httpx.MockTransport(upstream)))) as client:
        response = client.post("/v1/responses", headers={"Authorization": "Bearer test-key"}, json={"input": "Find something", "stream": True})
        assert response.status_code == 200
        assert "call_1" in response.text
        assert "response.completed" in response.text
        assert "subscription-secret" not in response.text
        assert client.app.state.backend.slots._value == 2


def test_truncated_stream_reports_error_and_releases_slot(state):
    def upstream(_):
        return httpx.Response(200, text=sse({"type": "response.output_text.delta", "delta": "partial"}))
    with TestClient(create_app(state, httpx.AsyncClient(transport=httpx.MockTransport(upstream)))) as client:
        for _ in range(3):
            response = client.post("/v1/responses", headers={"Authorization": "Bearer test-key"}, json={"input": "test", "stream": True})
            assert "upstream_error" in response.text
            assert "response.completed" not in response.text
        assert client.app.state.backend.slots._value == 2


def test_nonstream_returns_final_response_and_rejects_shared_conversation(state):
    def upstream(_):
        return httpx.Response(200, text=sse({"type": "response.completed", "response": {"id": "resp_1", "output": [], "usage": {"total_tokens": 3}}}))
    with TestClient(create_app(state, httpx.AsyncClient(transport=httpx.MockTransport(upstream)))) as client:
        headers = {"Authorization": "Bearer test-key"}
        response = client.post("/v1/responses", headers=headers, json={"input": "test"})
        assert response.json()["usage"]["total_tokens"] == 3
        response = client.post("/v1/responses", headers=headers, json={"input": "test", "previous_response_id": "other-person"})
        assert response.status_code == 400


def test_refresh_runs_once_for_concurrent_requests(state):
    value = read_json(state / "credentials.json")
    write_json(state / "credentials.json", {**value, "expires_at": 0})
    refreshes = []
    async def upstream(request):
        refreshes.append(request)
        await asyncio.sleep(0.02)
        return httpx.Response(200, json={"access_token": "renewed", "refresh_token": "rotated", "expires_in": 3600})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            auth = AuthStore(state, client)
            tokens = await asyncio.gather(auth.token(), auth.token(), auth.token())
            assert all(token["access_token"] == "renewed" for token in tokens)
    asyncio.run(run())
    assert len(refreshes) == 1
    assert read_json(state / "credentials.json")["refresh_token"] == "rotated"


def test_401_refresh_and_retry_once(state):
    calls = []
    def upstream(request):
        calls.append(request.url.path)
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "renewed", "refresh_token": "rotated", "expires_in": 3600})
        if request.headers["authorization"] == "Bearer subscription-secret":
            return httpx.Response(401)
        return httpx.Response(200, text=sse({"type": "response.completed", "response": {"id": "resp_renewed", "output": []}}))
    with TestClient(create_app(state, httpx.AsyncClient(transport=httpx.MockTransport(upstream)))) as client:
        response = client.post("/v1/responses", headers={"Authorization": "Bearer test-key"}, json={"input": "test"})
        assert response.json()["id"] == "resp_renewed"
    assert calls == ["/backend-api/codex/responses", "/oauth/token", "/backend-api/codex/responses"]
