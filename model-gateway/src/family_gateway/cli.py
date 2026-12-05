from __future__ import annotations

import argparse
import logging
import secrets
from pathlib import Path

import uvicorn

from .auth import GatewayError, login
from .storage import read_json, write_json


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description="Independent local Codex model gateway")
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("command", choices=["init", "login", "serve", "status"])
    args = parser.parse_args()
    state = args.state.resolve()
    if args.command == "init":
        if (state / "config.json").exists():
            print("Gateway is already initialized.")
            return
        write_json(state / "config.json", {
            "host": "127.0.0.1", "port": 8791,
            "api_key": secrets.token_urlsafe(48), "default_model": "gpt-6.2-sol",
            "models": ["gpt-6.2-sol"], "concurrency": 2,
            "codex_client_version": "",
        })
        print("Initialized gateway configuration.")
    elif args.command == "login":
        try:
            login(state)
        except GatewayError as error:
            raise SystemExit(str(error))
    elif args.command == "serve":
        from .app import create_app
        config = read_json(state / "config.json")
        uvicorn.run(create_app(state), host=config["host"], port=config["port"], workers=1, access_log=False)
    else:
        print("Configured:", (state / "config.json").exists())
        print("Codex connected:", (state / "credentials.json").exists())


if __name__ == "__main__":
    main()
