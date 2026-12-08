from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from .storage import read_json, write_json

CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
TOKEN_URL = "https://auth.openai.com/oauth/token"


class GatewayError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


def claims(token: str) -> dict:
    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (ValueError, IndexError):
        return {}


def credentials_from(payload: dict, previous: dict | None = None) -> dict:
    previous = previous or {}
    token = payload.get("access_token")
    if not token:
        raise GatewayError("Codex returned no access token.")
    decoded = claims(token)
    identity = decoded.get("https://api.openai.com/auth", {})
    id_claims = claims(payload.get("id_token", ""))
    account = identity.get("chatgpt_account_id") or id_claims.get(
        "https://api.openai.com/auth", {}
    ).get("chatgpt_account_id") or previous.get("account_id")
    if not account:
        raise GatewayError("Codex account identity is missing.")
    if previous.get("account_id") and account != previous["account_id"]:
        raise GatewayError("Codex account changed during renewal.", 409)
    return {
        "access_token": token,
        "refresh_token": payload.get("refresh_token") or previous.get("refresh_token"),
        "account_id": account,
        "expires_at": decoded.get("exp") or time.time() + int(payload.get("expires_in", 3600)),
    }


class AuthStore:
    """One refresh owner per gateway process. The listener uses one worker."""

    def __init__(self, state: Path, client: httpx.AsyncClient):
        self.path = state / "credentials.json"
        self.client = client
        self.lock = asyncio.Lock()

    async def token(self, rejected_token: str | None = None) -> dict:
        async with self.lock:
            if not self.path.exists():
                raise GatewayError("Run family-gateway login to connect Codex.", 503)
            value = read_json(self.path)
            if value.get("refresh_rejected"):
                raise GatewayError("Codex login expired. Run family-gateway login again.", 503)
            needs_refresh = value["expires_at"] <= time.time() + 90
            if rejected_token == value["access_token"]:
                needs_refresh = True
            if not needs_refresh:
                return value
            response = await self.client.post(TOKEN_URL, json={
                "client_id": CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": value["refresh_token"],
            })
            if response.status_code in (400, 401, 403):
                error = response.json().get("error", {})
                code = error.get("code", error.get("type")) if isinstance(error, dict) else error
                if code in {"invalid_grant", "refresh_token_reused", "refresh_token_expired", "refresh_token_invalidated"}:
                    write_json(self.path, {**value, "refresh_rejected": True})
                raise GatewayError("Codex renewal was rejected. Sign in again if it persists.", 503)
            if response.status_code != 200:
                raise GatewayError("Codex renewal is temporarily unavailable.", 503)
            renewed = credentials_from(response.json(), value)
            current = read_json(self.path)
            if current["access_token"] != value["access_token"]:
                return current
            write_json(self.path, renewed)
            return renewed


def login(state: Path) -> None:
    """An independent PKCE login, avoiding shared rotating refresh tokens."""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    nonce = secrets.token_urlsafe(32)
    callback: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            valid = parsed.path == "/auth/callback" and secrets.compare_digest(
                query.get("state", [""])[0], nonce
            )
            if not valid:
                self.send_error(400)
                return
            callback.update({key: values[0] for key, values in query.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("授权已收到，可以返回 DeepTutor。".encode())

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 1457), Handler)
    server.timeout = 1
    redirect = "http://localhost:1457/auth/callback"
    url = "https://auth.openai.com/oauth/authorize?" + urlencode({
        "response_type": "code", "client_id": CLIENT_ID,
        "redirect_uri": redirect, "scope": "openid profile email offline_access",
        "code_challenge": challenge, "code_challenge_method": "S256",
        "state": nonce, "originator": "codex_cli_rs", "codex_cli_simplified_flow": "true",
        "id_token_add_organizations": "true",
    })
    write_json(state / "pending-login.json", {"url": url, "expires_at": time.time() + 600})
    print("Open this URL in your browser to sign in:\n" + url, flush=True)
    deadline = time.time() + 600
    try:
        while not callback and time.time() < deadline:
            server.handle_request()
        if not callback.get("code"):
            raise GatewayError("Login expired or was declined.")
        with httpx.Client(timeout=30) as client:
            response = client.post(TOKEN_URL, data={
                "grant_type": "authorization_code", "code": callback["code"],
                "redirect_uri": redirect, "client_id": CLIENT_ID, "code_verifier": verifier,
            })
        if response.status_code != 200:
            raise GatewayError(f"Codex login exchange failed (HTTP {response.status_code}).")
        write_json(state / "credentials.json", credentials_from(response.json()))
        print("Codex login saved to the gateway private store.", flush=True)
    finally:
        server.server_close()
        (state / "pending-login.json").unlink(missing_ok=True)
