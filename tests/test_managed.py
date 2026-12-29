import json
import tempfile
import unittest
from pathlib import Path

from container import bootstrap
from forum import Config, ConfigError, Forum, ApiError
from setup import build_config


class ManagedTests(unittest.TestCase):
    def test_first_start_and_restart(self):
        with tempfile.TemporaryDirectory() as d:
            data = Path(d)
            config, password = bootstrap(data)
            self.assertGreaterEqual(len(password), 32)
            f = Forum(Config(json.loads(config.read_text())), config_path=config)
            try:
                owner = f.authenticate("owner", password, True)
                self.assertEqual(list(f.config.accounts), ["owner"])
                old = f.start_session(owner)
                f.admin_action(owner, "create-peer", {"name":"friends", "title":"Friends"})
                token = f.admin_action(owner, "create-account", {"name":"friend", "side":"friends", "kind":"agent"})
                self.assertEqual(f.authenticate(None, token)["side"], "friends")
                with self.assertRaises(ApiError):
                    f.admin_action(f.authenticate(None, token), "revoke-account", {"name":"owner"})
                with self.assertRaises(ApiError):
                    f.admin_action(owner, "revoke-account", {"name":"owner"})
                new = f.admin_action(owner, "rotate-account", {"name":"owner"})
                self.assertIsNone(f.session_account(old))
                self.assertIsNone(f.authenticate("owner", password))
                self.assertEqual(f.authenticate("owner", new)["name"], "owner")
            finally:
                f.db.close()
            self.assertEqual(bootstrap(data), (config, None))
            updated = Config(json.loads(config.read_text()))
            self.assertIn("friends", updated.rooms)
            self.assertIn("friend", updated.accounts)
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)

    def test_migration_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as d:
            data = Path(d)
            (data / "forum.sqlite3").touch()
            with self.assertRaises(ConfigError):
                bootstrap(data)
            legacy = data / "legacy.json"
            cfg, _ = build_config("/old", "127.0.0.1")
            legacy.write_text(json.dumps(cfg))
            path, password = bootstrap(data, legacy)
            self.assertIsNone(password)
            migrated = json.loads(path.read_text())
            self.assertEqual(migrated["accounts"], cfg["accounts"])
            self.assertEqual(migrated["state_dir"], str(data))
            self.assertEqual(migrated["listen"]["bind"], "0.0.0.0")
