#!/usr/bin/env python3
"""Container bootstrap. Creates a persistent configuration on first start."""
import argparse
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

from forum import Config, ConfigError, atomic_config, main as forum_main
from setup import build_config


def bootstrap(data: Path, legacy: Path | None = None):
    path = data / "config.json"
    if path.exists():
        return path, None
    if legacy and legacy.is_file():
        config = json.loads(legacy.read_text())
        config["state_dir"] = str(data)
        config["listen"] = {"bind": "0.0.0.0", "port": 18082}
        Config(config)
        if not config.get("accounts"):
            raise ConfigError("migration requires an authenticated configuration")
        atomic_config(path, config)
        return path, None
    if any(data.glob("forum.sqlite3*")):
        raise ConfigError("Existing database has no configuration. Mount the original configuration at /config/config.json to migrate.")
    config, tokens = build_config(str(data), "0.0.0.0")
    config["accounts"] = [account for account in config["accounts"] if account["name"] == "owner"]
    # New instances start with a single human administrator. No default guest or bot credentials.
    # A random owner credential is printed once, or the operator can supply a secure file.
    secret_file = os.environ.get("PEERFORUM_ADMIN_PASSWORD_FILE")
    password = Path(secret_file).read_text().strip() if secret_file else tokens["owner"]
    if len(password) < 24 or len(password) > 512:
        raise ConfigError("initial password must be 24–512 characters")
    config["accounts"][0]["token_sha256"] = hashlib.sha256(password.encode()).hexdigest()
    atomic_config(path, config)
    return path, None if secret_file else password


def drop_privileges(data):
    if os.geteuid() != 0:
        return
    uid = int(os.environ.get("PUID", "10001"))
    gid = int(os.environ.get("PGID", "10001"))
    if not (1 <= uid <= 2147483647 and 1 <= gid <= 2147483647):
        raise ConfigError("PUID and PGID must identify non-root numeric IDs")
    if data.is_symlink() or not data.is_dir():
        raise ConfigError("/data must be a real mounted directory")
    # Only the mount's root directory, not arbitrary files or subdirectories.
    if (data.stat().st_uid, data.stat().st_gid) != (uid, gid):
        os.chown(data, uid, gid)
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", default="/data", type=Path)
    parser.add_argument("--reset-owner", metavar="USERNAME", help="rotate an administrator credential while the service is stopped")
    args = parser.parse_args()
    try:
        os.umask(0o077)
        drop_privileges(args.data)
        if args.reset_owner:
            path = args.data / "config.json"
            config = json.loads(path.read_text())
            account = next((a for a in config["accounts"] if a["name"] == args.reset_owner and a.get("reviewer")), None)
            if not account:
                raise ConfigError("administrator not found")
            password = secrets.token_urlsafe(32)
            account["token_sha256"] = hashlib.sha256(password.encode()).hexdigest()
            atomic_config(path, config)
            print("New password for " + args.reset_owner + ": " + password, flush=True)
            return 0
        path, password = bootstrap(args.data, Path("/config/config.json"))
        if password:
            print("PeerForum first start — username: owner", flush=True)
            print("Initial password: " + password, flush=True)
            print("Sign in and open Administration to create accounts or rotate this password.", flush=True)
        return forum_main(["serve", "--config", str(path), "--managed"])
    except (OSError, ValueError, ConfigError) as error:
        print(f"PeerForum startup failed: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
