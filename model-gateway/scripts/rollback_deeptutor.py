"""Remove the gateway configuration while retaining later unrelated settings."""
import argparse
import copy
from pathlib import Path

import httpx

from connect_deeptutor import PROFILE_ID, local_session
from family_gateway.storage import read_json


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--admin", default="jayden")
    args = parser.parse_args()
    installation = read_json(args.state / "installation.json")
    data = Path(installation["deeptutor_data"])
    original = read_json(Path(installation["original_backup"]) / "catalog.json")
    current = read_json(data / "user/settings/model_catalog.json")
    llm = current["services"]["llm"]
    llm["profiles"] = [profile for profile in llm["profiles"] if profile["id"] != PROFILE_ID]
    if llm.get("active_profile_id") == PROFILE_ID:
        for field in ("active_profile_id", "active_model_id"):
            llm[field] = original["services"]["llm"].get(field)
    headers = {"Authorization": "Bearer " + local_session(data, args.admin)}
    base = installation["base_url"]
    with httpx.Client(timeout=30, trust_env=False) as client:
        for user in read_json(data / "system/auth/users.json").values():
            if user["role"] == "admin":
                continue
            url = f"{base}/api/multi-user/users/{user['id']}/grants"
            result = client.get(url, headers=headers)
            result.raise_for_status()
            grant = copy.deepcopy(result.json()["grant"])
            entries = grant.get("models", {}).get("llm", [])
            selected = [entry for entry in entries if entry.get("profile_id") != PROFILE_ID]
            if selected != entries:
                grant["models"]["llm"] = selected
                client.put(url, headers=headers, json={"grant": grant}).raise_for_status()
        client.put(base + "/api/settings/catalog", headers=headers, json={"catalog": current}).raise_for_status()
    print("Gateway profile removed; previous default restored where applicable.")


if __name__ == "__main__":
    main()
