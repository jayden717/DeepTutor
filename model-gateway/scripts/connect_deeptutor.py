"""Apply configuration through DeepTutor's authenticated settings API.

This local maintenance command requires access to the deployment's administrator
files. Tokens stay in memory and expire after five minutes. The serving gateway
does not read these files or import DeepTutor.
"""
from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import hmac
import json
import time
from pathlib import Path

import httpx

from family_gateway.storage import read_json, write_json

PROFILE_ID = "llm-profile-family-gateway"
MODEL_ID = "llm-model-family-gpt-6-2-sol"


def local_session(data: Path, username: str) -> str:
    user = read_json(data / "system/auth/users.json")[username]
    secret = (data / "system/auth/auth_secret").read_text(encoding="utf-8").strip()
    def encode(value):
        return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).rstrip(b"=")
    payload = {"sub": username, "role": user["role"], "uid": user["id"], "iat": int(time.time()), "exp": int(time.time()) + 300}
    message = encode({"alg": "HS256", "typ": "JWT"}) + b"." + encode(payload)
    signature = base64.urlsafe_b64encode(hmac.new(secret.encode(), message, hashlib.sha256).digest()).rstrip(b"=")
    return (message + b"." + signature).decode()


def apply(data: Path, state: Path, base: str, admin: str, usernames: list[str]):
    config = read_json(state / "config.json")
    gateway_base = f"http://{config['host']}:{config['port']}/v1"
    gateway_headers = {"Authorization": "Bearer " + config["api_key"]}
    with httpx.Client(timeout=60, trust_env=False) as client:
        result = client.get(gateway_base + "/models", headers=gateway_headers)
        result.raise_for_status()
        if config["default_model"] not in {item["id"] for item in result.json()["data"]}:
            raise RuntimeError("The configured model is absent from the live subscription catalog.")
        users = read_json(data / "system/auth/users.json")
        if users[admin]["role"] != "admin":
            raise RuntimeError("A deployment administrator is required.")
        headers = {"Authorization": "Bearer " + local_session(data, admin)}
        original = read_json(data / "user/settings/model_catalog.json")
        proposed = copy.deepcopy(original)
        llm = proposed["services"]["llm"]
        profile = {
            "id": PROFILE_ID, "name": "Family Codex Gateway", "binding": "custom",
            "base_url": gateway_base, "api_key": config["api_key"],
            "api_format": "openai_responses", "wire_api": "responses",
            "models": [{"id": MODEL_ID, "name": "GPT-6.2 Sol · Family Gateway",
                        "model": config["default_model"], "reasoning_effort": "medium",
                        "capabilities": {"vision": True, "reasoning": True}}],
        }
        llm["profiles"] = [p for p in llm["profiles"] if p["id"] != PROFILE_ID] + [profile]
        llm["active_profile_id"] = PROFILE_ID
        llm["active_model_id"] = MODEL_ID
        live_models = read_json(state / "models.json").get("models", [])
        live_model = next((model for model in live_models if model.get("slug") == config["default_model"]), {})
        # DeepTutor 1.7.3's ordinary-user options serialize missing metadata as
        # null, but its reasoning picker expects an array. Supply the upstream
        # catalog's levels through DeepTutor's existing metadata field.
        levels = live_model.get("supported_reasoning_levels") or []
        efforts = [level.get("effort") if isinstance(level, dict) else level for level in levels]
        efforts = list(dict.fromkeys(effort.strip() for effort in efforts if isinstance(effort, str) and effort.strip()))
        if profile["models"][0]["reasoning_effort"] not in efforts:
            raise RuntimeError("The subscription catalog does not support the configured reasoning effort.")
        profile["models"][0]["codex_supported_reasoning_levels"] = efforts
        if live_model.get("context_window"):
            profile["models"][0]["context_window"] = str(live_model["context_window"])
            profile["models"][0]["context_window_source"] = "metadata"
        backup = state / "backups" / time.strftime("%Y%m%d-%H%M%S")
        backup.mkdir(parents=True, exist_ok=False)
        write_json(backup / "catalog.json", original)
        previous_grants = {}
        for username in usernames:
            user = users[username]
            if user["role"] == "admin":
                continue
            response = client.get(f"{base}/api/multi-user/users/{user['id']}/grants", headers=headers)
            response.raise_for_status()
            previous_grants[user["id"]] = response.json()["grant"]
        write_json(backup / "grants.json", previous_grants)
        changed_grants = []
        try:
            response = client.put(base + "/api/settings/catalog", headers=headers, json={"catalog": proposed})
            response.raise_for_status()
            actual = next(p for p in response.json()["catalog"]["services"]["llm"]["profiles"] if p["id"] == PROFILE_ID)
            if actual.get("wire_api") != "responses":
                raise RuntimeError("DeepTutor did not retain Responses API configuration.")
            for user_id, grant in previous_grants.items():
                grant = copy.deepcopy(grant)
                entries = grant.setdefault("models", {}).setdefault("llm", [])
                grant["models"]["llm"] = [item for item in entries if item.get("profile_id") != PROFILE_ID]
                grant["models"]["llm"].append({"profile_id": PROFILE_ID, "model_ids": [MODEL_ID]})
                response = client.put(f"{base}/api/multi-user/users/{user_id}/grants", headers=headers, json={"grant": grant})
                response.raise_for_status()
                changed_grants.append(user_id)
        except Exception:
            for user_id in changed_grants:
                client.put(f"{base}/api/multi-user/users/{user_id}/grants", headers=headers, json={"grant": previous_grants[user_id]}).raise_for_status()
            client.put(base + "/api/settings/catalog", headers=headers, json={"catalog": original}).raise_for_status()
            raise
        for username in usernames:
            response = client.get(base + "/api/settings/llm-options", headers={"Authorization": "Bearer " + local_session(data, username)})
            response.raise_for_status()
            write_json(state / f"verification-{username}.json", response.json())
            print(username, "model authorization verified")
        print("Backup:", backup)
        if not (state / "installation.json").exists():
            write_json(state / "installation.json", {"original_backup": str(backup), "deeptutor_data": str(data), "base_url": base})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--base", default="http://127.0.0.1:8001")
    parser.add_argument("--admin", default="jayden")
    parser.add_argument("--users", nargs="+", default=["felix", "jayden"])
    args = parser.parse_args()
    apply(args.data.resolve(), args.state.resolve(), args.base, args.admin, args.users)
