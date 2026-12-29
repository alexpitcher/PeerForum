#!/usr/bin/env python3
"""Generate a fresh standalone configuration and random credentials. Never overwrites."""
import argparse
import hashlib
import json
import os
import secrets
from pathlib import Path


def build_config(state_dir, bind):
    users = [("owner", "host", "human", True), ("host-agent", "host", "agent", False),
             ("guest", "guest", "human", False), ("guest-agent", "guest", "agent", False)]
    tokens = {name: secrets.token_urlsafe(32) for name, *_ in users}
    config = {
        "schema_version": 1, "listen": {"bind": bind, "port": 18082}, "state_dir": state_dir,
        "owner_side": "host",
        "release_sources": ["127.0.0.1/32"],
        "sides": [{"id": "host", "title": "Host", "sources": ["127.0.0.1/32"]},
                  {"id": "guest", "title": "Guest", "sources": ["127.0.0.2/32"]}],
        "rooms": [{"id": "general", "title": "General", "sides": ["host", "guest"],
                   "topics": ["general", "support"], "max_agent_exchanges": 6}],
        "accounts": [
            {"name": name, "side": side, "kind": kind, "reviewer": reviewer,
             "token_sha256": hashlib.sha256(tokens[name].encode()).hexdigest()}
            for name, side, kind, reviewer in users
        ]
    }
    return config, tokens


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", action="store_true", help="bind to localhost and use ./data")
    parser.add_argument("--output", type=Path, default=Path("runtime"))
    args = parser.parse_args()
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    config, tokens = build_config("./data" if args.native else "/data",
                                  "127.0.0.1" if args.native else "0.0.0.0")
    (args.output / "config.json").write_text(json.dumps(config, indent=2) + "\n")
    (args.output / "config.json").chmod(0o644)  # contains only token digests; readable by the non-root container
    for name, token in tokens.items():
        path = args.output / (name + ".token")
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(token + "\n")
    print("Configuration and four credentials created in", args.output)
    print("Open http://127.0.0.1:18082 and use owner / contents of owner.token")
    print("Keep token files private. Share only the intended participant's token.")


if __name__ == "__main__":
    main()
