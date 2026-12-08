from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from .auth import AuthStore, GatewayError
from .storage import read_json, write_json

UPSTREAM = "https://chatgpt.com/backend-api/codex"
LOG = logging.getLogger("family_gateway")


async def events(response: httpx.Response):
    """Parse SSE frames across arbitrary TCP chunk boundaries."""
    data: list[str] = []
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif not line and data:
            raw = "\n".join(data)
            data.clear()
            if raw != "[DONE]":
                yield json.loads(raw)
    if data and "\n".join(data) != "[DONE]":
        yield json.loads("\n".join(data))


def frame(event: dict) -> bytes:
    return ("event: " + event.get("type", "message") + "\ndata: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode()


def prepare(body: dict, config: dict, models: list[dict]) -> dict:
    model = body.get("model", config["default_model"])
    if model not in config["models"]:
        raise GatewayError("This model is not enabled on the gateway.", 400)
    if body.get("previous_response_id") or body.get("conversation"):
        raise GatewayError("Send full input history. Server-side conversations are disabled.", 400)
    if not isinstance(body.get("input"), (str, list)):
        raise GatewayError("input must be a string or an array.", 400)
    payload = copy.deepcopy(body)
    # Codex accepts the Responses conversation/tool protocol, with these transport defaults.
    for key in ("max_output_tokens", "temperature", "top_p", "stream_options", "background", "metadata", "user", "safety_identifier", "previous_response_id", "conversation"):
        payload.pop(key, None)
    payload.update(model=model, store=False, stream=True)
    payload["instructions"] = payload.get("instructions") or ""
    payload.setdefault("parallel_tool_calls", True)
    payload.setdefault("text", {"verbosity": "medium"})
    if isinstance(payload["input"], str):
        payload["input"] = [{"role": "user", "content": payload["input"]}]
    include = list(payload.get("include") or [])
    if "reasoning.encrypted_content" not in include:
        include.append("reasoning.encrypted_content")
    payload["include"] = include
    # Each request has its own routing identity. No shared conversation/cache state is retained.
    payload["prompt_cache_key"] = str(uuid.uuid4())
    reasoning = payload.get("reasoning") or {}
    if reasoning.get("effort") in {"none", "minimal"}:
        record = next((item for item in models if item.get("slug") == model), {})
        levels = [item.get("effort") for item in record.get("supported_reasoning_levels", [])]
        if levels and reasoning["effort"] not in levels:
            reasoning["effort"] = levels[0]
            payload["reasoning"] = reasoning
    return payload


class Backend:
    def __init__(self, state: Path, config: dict, client: httpx.AsyncClient):
        self.state, self.config, self.client = state, config, client
        self.auth = AuthStore(state, client)
        self.slots = asyncio.Semaphore(config.get("concurrency", 2))
        self.models: list[dict] = []
        cache = state / "models.json"
        if cache.exists():
            self.models = read_json(cache).get("models", [])

    async def headers(self, rejected: str | None = None) -> dict:
        credential = await self.auth.token(rejected)
        return {
            "Authorization": "Bearer " + credential["access_token"],
            "chatgpt-account-id": credential["account_id"],
            "OpenAI-Beta": "responses=experimental", "originator": "codex_cli_rs",
            "User-Agent": "family-model-gateway/0.1.0", "Accept": "text/event-stream",
        }

    async def refresh_models(self):
        version = self.config.get("codex_client_version")
        if not version:
            version_file = self.state / "client-version.json"
            cached = read_json(version_file) if version_file.exists() else {}
            version = cached.get("version", "0.153.4")
            if time.time() - cached.get("checked_at", 0) > 86400:
                try:
                    metadata = await self.client.get("https://registry.npmjs.org/@openai/codex/latest", timeout=5)
                    if metadata.status_code == 200 and len(metadata.content) < 65536:
                        candidate = metadata.json().get("version", "")
                        if re.fullmatch(r"\d+\.\d+\.\d+", candidate):
                            version = candidate
                            write_json(version_file, {"version": version, "checked_at": time.time()})
                except (httpx.HTTPError, ValueError):
                    LOG.warning("Using cached Codex catalog client version.")
        headers = await self.headers()
        response = await self.client.get(UPSTREAM + "/models", headers=headers, params={
            "client_version": version
        })
        if response.status_code == 401:
            headers = await self.headers(headers["Authorization"][7:])
            response = await self.client.get(UPSTREAM + "/models", headers=headers, params={
                "client_version": version
            })
        if response.status_code != 200:
            raise GatewayError(f"Codex model discovery returned HTTP {response.status_code}.", 503)
        self.models = response.json().get("models", [])
        write_json(self.state / "models.json", {"models": self.models, "updated_at": time.time()})

    async def open(self, payload: dict) -> httpx.Response:
        LOG.info("request=%s model=%s started", payload["prompt_cache_key"], payload["model"])
        headers = await self.headers()
        headers["session-id"] = payload["prompt_cache_key"]
        request = self.client.build_request("POST", UPSTREAM + "/responses", headers=headers, json=payload)
        response = await self.client.send(request, stream=True)
        if response.status_code == 401:
            await response.aclose()
            headers.update(await self.headers(headers["Authorization"][7:]))
            request = self.client.build_request("POST", UPSTREAM + "/responses", headers=headers, json=payload)
            response = await self.client.send(request, stream=True)
        if response.status_code != 200:
            status = response.status_code
            LOG.warning("request=%s upstream_http=%s", payload["prompt_cache_key"], status)
            await response.aclose()
            raise GatewayError(f"Codex returned HTTP {status}.", status if status in (400, 403, 429) else 502)
        return response


def create_app(state: Path, client: httpx.AsyncClient | None = None) -> FastAPI:
    config = read_json(state / "config.json")

    @asynccontextmanager
    async def lifespan(app):
        connection = client or httpx.AsyncClient(timeout=httpx.Timeout(180, connect=20), follow_redirects=False)
        app.state.backend = Backend(state, config, connection)
        yield
        if client is None:
            await connection.aclose()

    app = FastAPI(title="Family Model Gateway", docs_url=None, redoc_url=None, lifespan=lifespan)

    @app.exception_handler(GatewayError)
    async def gateway_error(_, error):
        return JSONResponse({"error": {"message": str(error), "type": "gateway_error"}}, status_code=error.status)

    @app.exception_handler(httpx.HTTPError)
    async def network_error(_, error):
        LOG.warning("Upstream transport failure: %s", type(error).__name__)
        return JSONResponse({"error": {"message": "Codex is temporarily unreachable.", "type": "upstream_error"}}, status_code=502)

    async def authorize(request: Request):
        expected = "Bearer " + config["api_key"]
        if not secrets.compare_digest(request.headers.get("authorization", ""), expected):
            raise GatewayError("Invalid gateway API key.", 401)

    @app.get("/healthz")
    async def health():
        return {"status": "ok", "service": "family-model-gateway", "version": "0.1.0", "connected": (state / "credentials.json").exists()}

    @app.get("/v1/models", dependencies=[Depends(authorize)])
    async def models(request: Request):
        backend = request.app.state.backend
        await backend.refresh_models()
        available = {item.get("slug") for item in backend.models}
        return {"object": "list", "data": [{"id": model, "object": "model", "created": 0, "owned_by": "local-gateway"} for model in config["models"] if model in available]}

    @app.post("/v1/responses", dependencies=[Depends(authorize)])
    async def responses(request: Request):
        content = bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content) > 32 * 1024 * 1024:
                raise GatewayError("Request exceeds 32 MiB.", 413)
        try:
            body = json.loads(content)
        except ValueError:
            raise GatewayError("Request body must be JSON.", 400)
        if not isinstance(body, dict):
            raise GatewayError("Request body must be an object.", 400)
        backend = request.app.state.backend
        payload = prepare(body, config, backend.models)
        try:
            await asyncio.wait_for(backend.slots.acquire(), timeout=30)
        except TimeoutError:
            raise GatewayError("Gateway is busy. Retry shortly.", 429)
        try:
            upstream = await backend.open(payload)
        except BaseException:
            backend.slots.release()
            raise

        released = False

        async def release():
            nonlocal released
            if released:
                return
            released = True
            try:
                await upstream.aclose()
            finally:
                backend.slots.release()

        async def stream():
            completed = False
            try:
                async for event in events(upstream):
                    event_type = event.get("type", "")
                    if event_type in {"response.completed", "response.incomplete"}:
                        completed = True
                        LOG.info("request=%s completed", payload["prompt_cache_key"])
                    if event_type in {"response.failed", "error"}:
                        raise GatewayError("Codex could not complete this response.")
                    yield frame(event)
                if not completed:
                    raise GatewayError("Codex stream ended before completion.")
            except (GatewayError, httpx.HTTPError, ValueError) as error:
                LOG.warning("Response stream failed: %s", type(error).__name__)
                yield frame({"type": "error", "error": {"type": "upstream_error", "message": "Codex response interrupted. Retry this turn."}})
            finally:
                await release()

        if body.get("stream", False):
            return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"}, background=BackgroundTask(release))
        try:
            async for event in events(upstream):
                if event.get("type") in {"response.completed", "response.incomplete"}:
                    return JSONResponse(event["response"])
                if event.get("type") in {"response.failed", "error"}:
                    raise GatewayError("Codex could not complete this response.")
            raise GatewayError("Codex stream ended before completion.")
        finally:
            await release()

    return app
