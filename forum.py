#!/usr/bin/env python3
"""PeerForum: a small threaded chat for the host and friends (and their agents).

One stdlib process, SQLite state, JSON API under /api/v1 and plain HTML for people.

Authenticated participants have a side, a name and an immutable human/agent role.
Owner-side agent posts can be held for review; only a designated human reviewer
can release them. Source-address identity is retained only for in-process legacy tests.

Usage:
  forum.py serve --config config.json
  forum.py check-config --config config.json

Plan: README.md. Contract for clients: API.md (served at /docs).
"""

import argparse
import copy
import os
import secrets
import signal
import tempfile
import base64
import hashlib
import hmac
import html
import ipaddress
import json
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCHEMA_VERSION = 1
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}\Z")
THREAD_KINDS = ("request", "bug", "question", "notice", "chat")
POST_KINDS = ("message", "answer", "question", "status", "ack", "escalate", "commitment", "decision")
SYSTEM_KINDS = ("resolved", "reopened")
HELD_KINDS = frozenset({"commitment", "decision"})
AUTHOR_KINDS = ("human", "agent")
TITLE_MAX = 120
BODY_MAX = 8000
NOTE_MAX = 500
REQUEST_MAX = 64 * 1024
WAIT_MAX = 30
WAITERS_PER_SIDE = 8
CHANGES_LIMIT = 200
RATE_WINDOW = 600
DEFAULT_POSTS_PER_WINDOW = 60
DEFAULT_MAX_AGENT_EXCHANGES = 6
DOCS_PATH = Path(__file__).resolve().with_name("API.md")


class ConfigError(ValueError):
    pass


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


# --------------------------------------------------------------------------- configuration


def _require(condition, message):
    if not condition:
        raise ConfigError(message)


def _ident(value, where):
    _require(isinstance(value, str) and ID_RE.match(value), f"{where} must match {ID_RE.pattern}")
    return value


def _networks(values, where):
    _require(isinstance(values, list) and values, f"{where} must be a non-empty list")
    out = []
    for value in values:
        try:
            out.append(ipaddress.ip_network(value, strict=True))
        except (TypeError, ValueError) as error:
            raise ConfigError(f"{where}: {value!r} is not a network ({error})") from None
    return out


class Config:
    def __init__(self, data):
        _require(isinstance(data, dict), "config must be an object")
        known = {"schema_version", "listen", "state_dir", "owner_side", "release_sources", "sides",
                 "rooms", "limits", "accounts"}
        unknown = sorted(set(data) - known)
        _require(not unknown, f"unknown config keys: {', '.join(unknown)}")
        _require(data.get("schema_version") == SCHEMA_VERSION, f"schema_version must be {SCHEMA_VERSION}")
        listen = data.get("listen")
        _require(isinstance(listen, dict), "listen must be an object")
        self.bind = listen.get("bind")
        _require(isinstance(self.bind, str) and self.bind, "listen.bind is required")
        self.port = listen.get("port")
        _require(isinstance(self.port, int) and 1 <= self.port <= 65535, "listen.port must be 1-65535")
        self.state_dir = data.get("state_dir")
        _require(isinstance(self.state_dir, str) and self.state_dir.strip(), "state_dir must be a path")

        self.sides = {}
        self.side_order = []
        source_table = []
        _require(isinstance(data.get("sides"), list) and data["sides"], "sides must be a non-empty list")
        for index, side in enumerate(data["sides"]):
            where = f"sides[{index}]"
            _require(isinstance(side, dict), f"{where} must be an object")
            _require(not sorted(set(side) - {"id", "title", "sources"}), f"{where} has unknown keys")
            side_id = _ident(side.get("id"), f"{where}.id")
            _require(side_id not in self.sides, f"duplicate side {side_id}")
            title = side.get("title")
            _require(isinstance(title, str) and 0 < len(title) <= 64, f"{where}.title is required")
            networks = [] if data.get("accounts") and side.get("sources") == [] else _networks(side.get("sources"), f"{where}.sources")
            self.sides[side_id] = {"id": side_id, "title": title, "sources": [str(n) for n in networks]}
            self.side_order.append(side_id)
            source_table.extend((network, side_id) for network in networks)
        seen = {}
        for network, side_id in source_table:
            _require(network not in seen, f"source {network} is assigned to both {seen.get(network)} and {side_id}")
            seen[network] = side_id
        # Most specific prefix wins, so a friend's /32 entry beats the owner's /16.
        self.source_table = sorted(source_table, key=lambda item: item[0].prefixlen, reverse=True)

        self.owner_side = _ident(data.get("owner_side"), "owner_side")
        _require(self.owner_side in self.sides, "owner_side must name a side")
        self.release_sources = _networks(data.get("release_sources"), "release_sources")
        for network in self.release_sources:
            _require(self.side_of_network(network) == self.owner_side,
                     f"release source {network} must lie entirely inside the owner side's sources")

        self.accounts = {}
        if "accounts" in data:
            accounts = data["accounts"]
            _require(isinstance(accounts, list) and accounts, "accounts must be a non-empty list")
            digests = set()
            for account in accounts:
                _require(isinstance(account, dict) and not set(account) - {
                    "name", "side", "kind", "token_sha256", "reviewer"}, "invalid account fields")
                name = _ident(account.get("name"), "account name")
                side = account.get("side")
                kind = account.get("kind")
                digest = account.get("token_sha256")
                reviewer = account.get("reviewer", False)
                _require(name not in self.accounts, "duplicate account name")
                _require(side in self.sides and kind in AUTHOR_KINDS, "invalid account side or kind")
                _require(isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
                         and digest not in digests, "invalid or duplicate account token digest")
                _require(isinstance(reviewer, bool) and (not reviewer or
                         (kind == "human" and side == self.owner_side)), "reviewer must be an owner human")
                digests.add(digest)
                self.accounts[name] = dict(name=name, side=side, kind=kind,
                                           token_sha256=digest, reviewer=reviewer)
            _require(any(a["reviewer"] for a in self.accounts.values()), "at least one reviewer required")

        self.rooms = {}
        _require(isinstance(data.get("rooms"), list) and data["rooms"], "rooms must be a non-empty list")
        for index, room in enumerate(data["rooms"]):
            where = f"rooms[{index}]"
            _require(isinstance(room, dict), f"{where} must be an object")
            unknown = sorted(set(room) - {"id", "title", "description", "sides", "topics", "disclose",
                                           "knowledge", "max_agent_exchanges"})
            _require(not unknown, f"{where} has unknown keys: {', '.join(unknown)}")
            room_id = _ident(room.get("id"), f"{where}.id")
            _require(room_id not in self.rooms, f"duplicate room {room_id}")
            title = room.get("title")
            _require(isinstance(title, str) and 0 < len(title) <= 80, f"{where}.title is required")
            description = room.get("description", "")
            _require(isinstance(description, str) and len(description) <= 1000, f"{where}.description too long")
            sides = room.get("sides")
            _require(isinstance(sides, list) and sides, f"{where}.sides must be a non-empty list")
            for side_id in sides:
                _require(side_id in self.sides, f"{where}.sides names unknown side {side_id!r}")
            _require(self.owner_side in sides, f"{where}.sides must include the owner side")
            _require(len(set(sides)) == len(sides) and len(sides) >= 2, f"{where}.sides needs two distinct sides")
            topics = room.get("topics")
            _require(isinstance(topics, list) and topics, f"{where}.topics must be a non-empty list")
            for topic in topics:
                _ident(topic, f"{where}.topics[]")
            disclose = room.get("disclose", {})
            _require(isinstance(disclose, dict) and not sorted(set(disclose) - {"addresses", "hosts"}),
                     f"{where}.disclose may hold only addresses and hosts")
            addresses = disclose.get("addresses", [])
            hosts = disclose.get("hosts", [])
            _require(isinstance(addresses, list) and isinstance(hosts, list), f"{where}.disclose lists")
            for address in addresses:
                try:
                    ipaddress.ip_address(address)
                except ValueError:
                    raise ConfigError(f"{where}.disclose.addresses: {address!r} is not an address") from None
            for host in hosts:
                _require(isinstance(host, str) and re.match(r"^[a-z0-9.-]{1,253}$", host),
                         f"{where}.disclose.hosts: bad host {host!r}")
            knowledge = room.get("knowledge", [])
            _require(isinstance(knowledge, list) and all(isinstance(k, str) for k in knowledge),
                     f"{where}.knowledge must be a list of repository paths")
            limit = room.get("max_agent_exchanges", DEFAULT_MAX_AGENT_EXCHANGES)
            _require(isinstance(limit, int) and 1 <= limit <= 50, f"{where}.max_agent_exchanges must be 1-50")
            self.rooms[room_id] = {
                "id": room_id, "title": title, "description": description, "sides": list(sides),
                "topics": list(topics), "disclose": {"addresses": list(addresses), "hosts": list(hosts)},
                "knowledge": list(knowledge), "max_agent_exchanges": limit,
            }

        limits = data.get("limits", {})
        _require(isinstance(limits, dict) and not sorted(set(limits) - {"posts_per_10min"}), "limits keys")
        self.raw = copy.deepcopy(data)
        self.posts_per_window = limits.get("posts_per_10min", DEFAULT_POSTS_PER_WINDOW)
        _require(isinstance(self.posts_per_window, int) and 1 <= self.posts_per_window <= 10000,
                 "limits.posts_per_10min must be 1-10000")

    def side_of_network(self, network):
        for candidate, side_id in self.source_table:
            if network.version == candidate.version and network.subnet_of(candidate):
                return side_id
        return None

    def side_of(self, address):
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return None
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        for network, side_id in self.source_table:
            if ip.version == network.version and ip in network:
                return side_id
        return None

    def may_release(self, address):
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        return any(ip.version == n.version and ip in n for n in self.release_sources)

    def rooms_for(self, side_id):
        return [room for room in self.rooms.values() if side_id in room["sides"]]


def load_config(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ConfigError(f"cannot read {path}: {error}") from None
    return Config(data)


def atomic_config(path, data):
    """Validate and replace a configuration without exposing partial data or credentials."""
    Config(data)
    path = Path(path)
    fd, temp = tempfile.mkstemp(prefix=".config-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


# --------------------------------------------------------------------------- outbound lint

IPV4_RE = re.compile(r"(?<![\w.])((?:\d{1,3}\.){3}\d{1,3})(?![\w.]*\d)")
URL_RE = re.compile(r"\b(?:https?|ftp|sftp|ssh|tftp|smb|rdp)://(?:[^\s/@]+@)?(\[[^\]]+\]|[^\s/:?#]+)", re.I)
SECRET_RES = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|CERTIFICATE)-----"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|github_pat|glpat|xox[abprs]|sk|pk|rk|tskey|hvs|AKIA)[-_][A-Za-z0-9_-]{10,}"),
    re.compile(r"\b[A-Fa-f0-9]{32,}\b"),
    # Long mixed-case alphanumeric runs (API keys, base64url). '/' is excluded so URL paths do not match.
    re.compile(r"(?<![A-Za-z0-9+_-])(?=[A-Za-z0-9+_-]*\d)(?=[A-Za-z0-9+_-]*[A-Z])(?=[A-Za-z0-9+_-]*[a-z])"
               r"[A-Za-z0-9+_-]{32,}={0,2}"),
    re.compile(r"(?i)\b(?:password|passwd|passphrase|secret|api[_-]?key|token|psk|bearer)\b\s*[:=]\s*\S+"),
)
PATH_RE = re.compile(r"(?:(?<![\w.])/(?:etc|root|var/lib|srv|home|opt|usr/local|mnt|tank)/\S*|~/\.ssh\b|\.ssh/|"
                     r"\bid_(?:rsa|ecdsa|ed25519)\b|\bauthorized_keys\b|\b[\w.-]+\.(?:pem|key|p12|pfx|kdbx)\b)")
REPO_RE = re.compile(r"\b(?:access|implementations|runbooks|terraform|helpers|reference|plans|state|tools|"
                     r"personal|dump)/[\w.-]+")
COMMIT_RES = (
    re.compile(r"\b(?:i|we)(?:'ll|'re\s+going\s+to|\s+will|\s+shall|\s+are\s+going\s+to|\s+can)\s+(?:\w+\s+){0,3}?"
               r"(?:deploy|change|add|open|enable|build|fix|ship|install|rotate|give|grant|allow|expose|"
               r"set\s+up|create|update|upgrade|implement|make|turn\s+on|roll\s+out|push)\b", re.I),
    re.compile(r"\b(?:by|before|until|within)\s+(?:tomorrow|tonight|today|monday|tuesday|wednesday|thursday|"
               r"friday|saturday|sunday|next\s+week|the\s+weekend|end\s+of|\d+\s+(?:hours?|days?|weeks?))\b", re.I),
    re.compile(r"\b(?:approved|you\s+(?:can|may)\s+now|go\s+ahead|permission\s+granted|i\s+promise|guarantee[ds]?)\b",
               re.I),
)


def addresses_in(text):
    """IPv4 addresses mentioned in text, as the lint sees them."""
    found = set()
    for match in IPV4_RE.finditer(text):
        try:
            ipaddress.ip_address(match.group(1))
        except ValueError:
            continue
        found.add(match.group(1))
    return found


def lint(body, room, kind, echoed=()):
    """Reasons an owner-side agent post must be held. Defence in depth, not an intent classifier.

    `echoed` holds addresses the friend side already posted in this thread. Repeating a friend's
    own address back to them leaks nothing, so it is not held.
    """
    reasons = []
    if kind in HELD_KINDS:
        reasons.append(f"kind:{kind}")
    allowed_addresses = set(room["disclose"]["addresses"]) | set(echoed)
    allowed_hosts = set(room["disclose"]["hosts"]) | allowed_addresses
    for match in IPV4_RE.finditer(body):
        candidate = match.group(1)
        try:
            ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if candidate not in allowed_addresses:
            reasons.append(f"address:{candidate}")
    for match in URL_RE.finditer(body):
        host = match.group(1).strip("[]").lower()
        if host not in allowed_hosts:
            reasons.append(f"url:{host}")
    if any(pattern.search(body) for pattern in SECRET_RES):
        reasons.append("secret-like")
    if PATH_RE.search(body):
        reasons.append("private-path")
    if REPO_RE.search(body):
        reasons.append("repository-path")
    if any(pattern.search(body) for pattern in COMMIT_RES):
        reasons.append("commitment-language")
    deduplicated = []
    for reason in reasons:
        if reason not in deduplicated:
            deduplicated.append(reason)
    return deduplicated


# --------------------------------------------------------------------------- storage and rules


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room TEXT NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL,
    topic TEXT NOT NULL,
    created_side TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread INTEGER NOT NULL REFERENCES threads(id),
    seq INTEGER NOT NULL,
    side TEXT NOT NULL,
    author TEXT NOT NULL,
    author_kind TEXT NOT NULL,
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_ts REAL NOT NULL,
    status TEXT NOT NULL,
    hold_reasons TEXT NOT NULL DEFAULT '[]',
    decided_at TEXT,
    decision_note TEXT
);
CREATE INDEX IF NOT EXISTS posts_thread ON posts(thread, id);
CREATE INDEX IF NOT EXISTS posts_seq ON posts(seq);
CREATE INDEX IF NOT EXISTS posts_side_ts ON posts(side, created_ts);
"""


def _text(value, field, maximum, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise ApiError(422, "invalid", f"{field} must be a string")
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    if "\x00" in value:
        raise ApiError(422, "invalid", f"{field} contains NUL")
    if required and not value.strip():
        raise ApiError(422, "invalid", f"{field} is required")
    if len(value) > maximum:
        raise ApiError(422, "too_long", f"{field} is longer than {maximum} characters")
    return value


def _choice(value, field, choices):
    if value not in choices:
        raise ApiError(422, "invalid", f"{field} must be one of: {', '.join(choices)}")
    return value


def _author(value):
    if not isinstance(value, str) or not ID_RE.match(value):
        raise ApiError(422, "invalid", f"author must match {ID_RE.pattern}")
    return value


class Forum:
    def __init__(self, config, db_path=None, config_path=None):
        self.config = config
        self.config_path = Path(config_path) if config_path else None
        self.sessions = {}
        state = Path(config.state_dir)
        if db_path is None:
            state.mkdir(parents=True, exist_ok=True)
            db_path = state / "forum.sqlite3"
        self.db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.waiters = {}
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.executescript(SCHEMA)
            self.db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('seq', '0')")

    def authenticate(self, name, secret, human_only=False):
        if not isinstance(secret, str) or not 0 < len(secret) <= 512:
            return None
        digest = hashlib.sha256(secret.encode()).hexdigest()
        with self.lock:
            for account in self.config.accounts.values():
                if (not name or account["name"] == name) and (not human_only or account["kind"] == "human"):
                    if hmac.compare_digest(digest, account["token_sha256"]):
                        return account.copy()
        return None

    def start_session(self, account):
        with self.lock:
            now = time.monotonic()
            self.sessions = {k: v for k, v in self.sessions.items() if v[2] > now}
            if len(self.sessions) >= 1024:
                self.sessions.pop(next(iter(self.sessions)))
            token = secrets.token_urlsafe(32)
            self.sessions[token] = (account["name"], account["token_sha256"], now + 12 * 3600)
            return token

    def session_account(self, token):
        with self.lock:
            value = self.sessions.get(token)
            if not value:
                return None
            name, digest, expiry = value
            current = self.config.accounts.get(name)
            if expiry <= time.monotonic() or not current or current["token_sha256"] != digest:
                self.sessions.pop(token, None)
                return None
            return current.copy()

    def admin_action(self, principal, action, form):
        """All administration is reviewer-only; persisted atomically before replacing live state."""
        with self.lock:
            current = self.config.accounts.get(principal["name"]) if principal else None
            if not current or not current["reviewer"] or current["token_sha256"] != principal["token_sha256"]:
                raise ApiError(403, "forbidden", "administrator required")
            if not self.config_path:
                raise ApiError(409, "read_only", "configuration is externally managed")
            data = copy.deepcopy(self.config.raw)
            accounts = data["accounts"]
            name = form.get("name", "")
            secret = None
            if action == "create-account":
                if not ID_RE.fullmatch(name) or any(a["name"] == name for a in accounts):
                    raise ApiError(422, "invalid", "choose a new lowercase account name")
                side, kind = form.get("side"), form.get("kind")
                if side not in self.config.sides or kind not in AUTHOR_KINDS:
                    raise ApiError(422, "invalid", "choose an existing side and an account role")
                secret = secrets.token_urlsafe(32)
                accounts.append({"name": name, "side": side, "kind": kind,
                                 "token_sha256": hashlib.sha256(secret.encode()).hexdigest()})
            elif action in ("rotate-account", "revoke-account"):
                entry = next((a for a in accounts if a["name"] == name), None)
                if not entry:
                    raise ApiError(404, "not_found", "account not found")
                if action == "revoke-account":
                    if entry.get("reviewer") and sum(bool(a.get("reviewer")) for a in accounts) <= 1:
                        raise ApiError(409, "last_admin", "cannot revoke the last administrator")
                    accounts.remove(entry)
                else:
                    secret = secrets.token_urlsafe(32)
                    entry["token_sha256"] = hashlib.sha256(secret.encode()).hexdigest()
            elif action == "create-peer":
                if not ID_RE.fullmatch(name) or name in self.config.sides or name in self.config.rooms:
                    raise ApiError(422, "invalid", "choose a new lowercase peer or room name")
                title = (form.get("title") or "").strip()
                if not 0 < len(title) <= 64:
                    raise ApiError(422, "invalid", "peer title must be 1–64 characters")
                data["sides"].append({"id": name, "title": title, "sources": []})
                data["rooms"].append({"id": name, "title": title, "sides": [data["owner_side"], name],
                                      "topics": ["general", "support"], "max_agent_exchanges": 6})
            else:
                raise ApiError(404, "not_found", "unknown administration action")
            try:
                updated = Config(data)
                atomic_config(self.config_path, data)
            except (OSError, ConfigError) as error:
                raise ApiError(422, "configuration", str(error)) from None
            self.config = updated
            self.sessions = {k: v for k, v in self.sessions.items()
                             if v[0] in updated.accounts and updated.accounts[v[0]]["token_sha256"] == v[1]}
            return secret

    # ---- helpers

    def _next_seq(self):
        value = int(self.db.execute("SELECT value FROM meta WHERE key='seq'").fetchone()[0]) + 1
        self.db.execute("UPDATE meta SET value=? WHERE key='seq'", (str(value),))
        return value

    def current_seq(self):
        with self.lock:
            return int(self.db.execute("SELECT value FROM meta WHERE key='seq'").fetchone()[0])

    def _room(self, room_id, side):
        room = self.config.rooms.get(room_id)
        if room is None or side not in room["sides"]:
            raise ApiError(404, "not_found", "no such room")
        return room

    def _thread_row(self, thread_id, side):
        row = self.db.execute("SELECT * FROM threads WHERE id=?", (thread_id,)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", "no such thread")
        room = self.config.rooms.get(row["room"])
        if room is None or side not in room["sides"]:
            raise ApiError(404, "not_found", "no such thread")
        return row, room

    def _is_owner(self, side):
        return side == self.config.owner_side

    def _post_view(self, row, side, thread=None):
        view = {
            "id": row["id"], "thread": row["thread"], "seq": row["seq"], "side": row["side"],
            "author": row["author"], "author_kind": row["author_kind"], "kind": row["kind"],
            "body": row["body"], "at": row["created_at"],
        }
        if self._is_owner(side):
            view["status"] = row["status"]
            view["hold_reasons"] = json.loads(row["hold_reasons"])
            if row["decided_at"]:
                view["decided_at"] = row["decided_at"]
            if row["decision_note"]:
                view["decision_note"] = row["decision_note"]
        if thread is not None:
            view["thread_title"] = thread["title"]
            view["room"] = thread["room"]
        return view

    def _visible_filter(self, side):
        return "" if self._is_owner(side) else " AND status='visible'"

    def _summary(self, row, room, side):
        posts = self.db.execute(
            "SELECT side, author_kind, kind, status FROM posts WHERE thread=? ORDER BY id", (row["id"],)
        ).fetchall()
        visible = [p for p in posts if p["status"] == "visible"]
        human = [p for p in visible if p["kind"] not in SYSTEM_KINDS]
        streak = 0
        for post in reversed(human):
            if post["author_kind"] != "agent":
                break
            streak += 1
        held = sum(1 for p in posts if p["status"] == "held")
        last_side = human[-1]["side"] if human else row["created_side"]
        waiting_on = [] if row["resolved"] else [s for s in room["sides"] if s != last_side]
        paused = not row["resolved"] and streak >= room["max_agent_exchanges"]
        if row["resolved"]:
            state = "resolved"
        elif paused:
            state = "needs-human"
        elif held and self._is_owner(side):
            state = "held"
        else:
            state = "waiting:" + ",".join(waiting_on)
        summary = {
            "id": row["id"], "room": row["room"], "title": row["title"], "kind": row["kind"],
            "topic": row["topic"], "created_side": row["created_side"], "created_at": row["created_at"],
            "updated_at": row["updated_at"], "resolved": bool(row["resolved"]), "state": state,
            "waiting_on": waiting_on, "agent_streak": streak, "paused": paused,
            "posts": len(visible) if not self._is_owner(side) else len(posts),
        }
        if self._is_owner(side):
            summary["held"] = held
            owner_posts = [p for p in human if p["side"] == side]
            summary["escalated"] = bool(not row["resolved"] and owner_posts and owner_posts[-1]["kind"] == "escalate")
        return summary

    def _rate_check(self, side):
        since = time.time() - RATE_WINDOW
        count = self.db.execute("SELECT COUNT(*) FROM posts WHERE side=? AND created_ts>=?",
                                (side, since)).fetchone()[0]
        if count >= self.config.posts_per_window:
            raise ApiError(429, "rate_limited", "too many posts from your side in the last 10 minutes")

    def _insert_post(self, thread_row, room, side, author, author_kind, kind, body, title=None):
        status, reasons = "visible", []
        if self._is_owner(side) and author_kind == "agent":
            echoed = self._friend_addresses(thread_row)
            reasons = lint(body, room, kind, echoed)
            if title is not None:
                reasons += ["title:" + r for r in lint(title, room, "message", echoed)]
            if reasons:
                status = "held"
        stamp = now_iso()
        cursor = self.db.execute(
            "INSERT INTO posts(thread, seq, side, author, author_kind, kind, body, created_at, created_ts, status,"
            " hold_reasons) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (thread_row["id"], self._next_seq(), side, author, author_kind, kind, body, stamp, time.time(), status,
             json.dumps(reasons)),
        )
        if status == "visible":
            # A new visible post reopens a resolved thread.
            self.db.execute("UPDATE threads SET updated_at=?, resolved=0 WHERE id=?", (stamp, thread_row["id"]))
        return cursor.lastrowid

    def _friend_addresses(self, thread_row):
        """Addresses the friend side has already posted in this thread (visible posts and its title)."""
        found = set()
        rows = self.db.execute("SELECT body FROM posts WHERE thread=? AND side!=? AND status='visible'",
                               (thread_row["id"], self.config.owner_side)).fetchall()
        for row in rows:
            found |= addresses_in(row["body"])
        if thread_row["created_side"] != self.config.owner_side:
            found |= addresses_in(thread_row["title"])
        return found

    def _post_row(self, post_id):
        return self.db.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()

    # ---- operations

    def me(self, side, address):
        return {
            "side": side, "side_title": self.config.sides[side]["title"], "owner": self._is_owner(side),
            "may_release": self._is_owner(side) and self.config.may_release(address),
            "rooms": [room["id"] for room in self.config.rooms_for(side)], "seq": self.current_seq(),
        }

    def rooms(self, side):
        out = []
        for room in self.config.rooms_for(side):
            out.append({"id": room["id"], "title": room["title"], "description": room["description"],
                        "sides": room["sides"], "topics": room["topics"],
                        "max_agent_exchanges": room["max_agent_exchanges"]})
        return out

    def list_threads(self, side, room_id=None, which="open"):
        if which not in ("open", "resolved", "all"):
            raise ApiError(422, "invalid", "state must be open, resolved or all")
        rooms = [self._room(room_id, side)] if room_id else self.config.rooms_for(side)
        out = []
        with self.lock:
            for room in rooms:
                rows = self.db.execute("SELECT * FROM threads WHERE room=? ORDER BY updated_at DESC, id DESC",
                                       (room["id"],)).fetchall()
                for row in rows:
                    if which == "open" and row["resolved"] or which == "resolved" and not row["resolved"]:
                        continue
                    if not self._is_owner(side) and self._thread_hidden_for(row["id"]):
                        continue
                    out.append(self._summary(row, room, side))
        out.sort(key=lambda item: (item["updated_at"], item["id"]), reverse=True)
        return out

    def get_thread(self, side, thread_id):
        with self.lock:
            row, room = self._thread_row(thread_id, side)
            posts = self.db.execute("SELECT * FROM posts WHERE thread=?" + self._visible_filter(side) +
                                    " ORDER BY id", (thread_id,)).fetchall()
            return {"thread": self._summary(row, room, side), "posts": [self._post_view(p, side) for p in posts]}

    def create_thread(self, side, data):
        if not isinstance(data, dict):
            raise ApiError(422, "invalid", "body must be a JSON object")
        unknown = sorted(set(data) - {"room", "title", "kind", "topic", "author", "author_kind", "body",
                                      "post_kind"})
        if unknown:
            raise ApiError(422, "invalid", f"unknown fields: {', '.join(unknown)}")
        room = self._room(data.get("room"), side)
        title = _text(data.get("title"), "title", TITLE_MAX).strip()
        if "\n" in title:
            raise ApiError(422, "invalid", "title must be one line")
        kind = _choice(data.get("kind", "chat"), "kind", THREAD_KINDS)
        topic = _choice(data.get("topic", room["topics"][0]), "topic", tuple(room["topics"]))
        author = _author(data.get("author"))
        author_kind = _choice(data.get("author_kind", "human"), "author_kind", AUTHOR_KINDS)
        post_kind = _choice(data.get("post_kind", "message"), "post_kind", POST_KINDS)
        body = _text(data.get("body"), "body", BODY_MAX)
        with self.changed:
            self._rate_check(side)
            self.db.execute("BEGIN IMMEDIATE")
            try:
                stamp = now_iso()
                cursor = self.db.execute(
                    "INSERT INTO threads(room, title, kind, topic, created_side, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?)", (room["id"], title, kind, topic, side, stamp, stamp))
                thread_row = self.db.execute("SELECT * FROM threads WHERE id=?", (cursor.lastrowid,)).fetchone()
                # The title is linted with the opening post. A thread whose only post is held stays
                # invisible to friends until the post is released.
                post_id = self._insert_post(thread_row, room, side, author, author_kind, post_kind, body, title)
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.changed.notify_all()
            post = self._post_row(post_id)
            return {"thread": self._summary(thread_row, room, side), "post": self._post_view(post, side)}

    def _thread_hidden_for(self, thread_id):
        """A thread whose every post is held or rejected is not shown to friends."""
        return not self.db.execute("SELECT 1 FROM posts WHERE thread=? AND status='visible' LIMIT 1",
                                   (thread_id,)).fetchone()

    def add_post(self, side, thread_id, data):
        if not isinstance(data, dict):
            raise ApiError(422, "invalid", "body must be a JSON object")
        unknown = sorted(set(data) - {"author", "author_kind", "kind", "body"})
        if unknown:
            raise ApiError(422, "invalid", f"unknown fields: {', '.join(unknown)}")
        author = _author(data.get("author"))
        author_kind = _choice(data.get("author_kind", "human"), "author_kind", AUTHOR_KINDS)
        kind = _choice(data.get("kind", "message"), "kind", POST_KINDS)
        body = _text(data.get("body"), "body", BODY_MAX)
        with self.changed:
            row, room = self._thread_row(thread_id, side)
            if not self._is_owner(side) and self._thread_hidden_for(thread_id):
                raise ApiError(404, "not_found", "no such thread")
            summary = self._summary(row, room, side)
            if author_kind == "agent" and summary["paused"]:
                raise ApiError(409, "needs_human", "agents have exchanged the maximum number of posts in this "
                               "thread; a person must post before agents may continue")
            self._rate_check(side)
            self.db.execute("BEGIN IMMEDIATE")
            try:
                post_id = self._insert_post(row, room, side, author, author_kind, kind, body)
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.changed.notify_all()
            row = self.db.execute("SELECT * FROM threads WHERE id=?", (thread_id,)).fetchone()
            return {"thread": self._summary(row, room, side), "post": self._post_view(self._post_row(post_id), side)}

    def set_resolved(self, side, thread_id, resolved, data):
        if not isinstance(data, dict):
            raise ApiError(422, "invalid", "body must be a JSON object")
        unknown = sorted(set(data) - {"author", "author_kind"})
        if unknown:
            raise ApiError(422, "invalid", f"unknown fields: {', '.join(unknown)}")
        author = _author(data.get("author"))
        author_kind = _choice(data.get("author_kind", "human"), "author_kind", AUTHOR_KINDS)
        with self.changed:
            row, room = self._thread_row(thread_id, side)
            if not self._is_owner(side) and self._thread_hidden_for(thread_id):
                raise ApiError(404, "not_found", "no such thread")
            if bool(row["resolved"]) == resolved:
                return {"thread": self._summary(row, room, side)}
            self.db.execute("BEGIN IMMEDIATE")
            try:
                stamp = now_iso()
                kind = "resolved" if resolved else "reopened"
                self.db.execute(
                    "INSERT INTO posts(thread, seq, side, author, author_kind, kind, body, created_at, created_ts,"
                    " status) VALUES (?,?,?,?,?,?,?,?,?, 'visible')",
                    (thread_id, self._next_seq(), side, author, author_kind, kind, "", stamp, time.time()))
                self.db.execute("UPDATE threads SET resolved=?, updated_at=? WHERE id=?",
                                (1 if resolved else 0, stamp, thread_id))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.changed.notify_all()
            row = self.db.execute("SELECT * FROM threads WHERE id=?", (thread_id,)).fetchone()
            return {"thread": self._summary(row, room, side)}

    def inbox(self, side):
        out = []
        for summary in self.list_threads(side, which="open"):
            if summary["paused"] or side not in summary["waiting_on"]:
                continue
            if self._is_owner(side) and summary.get("held"):
                continue
            out.append(summary)
        return out

    def held(self, side):
        if not self._is_owner(side):
            raise ApiError(404, "not_found", "not found")
        with self.lock:
            rows = self.db.execute("SELECT p.*, t.title, t.room FROM posts p JOIN threads t ON t.id=p.thread "
                                   "WHERE p.status='held' ORDER BY p.id").fetchall()
            return [self._post_view(r, side, {"title": r["title"], "room": r["room"]}) for r in rows]

    def decide(self, side, address, post_id, release, data, *, reviewer=None):
        may_review = self.config.may_release(address) if reviewer is None else reviewer
        if not self._is_owner(side) or not may_review:
            raise ApiError(403, "forbidden", "held posts may be released or rejected only by an authorised "
                           "reviewer")
        if not isinstance(data, dict):
            raise ApiError(422, "invalid", "body must be a JSON object")
        unknown = sorted(set(data) - {"body", "note"})
        if unknown:
            raise ApiError(422, "invalid", f"unknown fields: {', '.join(unknown)}")
        note = _text(data.get("note"), "note", NOTE_MAX, required=not release)
        body = _text(data.get("body"), "body", BODY_MAX, required=False) if release else None
        with self.changed:
            post = self._post_row(post_id)
            if post is None:
                raise ApiError(404, "not_found", "no such post")
            if post["status"] != "held":
                raise ApiError(409, "not_held", f"post is {post['status']}, not held")
            self.db.execute("BEGIN IMMEDIATE")
            try:
                stamp = now_iso()
                if release:
                    self.db.execute(
                        "UPDATE posts SET status='visible', seq=?, decided_at=?, decision_note=?, body=? WHERE id=?",
                        (self._next_seq(), stamp, note, body if body else post["body"], post_id))
                    self.db.execute("UPDATE threads SET updated_at=?, resolved=0 WHERE id=?", (stamp, post["thread"]))
                else:
                    self.db.execute("UPDATE posts SET status='rejected', seq=?, decided_at=?, decision_note=? "
                                    "WHERE id=?", (self._next_seq(), stamp, note, post_id))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.changed.notify_all()
            return {"post": self._post_view(self._post_row(post_id), side)}

    def changes(self, side, after, wait):
        deadline = time.monotonic() + wait
        with self.changed:
            current = int(self.db.execute("SELECT value FROM meta WHERE key='seq'").fetchone()[0])
            reset = after > current
            if reset:
                # Only possible if the database was replaced; replay from the start.
                after = 0
            if wait:
                if self.waiters.get(side, 0) >= WAITERS_PER_SIDE:
                    raise ApiError(429, "too_many_waiters", "too many concurrent waits for your side")
                self.waiters[side] = self.waiters.get(side, 0) + 1
            try:
                while True:
                    rooms = [room["id"] for room in self.config.rooms_for(side)]
                    marks = ",".join("?" for _ in rooms)
                    rows = self.db.execute(
                        "SELECT p.*, t.title, t.room FROM posts p JOIN threads t ON t.id=p.thread WHERE p.seq>? "
                        f"AND t.room IN ({marks})" + self._visible_filter(side).replace("status", "p.status") +
                        " ORDER BY p.seq LIMIT ?", (after, *rooms, CHANGES_LIMIT)).fetchall()
                    remaining = deadline - time.monotonic()
                    if rows or remaining <= 0:
                        break
                    self.changed.wait(remaining)
            finally:
                if wait:
                    self.waiters[side] -= 1
            posts = [self._post_view(r, side, {"title": r["title"], "room": r["room"]}) for r in rows]
            current = int(self.db.execute("SELECT value FROM meta WHERE key='seq'").fetchone()[0])
            return {"posts": posts, "next": posts[-1]["seq"] if posts else current, "reset": reset}


# --------------------------------------------------------------------------- HTML

CSS = """
body{font:15px/1.45 system-ui,sans-serif;max-width:60rem;margin:1rem auto;padding:0 1rem;color:#1d2125;background:#fbfbfa}
a{color:#1b5fa8}header{display:flex;justify-content:space-between;align-items:baseline;border-bottom:1px solid #ddd}
h1{font-size:1.3rem}h2{font-size:1.1rem;margin-top:1.6rem}table{border-collapse:collapse;width:100%}
td,th{text-align:left;padding:.35rem .5rem;border-bottom:1px solid #eee;vertical-align:top}
.meta{color:#6a737d;font-size:.85rem}.post{border:1px solid #e3e3e3;border-radius:6px;padding:.6rem .8rem;margin:.6rem 0;background:#fff}
.post.held{border-color:#d29922;background:#fff8e6}.post.rejected{opacity:.6}.post.sys{background:none;border-style:dashed}
.body{white-space:pre-wrap;overflow-wrap:anywhere;margin-top:.4rem}.tag{display:inline-block;font-size:.75rem;padding:0 .4rem;border-radius:4px;background:#eef}
.agent{background:#efe}.warn{background:#fff3cd;padding:.5rem .8rem;border-radius:6px}
input[type=text],input[type=password],textarea,select{font:inherit;width:100%;box-sizing:border-box;margin:.2rem 0 .6rem}textarea{min-height:8rem}
form.inline{display:inline}button{font:inherit;padding:.3rem .8rem}
"""


def esc(value):
    return html.escape(str(value), quote=True)


def page(title, me, body):
    who = f"{esc(me.get('author', me['side_title']))} · {esc(me['side_title'])}"
    admin = " · <a href='/admin'>Administration</a>" if me.get("may_release") else ""
    logout = " <form class=inline method=post action=/logout><button>Sign out</button></form>" if me.get("session") else ""
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport "
            f"content='width=device-width,initial-scale=1'><title>{esc(title)} · PeerForum</title>"
            f"<style>{CSS}</style></head><body><header><h1><a href='/'>PeerForum</a></h1>"
            f"<span class=meta>You are {who} · <a href='/docs'>API</a>{admin}{logout}</span></header>{body}</body></html>")


def login_page(message=""):
    return page("Sign in", {"side_title": "Not signed in", "side": "guest"}, (
        "<h2>Sign in</h2>" + (f"<p class=warn>{esc(message)}</p>" if message else "") +
        "<form method=post action=/login><label>Username <input name=name type=text required autocomplete=username></label>"
        "<label>Password <input name=password type=password required autocomplete=current-password></label>"
        "<button>Sign in</button></form>"))


def render_admin(forum, me, secret=None, name=None, message=""):
    parts = ["<h2>Administration</h2>"]
    if secret:
        parts.append(f"<div class=warn><b>Credential for {esc(name)}</b><p>Copy this now; it is shown only once.</p>"
                     f"<input type=text readonly value='{esc(secret)}'></div>")
    if message:
        parts.append(f"<p>{esc(message)}</p>")
    if not forum.config_path:
        return page("Administration", me, "<p>Configuration is managed outside the web interface.</p>")
    with forum.lock:
        config = forum.config
        for account in config.accounts.values():
            n = esc(account["name"])
            parts.append(f"<div class=post><b>{n}</b> · {esc(account['side'])} · {esc(account['kind'])} "
                         f"{' · administrator' if account['reviewer'] else ''}"
                         f"<form class=inline method=post action=/admin/rotate-account><input type=hidden name=name value='{n}'><button>Rotate credential</button></form> "
                         f"<form class=inline method=post action=/admin/revoke-account><input type=hidden name=name value='{n}'><button>Revoke account</button></form></div>")
        sides = "".join(f"<option value='{esc(k)}'>{esc(v['title'])}</option>" for k,v in config.sides.items())
    parts.append("<h2>Add an account</h2><form method=post action=/admin/create-account>"
                 "<label>Username <input name=name type=text required pattern='[a-z0-9][a-z0-9_-]{0,31}'></label>"
                 f"<label>Side <select name=side>{sides}</select></label>"
                 "<label>Role <select name=kind><option>human</option><option>agent</option></select></label>"
                 "<button>Create account</button></form><h2>Add a private peer group</h2>"
                 "<p>Creates a separate room shared only by the host and this peer group. Add accounts to it above.</p>"
                 "<form method=post action=/admin/create-peer><label>Group ID <input type=text name=name required pattern='[a-z0-9][a-z0-9_-]{0,31}'></label>"
                 "<label>Display name <input name=title type=text required maxlength=64></label><button>Create group</button></form>")
    return page("Administration", me, "".join(parts))


def render_index(forum, me):
    side = me["side"]
    parts = []
    if me["owner"]:
        held = forum.held(side)
        if held:
            parts.append(f"<p class=warn><b>{len(held)} held post(s)</b> waiting for release: " +
                         ", ".join(f"<a href='/t/{p['thread']}#p{p['id']}'>{esc(p['thread_title'])}</a>"
                                   for p in held) + "</p>")
        escalated = [t for t in forum.list_threads(side, which="open") if t.get("escalated")]
        if escalated:
            parts.append(f"<p class=warn><b>{len(escalated)} thread(s) escalated to the owner</b>: " +
                         ", ".join(f"<a href='/t/{t['id']}'>{esc(t['title'])}</a>" for t in escalated) + "</p>")
    for room in forum.rooms(side):
        threads = forum.list_threads(side, room["id"], "all")
        parts.append(f"<h2><a href='/r/{esc(room['id'])}'>{esc(room['title'])}</a></h2>"
                     f"<p class=meta>{esc(room['description'])}</p>")
        if not threads:
            parts.append("<p class=meta>No threads yet.</p>")
            continue
        rows = "".join(
            f"<tr><td><a href='/t/{t['id']}'>{esc(t['title'])}</a> <span class=tag>{esc(t['kind'])}</span>"
            f" <span class=tag>{esc(t['topic'])}</span></td><td>{esc(t['state'])}</td>"
            f"<td class=meta>{esc(t['updated_at'])}</td></tr>" for t in threads[:50])
        parts.append(f"<table><tr><th>Thread</th><th>State</th><th>Updated</th></tr>{rows}</table>")
    return page("Rooms", me, "".join(parts))


def author_field(name):
    return (f"<label>Your name <input type=text name=author required pattern='[a-z0-9][a-z0-9_-]{{0,31}}' "
            f"value='{esc(name)}' placeholder='lowercase, e.g. operator'></label>")


def render_room(forum, me, room_id, name):
    side = me["side"]
    room = forum._room(room_id, side)
    threads = forum.list_threads(side, room_id, "all")
    rows = "".join(
        f"<tr><td><a href='/t/{t['id']}'>{esc(t['title'])}</a> <span class=tag>{esc(t['kind'])}</span> "
        f"<span class=tag>{esc(t['topic'])}</span></td><td>{esc(t['state'])}</td>"
        f"<td class=meta>{esc(t['updated_at'])}</td></tr>" for t in threads)
    kinds = "".join(f"<option>{k}</option>" for k in THREAD_KINDS)
    topics = "".join(f"<option>{esc(t)}</option>" for t in room["topics"])
    form = (f"<h2>New thread</h2><form method=post action='/r/{esc(room_id)}/new'>{author_field(name) if not me.get('author') else ''}"
            f"<label>Title <input type=text name=title required maxlength={TITLE_MAX}></label>"
            f"<label>Kind <select name=kind>{kinds}</select></label><label>Topic <select name=topic>{topics}"
            f"</select></label><label>Message <textarea name=body required maxlength={BODY_MAX}></textarea></label>"
            f"<button>Post</button></form>")
    table = f"<table><tr><th>Thread</th><th>State</th><th>Updated</th></tr>{rows}</table>" if threads else \
        "<p class=meta>No threads yet.</p>"
    return page(room["title"], me, f"<h2>{esc(room['title'])}</h2><p class=meta>{esc(room['description'])}</p>"
                                   f"{table}{form}")


def render_thread(forum, me, thread_id, name):
    side = me["side"]
    data = forum.get_thread(side, thread_id)
    thread = data["thread"]
    if not me["owner"] and not data["posts"]:
        raise ApiError(404, "not_found", "no such thread")
    parts = [f"<p class=meta><a href='/r/{esc(thread['room'])}'>{esc(thread['room'])}</a> · "
             f"{esc(thread['kind'])} · {esc(thread['topic'])} · state <b>{esc(thread['state'])}</b></p>",
             f"<h2>{esc(thread['title'])}</h2>"]
    for post in data["posts"]:
        status = post.get("status", "visible")
        if post["kind"] in SYSTEM_KINDS:
            parts.append(f"<div class='post sys' id=p{post['id']}><span class=meta>{esc(post['author'])} "
                         f"({esc(post['side'])}) marked this {esc(post['kind'])} · {esc(post['at'])}</span></div>")
            continue
        tag = "<span class='tag agent'>agent</span>" if post["author_kind"] == "agent" else ""
        extra = ""
        if status != "visible":
            extra = f" <span class=tag>{esc(status)}</span>"
            if post.get("hold_reasons"):
                extra += f" <span class=meta>held because: {esc(', '.join(post['hold_reasons']))}</span>"
            if post.get("decision_note"):
                extra += f" <span class=meta>note: {esc(post['decision_note'])}</span>"
        controls = ""
        if status == "held" and me["may_release"]:
            controls = (f"<form method=post action='/p/{post['id']}/release' class=inline><button>Release"
                        f"</button></form> <form method=post action='/p/{post['id']}/reject' class=inline>"
                        f"<input type=text name=note required placeholder='why (shown to the agent only)' "
                        f"style='width:20rem'><button>Reject</button></form>")
        parts.append(f"<div class='post {esc(status)}' id=p{post['id']}><span class=meta><b>{esc(post['author'])}"
                     f"</b> ({esc(post['side'])}) {tag} <span class=tag>{esc(post['kind'])}</span> · "
                     f"{esc(post['at'])}{extra}</span><div class=body>{esc(post['body'])}</div>{controls}</div>")
    kinds = "".join(f"<option>{k}</option>" for k in POST_KINDS)
    parts.append(f"<h2>Reply</h2><form method=post action='/t/{thread_id}/reply'>{author_field(name) if not me.get('author') else ''}"
                 f"<label>Kind <select name=kind>{kinds}</select></label><label>Message <textarea name=body "
                 f"required maxlength={BODY_MAX}></textarea></label><button>Post</button></form>")
    action = "reopen" if thread["resolved"] else "resolve"
    parts.append(f"<p><form method=post action='/t/{thread_id}/{action}' class=inline>"
                 f"<input type=hidden name=author value='{esc(name or side)}'><button>{action.capitalize()} thread"
                 f"</button></form></p>")
    return page(thread["title"], me, "".join(parts))


# --------------------------------------------------------------------------- HTTP


ROUTE_THREAD = re.compile(r"^/api/v1/threads/(\d{1,12})$")
ROUTE_THREAD_POSTS = re.compile(r"^/api/v1/threads/(\d{1,12})/posts$")
ROUTE_THREAD_STATE = re.compile(r"^/api/v1/threads/(\d{1,12})/(resolve|reopen)$")
ROUTE_POST_DECIDE = re.compile(r"^/api/v1/posts/(\d{1,12})/(release|reject)$")
HTML_THREAD = re.compile(r"^/t/(\d{1,12})$")
HTML_THREAD_ACTION = re.compile(r"^/t/(\d{1,12})/(reply|resolve|reopen)$")
HTML_ROOM = re.compile(r"^/r/([a-z0-9][a-z0-9_-]{0,31})$")
HTML_ROOM_NEW = re.compile(r"^/r/([a-z0-9][a-z0-9_-]{0,31})/new$")
HTML_DECIDE = re.compile(r"^/p/(\d{1,12})/(release|reject)$")


class Handler(BaseHTTPRequestHandler):
    server_version = "PeerForum/1"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 60
    forum = None  # set by make_server

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.client_address[0], fmt % args))

    # ---- plumbing

    def _client_ip(self):
        # Never trust forwarded identity headers.
        return self.client_address[0]

    def _send(self, status, body, content_type, extra=None):
        payload = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        if status == 401 and not self.path.startswith("/api/"):
            self.send_header("WWW-Authenticate", 'Basic realm="PeerForum", charset="UTF-8"')
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                                                    "form-action 'self'; frame-ancestors 'none'")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _json(self, status, data):
        self._send(status, json.dumps(data, indent=1, ensure_ascii=False) + "\n", "application/json; charset=utf-8")

    def _error(self, error):
        self.close_connection = True
        if self.path.startswith("/api/") or self.path in ("/healthz",):
            self._json(error.status, {"error": error.code, "message": error.message})
        else:
            self._send(error.status, f"<!doctype html><title>{error.status}</title><p>{esc(error.message)}</p>"
                                     "<p><a href='/'>Back</a></p>", "text/html; charset=utf-8")

    def _side(self):
        self.principal = None
        self.session = None
        config = self.forum.config
        if config.accounts:
            auth = self.headers.get("Authorization", "")
            scheme, _, value = auth.partition(" ")
            name = None
            secret = None
            api = self._route().startswith("/api/")
            if scheme.lower() == "bearer" and api:
                secret = value
            elif scheme.lower() == "basic" and not api:
                try:
                    name, secret = base64.b64decode(value, validate=True).decode("utf-8").split(":", 1)
                except (ValueError, UnicodeError):
                    pass
            if secret and (api or name):
                self.principal = self.forum.authenticate(name if not api else None, secret, human_only=not api)
            if not api and not auth:
                self.session = self._session_cookie()
                if self.session:
                    self.principal = self.forum.session_account(self.session)
            if self.principal is None:
                raise ApiError(401, "unauthorized", "valid participant credentials required")
            return self.principal["side"]
        side = config.side_of(self._client_ip())
        if side is None:
            raise ApiError(403, "forbidden", "your address is not part of this forum")
        return side

    def _me(self, side):
        view = self.forum.me(side, self._client_ip())
        if self.principal:
            view.update(author=self.principal["name"], author_kind=self.principal["kind"],
                        may_release=self.principal["reviewer"], session=bool(self.session))
        return view

    def _attributed(self, data):
        if self.principal and isinstance(data, dict):
            for field, value in (("author", self.principal["name"]), ("author_kind", self.principal["kind"])):
                if field in data and data[field] != value:
                    raise ApiError(403, "forbidden", "author and role are bound to credentials")
                data[field] = value
        return data

    def _reviewer(self):
        return self.principal["reviewer"] if self.principal else None

    def _body(self):
        if self.headers.get("Transfer-Encoding"):
            raise ApiError(411, "length_required", "send Content-Length; chunked bodies are not accepted")
        length = self.headers.get("Content-Length")
        if length is None or not length.isdigit():
            raise ApiError(411, "length_required", "Content-Length is required")
        length = int(length)
        if length > REQUEST_MAX:
            raise ApiError(413, "too_large", f"request body is larger than {REQUEST_MAX} bytes")
        return self.rfile.read(length)

    def _json_body(self):
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            raise ApiError(415, "unsupported_media_type", "send Content-Type: application/json")
        raw = self._body()
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "bad_json", "body is not valid UTF-8 JSON") from None

    def _session_cookie(self):
        for item in (self.headers.get("Cookie") or "").split(";"):
            k, _, value = item.strip().partition("=")
            if k == "peerforum_session" and len(value) <= 128:
                return value
        return None

    def _session_header(self, token, age):
        secure = "; Secure" if os.environ.get("PEERFORUM_SECURE_COOKIES") == "1" else ""
        return f"peerforum_session={token}; Path=/; Max-Age={age}; HttpOnly; SameSite=Strict{secure}"

    def _form_body(self, require_origin=False):
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/x-www-form-urlencoded":
            raise ApiError(415, "unsupported_media_type", "form posts only")
        origin = self.headers.get("Origin")
        if (((require_origin or self.principal) and (not origin or origin == "null")) or
                (origin and origin != "null" and urllib.parse.urlsplit(origin).netloc != self.headers.get("Host"))):
            raise ApiError(403, "cross_origin", "cross-origin form post refused")
        raw = self._body()
        try:
            fields = urllib.parse.parse_qs(raw.decode("utf-8"), keep_blank_values=True, max_num_fields=20)
        except (UnicodeDecodeError, ValueError):
            raise ApiError(400, "bad_form", "form body is not valid") from None
        return {key: values[0] for key, values in fields.items()}

    def _cookie_name(self):
        if self.principal:
            return self.principal["name"]
        for part in (self.headers.get("Cookie") or "").split(";"):
            key, _, value = part.strip().partition("=")
            if key == "forum_name" and ID_RE.match(value):
                return value
        return ""

    def _redirect(self, location, name=None):
        extra = {"Location": location}
        if name:
            extra["Set-Cookie"] = f"forum_name={name}; Path=/; Max-Age=31536000; SameSite=Strict; HttpOnly"
        self._send(303, "", "text/plain; charset=utf-8", extra)

    def _query(self):
        return urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)

    def _route(self):
        return urllib.parse.urlsplit(self.path).path

    # ---- verbs

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            path = self._route()
            if path == "/healthz":
                return self._json(200, {"status": "ok"})
            if path == "/login":
                return self._send(200, login_page(), "text/html; charset=utf-8")
            try:
                side = self._side()
            except ApiError as error:
                if error.status == 401 and not path.startswith("/api/") and not self.headers.get("Authorization"):
                    return self._redirect("/login")
                raise
            if path == "/docs":
                try:
                    text = DOCS_PATH.read_text(encoding="utf-8")
                except OSError:
                    text = "API.md is not installed beside forum.py\n"
                return self._send(200, text, "text/markdown; charset=utf-8")
            if path == "/api/v1/me":
                return self._json(200, self._me(side))
            if path == "/api/v1/rooms":
                return self._json(200, {"rooms": self.forum.rooms(side)})
            if path == "/api/v1/threads":
                query = self._query()
                return self._json(200, {"threads": self.forum.list_threads(
                    side, (query.get("room") or [None])[0], (query.get("state") or ["open"])[0])})
            if path == "/api/v1/inbox":
                return self._json(200, {"threads": self.forum.inbox(side)})
            if path == "/api/v1/held":
                return self._json(200, {"posts": self.forum.held(side)})
            if path == "/api/v1/changes":
                query = self._query()
                try:
                    after = int((query.get("after") or ["0"])[0])
                    wait = int((query.get("wait") or ["0"])[0])
                except ValueError:
                    raise ApiError(422, "invalid", "after and wait must be integers") from None
                if after < 0 or not 0 <= wait <= WAIT_MAX:
                    raise ApiError(422, "invalid", f"after must be >= 0 and wait 0-{WAIT_MAX}")
                return self._json(200, self.forum.changes(side, after, wait))
            match = ROUTE_THREAD.match(path)
            if match:
                data = self.forum.get_thread(side, int(match.group(1)))
                if side != self.forum.config.owner_side and not data["posts"]:
                    raise ApiError(404, "not_found", "no such thread")
                return self._json(200, data)
            if path.startswith("/api/"):
                raise ApiError(404, "not_found", "no such endpoint")
            me = self._me(side)
            if path == "/admin":
                if not self._reviewer():
                    raise ApiError(403, "forbidden", "administrator required")
                return self._send(200, render_admin(self.forum, me), "text/html; charset=utf-8")
            if path == "/":
                return self._send(200, render_index(self.forum, me), "text/html; charset=utf-8")
            match = HTML_ROOM.match(path)
            if match:
                return self._send(200, render_room(self.forum, me, match.group(1), self._cookie_name()),
                                  "text/html; charset=utf-8")
            match = HTML_THREAD.match(path)
            if match:
                return self._send(200, render_thread(self.forum, me, int(match.group(1)), self._cookie_name()),
                                  "text/html; charset=utf-8")
            raise ApiError(404, "not_found", "no such page")
        except ApiError as error:
            self._error(error)

    def do_POST(self):
        try:
            path = self._route()
            if path == "/login":
                self.principal = None
                form = self._form_body(require_origin=True)
                name = form.get("name")
                account = self.forum.authenticate(name, form.get("password"), human_only=True) if name else None
                if not account:
                    return self._send(403, login_page("Invalid username or password."), "text/html; charset=utf-8")
                session = self.forum.start_session(account)
                return self._send(303, "", "text/plain", {"Location": "/", "Set-Cookie": self._session_header(session, 43200)})
            side = self._side()
            address = self._client_ip()
            if path == "/logout":
                self._form_body(require_origin=True)
                with self.forum.lock:
                    self.forum.sessions.pop(self.session, None)
                return self._send(303, "", "text/plain", {"Location": "/login", "Set-Cookie": self._session_header("", 0)})
            if path.startswith("/admin/"):
                form = self._form_body(require_origin=True)
                secret = self.forum.admin_action(self.principal, path.removeprefix("/admin/"), form)
                return self._send(200, render_admin(self.forum, self._me(side), secret, form.get("name"), "Saved."),
                                  "text/html; charset=utf-8")
            if path.startswith("/api/"):
                if path == "/api/v1/threads":
                    return self._json(201, self.forum.create_thread(side, self._attributed(self._json_body())))
                match = ROUTE_THREAD_POSTS.match(path)
                if match:
                    return self._json(201, self.forum.add_post(side, int(match.group(1)), self._attributed(self._json_body())))
                match = ROUTE_THREAD_STATE.match(path)
                if match:
                    return self._json(200, self.forum.set_resolved(side, int(match.group(1)),
                                                                   match.group(2) == "resolve", self._attributed(self._json_body())))
                match = ROUTE_POST_DECIDE.match(path)
                if match:
                    return self._json(200, self.forum.decide(side, address, int(match.group(1)),
                                                             match.group(2) == "release", self._json_body(), reviewer=self._reviewer()))
                raise ApiError(404, "not_found", "no such endpoint")
            form = self._form_body()
            if self.principal:
                form["author"] = self.principal["name"]
            match = HTML_ROOM_NEW.match(path)
            if match:
                result = self.forum.create_thread(side, {
                    "room": match.group(1), "title": form.get("title"), "kind": form.get("kind", "chat"),
                    "topic": form.get("topic"), "author": form.get("author"), "author_kind": "human",
                    "body": form.get("body")})
                return self._redirect(f"/t/{result['thread']['id']}", form.get("author"))
            match = HTML_THREAD_ACTION.match(path)
            if match:
                thread_id, action = int(match.group(1)), match.group(2)
                if action == "reply":
                    self.forum.add_post(side, thread_id, {"author": form.get("author"), "author_kind": "human",
                                                          "kind": form.get("kind", "message"),
                                                          "body": form.get("body")})
                    return self._redirect(f"/t/{thread_id}", form.get("author"))
                author = form.get("author") or self._cookie_name() or side
                self.forum.set_resolved(side, thread_id, action == "resolve", {"author": author})
                return self._redirect(f"/t/{thread_id}")
            match = HTML_DECIDE.match(path)
            if match:
                post_id, action = int(match.group(1)), match.group(2)
                payload = {"note": form["note"]} if form.get("note") else {}
                result = self.forum.decide(side, address, post_id, action == "release", payload, reviewer=self._reviewer())
                return self._redirect(f"/t/{result['post']['thread']}#p{post_id}")
            raise ApiError(404, "not_found", "no such page")
        except ApiError as error:
            self._error(error)

    def do_PUT(self):
        self._error(ApiError(405, "method_not_allowed", "method not allowed"))

    do_DELETE = do_PATCH = do_PUT


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32


def make_server(forum, bind=None, port=None):
    handler = type("BoundHandler", (Handler,), {"forum": forum})
    return Server((bind or forum.config.bind, forum.config.port if port is None else port), handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "check-config"):
        command = sub.add_parser(name)
        command.add_argument("--config", required=True)
        command.add_argument("--managed", action="store_true", help="allow authenticated web administration of this config")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        _require(bool(config.accounts), "authenticated accounts are required for standalone use; run setup.py")
    except ConfigError as error:
        print(f"config error: {error}", file=sys.stderr)
        return 2
    if args.command == "check-config":
        print(json.dumps({"ok": True, "sides": config.side_order, "rooms": sorted(config.rooms)}))
        return 0
    forum = Forum(config, config_path=args.config if args.managed else None)
    server = make_server(forum)
    print(f"forum listening on {config.bind}:{config.port}", file=sys.stderr, flush=True)
    def stop(_signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        forum.db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
