"""Offline tests for the PeerForum. Run: python3 -m unittest discover -s tests -v"""

import copy
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import forum  # noqa: E402

BASE_CONFIG = {
    "schema_version": 1,
    "listen": {"bind": "127.0.0.1", "port": 18082},
    "state_dir": "/nonexistent",
    "owner_side": "host",
    "release_sources": ["172.27.30.0/24", "127.0.0.1/32"],
    "sides": [
        {"id": "host", "title": "the host", "sources": ["172.27.0.0/16", "127.0.0.0/8"]},
        {"id": "guest", "title": "Guest", "sources": ["172.27.70.50/32"]},
        {"id": "visitor", "title": "Visitor", "sources": ["172.27.70.51/32"]},
    ],
    "rooms": [
        {"id": "guest", "title": "Guest", "sides": ["host", "guest"], "topics": ["general", "phone-screens"],
         "disclose": {"addresses": ["172.27.70.50", "172.27.61.10"], "hosts": []}, "max_agent_exchanges": 4},
        {"id": "visitor", "title": "Visitor", "sides": ["host", "visitor"], "topics": ["general"]},
    ],
    "limits": {"posts_per_10min": 50},
}

OWNER_DESK = "172.27.30.9"
AGENT_BOX = "172.27.70.60"
GUEST = "172.27.70.50"
VISITOR = "172.27.70.51"


OPEN = []


def make_forum(config=None, db=None):
    cfg = forum.Config(copy.deepcopy(config or BASE_CONFIG))
    instance = forum.Forum(cfg, db_path=db or ":memory:")
    OPEN.append(instance)
    return instance


def tearDownModule():
    for instance in OPEN:
        instance.db.close()


def friend_thread(f, body="How do I set the idle screen?", side="guest", room="guest"):
    return f.create_thread(side, {"room": room, "title": "Idle screen", "kind": "question", "topic": "general",
                                  "author": "guest-agent", "author_kind": "agent", "body": body})


class ConfigTests(unittest.TestCase):
    def bad(self, mutate, needle):
        data = copy.deepcopy(BASE_CONFIG)
        mutate(data)
        with self.assertRaises(forum.ConfigError) as caught:
            forum.Config(data)
        self.assertIn(needle, str(caught.exception))

    def test_valid(self):
        cfg = forum.Config(copy.deepcopy(BASE_CONFIG))
        self.assertEqual(cfg.side_of(GUEST), "guest")
        self.assertEqual(cfg.side_of("172.27.30.4"), "host")
        self.assertEqual(cfg.side_of("::ffff:172.27.70.50"), "guest")
        self.assertIsNone(cfg.side_of("192.0.2.44"))
        self.assertIsNone(cfg.side_of("not-an-ip"))
        self.assertTrue(cfg.may_release(OWNER_DESK))
        self.assertFalse(cfg.may_release(AGENT_BOX))

    def test_unknown_key(self):
        self.bad(lambda d: d.update(extra=1), "unknown config keys")

    def test_room_must_include_owner(self):
        self.bad(lambda d: d["rooms"][0].update(sides=["guest", "visitor"]), "owner side")

    def test_duplicate_source(self):
        self.bad(lambda d: d["sides"][2].update(sources=["172.27.70.50/32"]), "assigned to both")

    def test_release_source_must_be_owner(self):
        self.bad(lambda d: d.update(release_sources=["172.27.70.50/32"]), "inside the owner")

    def test_unknown_room_side(self):
        self.bad(lambda d: d["rooms"][0].update(sides=["host", "nobody"]), "unknown side")

    def test_generated_config_is_valid(self):
        from setup import build_config
        config, tokens = build_config("./data", "127.0.0.1")
        cfg = forum.Config(config)
        self.assertEqual(set(cfg.accounts), set(tokens))
        self.assertTrue(cfg.accounts["owner"]["reviewer"])
        self.assertFalse(cfg.accounts["host-agent"]["reviewer"])



class LintTests(unittest.TestCase):
    room = forum.Config(copy.deepcopy(BASE_CONFIG)).rooms["guest"]

    def reasons(self, body, kind="answer"):
        return forum.lint(body, self.room, kind)

    def test_clean(self):
        self.assertEqual(self.reasons("Map your screen to the idle slot; it shows after 60 s idle."), [])
        self.assertEqual(self.reasons("Producers call http://172.27.70.50:18081 as before."), [])

    def test_held_kinds(self):
        self.assertIn("kind:commitment", self.reasons("ok", "commitment"))
        self.assertIn("kind:decision", self.reasons("ok", "decision"))

    def test_undisclosed_address_and_url(self):
        self.assertIn("address:172.27.20.10", self.reasons("DNS is 172.27.20.10"))
        self.assertIn("url:example.invalid", self.reasons("see https://example.invalid/x"))

    def test_secret_like(self):
        for body in ("token: abcdef", "ghp_abcdefghijklmnopqrstuv", "a" * 10 + "0123456789abcdef" * 3,
                     "-----BEGIN OPENSSH PRIVATE KEY-----", "password = hunter2"):
            self.assertIn("secret-like", self.reasons(body), body)

    def test_paths(self):
        self.assertIn("private-path", self.reasons("it lives in /etc/host/x.json"))
        self.assertIn("private-path", self.reasons("copy your id_ed25519"))
        self.assertIn("repository-path", self.reasons("see implementations/phone-screen-api/README.md"))

    def test_commitment_language(self):
        for body in ("I'll deploy that tonight", "We will add animated wallpaper", "Sure, by tomorrow",
                     "That's approved", "We can open port 6970 for you", "I can set up SFTP"):
            self.assertIn("commitment-language", self.reasons(body), body)

    def test_url_paths_are_not_secrets(self):
        body = "PUT http://172.27.70.50:18081/api/v1/devices/DEVICE-EXAMPLE/assets/cover then map the slot"
        self.assertEqual(self.reasons(body), [])
        self.assertIn("secret-like", self.reasons("key Zx9fQ2LmP8vR4tY7wK1nB6cH3jD5sG0aE2uI"))

    def test_version_numbers_are_not_addresses(self):
        self.assertEqual(self.reasons("Firmware SCCP45.9-3-1SR1-1S works"), [])


class ForumTests(unittest.TestCase):
    def setUp(self):
        self.f = make_forum()

    def test_friend_question_reaches_owner_inbox(self):
        created = friend_thread(self.f)
        self.assertEqual(created["post"]["side"], "guest")
        inbox = self.f.inbox("host")
        self.assertEqual([t["id"] for t in inbox], [created["thread"]["id"]])
        self.assertEqual(self.f.inbox("guest"), [])
        self.assertEqual(self.f.list_threads("visitor"), [])

    def test_clean_agent_answer_is_visible(self):
        tid = friend_thread(self.f)["thread"]["id"]
        reply = self.f.add_post("host", tid, {"author": "host-agent", "author_kind": "agent",
                                                   "kind": "answer", "body": "Map a screen to the idle slot."})
        self.assertEqual(reply["post"]["status"], "visible")
        self.assertEqual([t["id"] for t in self.f.inbox("guest")], [tid])
        self.assertEqual(self.f.inbox("host"), [])

    def test_held_reply_invisible_until_released(self):
        tid = friend_thread(self.f)["thread"]["id"]
        before = self.f.changes("guest", 0, 0)["next"]
        held = self.f.add_post("host", tid, {"author": "host-agent", "author_kind": "agent",
                                                  "kind": "answer", "body": "We will add that by tomorrow."})
        post = held["post"]
        self.assertEqual(post["status"], "held")
        self.assertIn("commitment-language", post["hold_reasons"])
        self.assertNotIn(post["id"], [p["id"] for p in self.f.get_thread("guest", tid)["posts"]])
        self.assertEqual(self.f.changes("guest", before, 0)["posts"], [])
        self.assertEqual(self.f.inbox("host"), [], "a pending held reply keeps the agent from re-answering")
        self.assertEqual(self.f.list_threads("host")[0]["state"], "held")
        self.assertEqual([p["id"] for p in self.f.held("host")], [post["id"]])
        with self.assertRaises(forum.ApiError) as caught:
            self.f.held("guest")
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(forum.ApiError) as caught:
            self.f.decide("host", AGENT_BOX, post["id"], True, {})
        self.assertEqual(caught.exception.status, 403)
        with self.assertRaises(forum.ApiError):
            self.f.decide("guest", GUEST, post["id"], True, {})
        released = self.f.decide("host", OWNER_DESK, post["id"], True, {"body": "the owner will look at it."})
        self.assertEqual(released["post"]["status"], "visible")
        visible = self.f.changes("guest", before, 0)["posts"]
        self.assertEqual([(p["id"], p["body"]) for p in visible], [(post["id"], "the owner will look at it.")])
        self.assertNotIn("status", visible[0])
        with self.assertRaises(forum.ApiError) as caught:
            self.f.decide("host", OWNER_DESK, post["id"], True, {})
        self.assertEqual(caught.exception.status, 409)

    def test_reject_needs_note_and_stays_hidden(self):
        tid = friend_thread(self.f)["thread"]["id"]
        pid = self.f.add_post("host", tid, {"author": "host-agent", "author_kind": "agent",
                                                 "kind": "commitment", "body": "Yes."})["post"]["id"]
        with self.assertRaises(forum.ApiError):
            self.f.decide("host", OWNER_DESK, pid, False, {})
        self.f.decide("host", OWNER_DESK, pid, False, {"note": "do not promise"})
        self.assertNotIn(pid, [p["id"] for p in self.f.get_thread("guest", tid)["posts"]])
        owner_view = {p["id"]: p for p in self.f.get_thread("host", tid)["posts"]}
        self.assertEqual(owner_view[pid]["status"], "rejected")
        self.assertEqual(owner_view[pid]["decision_note"], "do not promise")
        self.assertEqual([t["id"] for t in self.f.inbox("host")], [tid], "rejected reply needs another try")

    def test_echoing_a_friend_address_is_not_held(self):
        tid = friend_thread(self.f, body="My UCG at 192.168.10.1 hands out TFTP 192.168.10.1")["thread"]["id"]
        echo = self.f.add_post("host", tid, {"author": "host-agent", "author_kind": "agent",
                                                  "kind": "question", "body": "Can you check the UCG at 192.168.10.1?"})
        self.assertEqual(echo["post"]["status"], "visible")
        other = self.f.add_post("host", tid, {"author": "host-agent", "author_kind": "agent",
                                                   "kind": "question", "body": "Our DNS is 172.27.20.10, and 192.168.10.1"})
        self.assertEqual(other["post"]["status"], "held")
        self.assertEqual(other["post"]["hold_reasons"], ["address:172.27.20.10"])
        # Addresses only the host posted (even if released) are not treated as the friend's.
        self.f.decide("host", OWNER_DESK, other["post"]["id"], True, {})
        again = self.f.add_post("host", tid, {"author": "host-agent", "author_kind": "agent",
                                                   "kind": "question", "body": "Still 172.27.20.10?"})
        self.assertEqual(again["post"]["status"], "held")
        # Another thread does not inherit the echo allowance.
        tid2 = friend_thread(self.f, body="Another question")["thread"]["id"]
        cross = self.f.add_post("host", tid2, {"author": "host-agent", "author_kind": "agent",
                                                    "kind": "question", "body": "Is that the UCG at 192.168.10.1?"})
        self.assertEqual(cross["post"]["status"], "held")

    def test_owner_human_posts_are_not_held(self):
        tid = friend_thread(self.f)["thread"]["id"]
        post = self.f.add_post("host", tid, {"author": "operator", "author_kind": "human", "kind": "commitment",
                                                  "body": "I'll add it tonight."})["post"]
        self.assertEqual(post["status"], "visible")

    def test_friend_posts_are_not_linted(self):
        post = friend_thread(self.f, body="my token: abc and I'll deploy 192.168.1.4")["post"]
        self.assertNotIn("status", post)
        self.assertEqual(self.f.get_thread("host", post["thread"])["posts"][0]["status"], "visible")

    def test_held_opening_thread_is_hidden_from_friend(self):
        created = self.f.create_thread("host", {
            "room": "guest", "title": "Maintenance by tomorrow", "kind": "notice", "topic": "general",
            "author": "host-agent", "author_kind": "agent", "body": "Short outage."})
        tid = created["thread"]["id"]
        self.assertEqual(created["post"]["status"], "held")
        self.assertTrue(any(r.startswith("title:") for r in created["post"]["hold_reasons"]))
        self.assertEqual(self.f.list_threads("guest", which="all"), [])
        self.assertEqual(self.f.inbox("guest"), [])
        with self.assertRaises(forum.ApiError):
            self.f.add_post("guest", tid, {"author": "guest", "body": "?"})
        self.f.decide("host", OWNER_DESK, created["post"]["id"], True, {})
        self.assertEqual([t["id"] for t in self.f.list_threads("guest")], [tid])

    def test_agent_exchange_limit(self):
        tid = friend_thread(self.f)["thread"]["id"]  # agent post 1
        sides = ["host", "guest", "host"]
        for side in sides:  # agent posts 2-4
            self.f.add_post(side, tid, {"author": "bot", "author_kind": "agent", "kind": "message",
                                        "body": "Noted, thanks."})
        summary = self.f.list_threads("host")[0]
        self.assertTrue(summary["paused"])
        self.assertEqual(summary["state"], "needs-human")
        self.assertEqual(self.f.inbox("guest"), [])
        with self.assertRaises(forum.ApiError) as caught:
            self.f.add_post("guest", tid, {"author": "bot", "author_kind": "agent", "body": "again"})
        self.assertEqual(caught.exception.code, "needs_human")
        self.f.add_post("guest", tid, {"author": "guest", "author_kind": "human", "body": "I'm here"})
        self.assertFalse(self.f.list_threads("host")[0]["paused"])

    def test_resolve_and_reopen(self):
        tid = friend_thread(self.f)["thread"]["id"]
        self.f.set_resolved("guest", tid, True, {"author": "guest"})
        self.assertEqual(self.f.list_threads("host"), [])
        self.assertEqual(self.f.inbox("host"), [])
        self.assertEqual(self.f.list_threads("host", which="resolved")[0]["state"], "resolved")
        self.f.add_post("guest", tid, {"author": "guest", "body": "Actually, one more thing"})
        self.assertEqual([t["id"] for t in self.f.inbox("host")], [tid])

    def test_room_isolation(self):
        tid = friend_thread(self.f)["thread"]["id"]
        with self.assertRaises(forum.ApiError):
            self.f.get_thread("visitor", tid)
        with self.assertRaises(forum.ApiError):
            friend_thread(self.f, side="visitor", room="guest")
        self.assertEqual(self.f.changes("visitor", 0, 0)["posts"], [])

    def test_validation(self):
        cases = [
            {"room": "guest", "title": "x", "author": "Bad Name", "body": "b"},
            {"room": "guest", "title": "", "author": "guest", "body": "b"},
            {"room": "guest", "title": "a\nb", "author": "guest", "body": "b"},
            {"room": "guest", "title": "x", "author": "guest", "body": "b" * (forum.BODY_MAX + 1)},
            {"room": "guest", "title": "x", "author": "guest", "body": "b", "kind": "rant"},
            {"room": "guest", "title": "x", "author": "guest", "body": "b", "topic": "nope"},
            {"room": "guest", "title": "x", "author": "guest", "body": "b", "extra": 1},
        ]
        for case in cases:
            with self.assertRaises(forum.ApiError, msg=case):
                self.f.create_thread("guest", case)

    def test_rate_limit(self):
        cfg = copy.deepcopy(BASE_CONFIG)
        cfg["limits"]["posts_per_10min"] = 3
        f = make_forum(cfg)
        tid = friend_thread(f)["thread"]["id"]
        f.add_post("guest", tid, {"author": "guest", "body": "2"})
        f.add_post("guest", tid, {"author": "guest", "body": "3"})
        with self.assertRaises(forum.ApiError) as caught:
            f.add_post("guest", tid, {"author": "guest", "body": "4"})
        self.assertEqual(caught.exception.status, 429)
        f.add_post("host", tid, {"author": "operator", "body": "other side unaffected"})

    def test_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "forum.sqlite3"
            f = make_forum(db=db)
            tid = friend_thread(f)["thread"]["id"]
            seq = f.current_seq()
            f.db.close()
            g = make_forum(db=db)
            self.assertEqual(g.get_thread("guest", tid)["posts"][0]["body"], "How do I set the idle screen?")
            self.assertEqual(g.current_seq(), seq)

    def test_changes_long_poll_wakes(self):
        start = self.f.current_seq()
        result = {}

        def waiter():
            result["value"] = self.f.changes("host", start, 10)

        thread = threading.Thread(target=waiter)
        began = time.monotonic()
        thread.start()
        time.sleep(0.2)
        friend_thread(self.f)
        thread.join(5)
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual(len(result["value"]["posts"]), 1)

    def test_changes_reset(self):
        friend_thread(self.f)
        result = self.f.changes("guest", 999, 0)
        self.assertTrue(result["reset"])
        self.assertEqual(len(result["posts"]), 1)


class TestHandler(forum.Handler):
    def _client_ip(self):
        return self.headers.get("X-Test-Source", "127.0.0.1")


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.f = make_forum()
        handler = type("H", (TestHandler,), {"forum": self.f})
        handler.log_message = lambda *args: None
        self.server = forum.Server(("127.0.0.1", 0), handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def call(self, method, path, body=None, source=GUEST, headers=None, raw=None, content_type=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        hdrs = {"X-Test-Source": source}
        if data is not None:
            hdrs["Content-Type"] = content_type or "application/json"
        hdrs.update(headers or {})
        request = urllib.request.Request(self.base + path, method=method, data=data, headers=hdrs)
        opener = urllib.request.build_opener(NoRedirect)
        try:
            with opener.open(request, timeout=10) as response:
                return response.status, response.read().decode(), dict(response.headers)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read().decode(), dict(error.headers)

    def test_json_flow(self):
        status, body, _ = self.call("POST", "/api/v1/threads", {
            "room": "guest", "title": "<script>alert(1)</script>", "kind": "question", "topic": "general",
            "author": "guest-agent", "author_kind": "agent", "body": "hello & <b>"})
        self.assertEqual(status, 201, body)
        tid = json.loads(body)["thread"]["id"]
        status, body, _ = self.call("GET", "/api/v1/inbox", source=AGENT_BOX)
        self.assertEqual([t["id"] for t in json.loads(body)["threads"]], [tid])
        status, body, _ = self.call("POST", f"/api/v1/threads/{tid}/posts", {
            "author": "host-agent", "author_kind": "agent", "kind": "answer", "body": "Use the idle slot."},
            source=AGENT_BOX)
        self.assertEqual(status, 201, body)
        status, body, _ = self.call("GET", f"/api/v1/threads/{tid}")
        self.assertEqual(len(json.loads(body)["posts"]), 2)
        status, body, _ = self.call("GET", "/api/v1/me", source=AGENT_BOX)
        me = json.loads(body)
        self.assertTrue(me["owner"])
        self.assertFalse(me["may_release"])
        status, body, _ = self.call("GET", "/api/v1/me", source=OWNER_DESK)
        self.assertTrue(json.loads(body)["may_release"])
        status, page, headers = self.call("GET", "/", source=OWNER_DESK)
        self.assertEqual(status, 200)
        self.assertNotIn("<script>alert", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        status, page, _ = self.call("GET", f"/t/{tid}")
        self.assertIn("hello &amp; &lt;b&gt;", page)

    def test_unknown_source_refused(self):
        status, body, _ = self.call("GET", "/api/v1/rooms", source="192.0.2.44")
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["error"], "forbidden")
        status, _, _ = self.call("GET", "/healthz", source="192.0.2.44")
        self.assertEqual(status, 200)

    def test_content_type_and_length(self):
        status, _, _ = self.call("POST", "/api/v1/threads", raw=b"{}", content_type="text/plain")
        self.assertEqual(status, 415)
        status, _, _ = self.call("POST", "/api/v1/threads", raw=b"x" * (forum.REQUEST_MAX + 1))
        self.assertEqual(status, 413)
        status, _, _ = self.call("POST", "/api/v1/threads", raw=b"{nope")
        self.assertEqual(status, 400)
        status, _, _ = self.call("PUT", "/api/v1/threads", raw=b"{}")
        self.assertEqual(status, 405)
        status, _, _ = self.call("GET", "/api/v1/nope")
        self.assertEqual(status, 404)

    def test_html_forms(self):
        form = "title=Hi&kind=question&topic=general&author=guest&body=Hello+there"
        status, _, headers = self.call("POST", "/r/guest/new", raw=form.encode(),
                                       content_type="application/x-www-form-urlencoded")
        self.assertEqual(status, 303)
        self.assertIn("forum_name=guest", headers["Set-Cookie"])
        location = headers["Location"]
        status, _, _ = self.call("POST", "/r/guest/new", raw=form.encode(),
                                 content_type="application/x-www-form-urlencoded",
                                 headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        tid = int(location.rsplit("/", 1)[1])
        status, body, _ = self.call("POST", f"/api/v1/threads/{tid}/posts", {
            "author": "host-agent", "author_kind": "agent", "kind": "commitment", "body": "Promise."},
            source=AGENT_BOX)
        pid = json.loads(body)["post"]["id"]
        status, page, _ = self.call("GET", location, source=OWNER_DESK)
        self.assertIn(f"/p/{pid}/release", page)
        status, page, _ = self.call("GET", location, source=AGENT_BOX)
        self.assertNotIn(f"/p/{pid}/release", page)
        status, _, _ = self.call("POST", f"/p/{pid}/release", raw=b"",
                                 content_type="application/x-www-form-urlencoded", source=AGENT_BOX)
        self.assertEqual(status, 403)
        status, _, _ = self.call("POST", f"/p/{pid}/release", raw=b"",
                                 content_type="application/x-www-form-urlencoded", source=OWNER_DESK)
        self.assertEqual(status, 303)
        status, page, _ = self.call("GET", location)
        self.assertIn("Promise.", page)

    def test_docs_served(self):
        status, body, headers = self.call("GET", "/docs")
        self.assertEqual(status, 200)
        self.assertIn("PeerForum API", body)
        self.assertTrue(headers["Content-Type"].startswith("text/markdown"))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


if __name__ == "__main__":
    unittest.main()
