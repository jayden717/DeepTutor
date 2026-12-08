"""Small live check of model discovery, function calls, and continuation."""
import argparse
from pathlib import Path

import httpx

from family_gateway.storage import read_json, write_json


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    config = read_json(args.state / "config.json")
    base = f"http://{config['host']}:{config['port']}/v1"
    headers = {"Authorization": "Bearer " + config["api_key"]}
    tools = [{"type": "function", "name": "test_addition", "description": "Add two integers for the gateway integration check.", "parameters": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}, "required": ["a", "b"], "additionalProperties": False}, "strict": True}]
    history = [{"role": "user", "content": "Use test_addition to add 2 and 2. After receiving the result reply with 4."}]
    with httpx.Client(timeout=180, trust_env=False, headers=headers) as client:
        models = client.get(base + "/models")
        models.raise_for_status()
        assert config["default_model"] in {item["id"] for item in models.json()["data"]}
        request = {"model": config["default_model"], "input": history, "tools": tools, "tool_choice": {"type": "function", "name": "test_addition"}, "reasoning": {"effort": "low"}}
        response = client.post(base + "/responses", json=request)
        response.raise_for_status()
        output = response.json()["output"]
        call = next(item for item in output if item["type"] == "function_call")
        history.extend(output)
        history.append({"type": "function_call_output", "call_id": call["call_id"], "output": "4"})
        response = client.post(base + "/responses", json={"model": config["default_model"], "input": history, "tools": tools, "tool_choice": "none", "reasoning": {"effort": "low"}})
        response.raise_for_status()
        text = "".join(block.get("text", "") for item in response.json()["output"] if item["type"] == "message" for block in item["content"])
        assert "4" in text
    write_json(args.state / "tool-verification.json", {"models": "passed", "forced_function_call": "passed", "function_result_continuation": "passed"})
    print("Live model discovery, forced tool call, and tool continuation passed.")


if __name__ == "__main__":
    main()
