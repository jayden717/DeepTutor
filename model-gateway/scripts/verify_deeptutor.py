"""Exercise the real authenticated chat endpoint and cross-account isolation."""
from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from pathlib import Path

import httpx
from websockets.asyncio.client import connect

from connect_deeptutor import MODEL_ID, PROFILE_ID, local_session
from family_gateway.storage import write_json


async def chat(base: str, token: str, username: str):
    marker = "gateway-check-" + username + "-" + uuid.uuid4().hex[:8]
    url = base.replace("http://", "ws://").replace("https://", "wss://") + "/ws"
    result = {"username": username, "marker": marker, "events": [], "session_id": None}
    async with connect(url, additional_headers={"Cookie": "dt_token=" + token}, proxy=None, max_size=8 * 1024 * 1024) as socket:
        await socket.send(json.dumps({
            "type": "start_turn", "protocol_version": "2.0",
            "client_submission_id": uuid.uuid4().hex,
            "content": "网关联调测试。请只回复标记 " + marker + "，然后给出 2+2 的结果。",
            "capability": "chat", "tools": [], "workspace_id": None,
        }, ensure_ascii=False))
        async with asyncio.timeout(180):
            async for raw in socket:
                event = json.loads(raw)
                result["events"].append(event)
                if event.get("session_id"):
                    result["session_id"] = event["session_id"]
                if event.get("type") != "content":
                    print(username, event.get("type"), flush=True)
                if event.get("type") == "protocol_error":
                    raise RuntimeError(event.get("message", "Chat protocol error"))
                if event.get("type") in {"done", "turn_completed", "turn_failed"}:
                    break
    return result


async def verify(data: Path, state: Path, base: str, models_only: bool = False):
    tokens = {name: local_session(data, name) for name in ("felix", "jayden")}
    async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
        for name, token in tokens.items():
            response = await client.get(base + "/api/settings/llm-options", headers={"Authorization": "Bearer " + token})
            response.raise_for_status()
            option = next((item for item in response.json().get("options", [])
                           if item.get("profile_id") == PROFILE_ID and item.get("model_id") == MODEL_ID), None)
            if option is None:
                raise RuntimeError(name + " cannot select the gateway model.")
            levels = option.get("supported_reasoning_efforts")
            if not isinstance(levels, list) or not levels or not all(isinstance(level, str) for level in levels):
                raise RuntimeError(name + " has missing reasoning metadata that can crash the model picker.")
            if option.get("reasoning_effort") not in levels:
                raise RuntimeError(name + " has an unsupported default reasoning effort.")
            print(name, "model picker metadata verified", flush=True)
    if models_only:
        return
    results = await asyncio.gather(*(chat(base, token, name) for name, token in tokens.items()))
    write_json(state / "live-chat-events.json", {"results": results})
    for result in results:
        errors = [event for event in result["events"] if event.get("type") == "error"]
        done = next((event for event in result["events"] if event.get("type") == "done"), {})
        if errors or done.get("metadata", {}).get("status") != "completed":
            raise RuntimeError(result["username"] + " did not complete the model response.")
        answer = "".join(str(event.get("content", "")) for event in result["events"] if event.get("type") == "content")
        if result["marker"] not in answer:
            raise RuntimeError(result["username"] + " did not receive the expected model answer.")
        calls = done.get("metadata", {}).get("usage_summary", {}).get("call_details", [])
        if not calls or any(call.get("model") != "gpt-6.2-sol" or call.get("provider") != "custom" for call in calls):
            raise RuntimeError("The chat did not use the configured gateway model.")
    async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
        for result in results:
            name, session_id = result["username"], result["session_id"]
            if not session_id:
                raise RuntimeError("DeepTutor did not return a session identity.")
            own = await client.get(base + "/api/sessions/" + session_id, headers={"Authorization": "Bearer " + tokens[name]})
            own.raise_for_status()
            other_name = "jayden" if name == "felix" else "felix"
            other = await client.get(base + "/api/sessions/" + session_id, headers={"Authorization": "Bearer " + tokens[other_name]})
            if other.status_code not in (403, 404):
                raise RuntimeError("A conversation was readable from the other account.")
            result["cross_account_http"] = other.status_code
            result["saved_session"] = own.json()
            if result["marker"] not in own.text:
                raise RuntimeError("The verification message was not persisted.")
            other_marker = next(item["marker"] for item in results if item["username"] == other_name)
            if other_marker in own.text:
                raise RuntimeError("The other account's test content appeared in this session.")
        write_json(state / "live-verification.json", {"results": results})
        for result in results:
            response = await client.delete(base + "/api/sessions/" + result["session_id"], headers={"Authorization": "Bearer " + tokens[result["username"]]})
            response.raise_for_status()
    print("Both account sessions persisted independently; cross-account access denied.")
    print("Verification conversations moved to DeepTutor's recycle bin.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--base", default="http://127.0.0.1:8001")
    parser.add_argument("--models-only", action="store_true", help="Check model-picker metadata without sending a model request.")
    args = parser.parse_args()
    asyncio.run(verify(args.data, args.state, args.base, args.models_only))
