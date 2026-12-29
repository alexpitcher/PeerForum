import base64
import hashlib
import json
import threading
import unittest
import urllib.request
import urllib.error

import forum
from setup import build_config


class AuthTests(unittest.TestCase):
    def setUp(self):
        data, self.tokens = build_config("./unused", "127.0.0.1")
        data["sides"].append({"id": "other", "title": "Other", "sources": ["127.0.0.3/32"]})
        self.tokens["other"] = "test-only-other-token"
        data["accounts"].append({"name": "other", "side": "other", "kind": "human",
                                 "token_sha256": hashlib.sha256(self.tokens["other"].encode()).hexdigest()})
        self.f = forum.Forum(forum.Config(data), ":memory:")
        self.server = forum.make_server(self.f, port=0)
        self.base = "http://127.0.0.1:" + str(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.f.db.close()

    def request(self, path, actor=None, body=None, basic=False, headers=None, raw=None):
        h = dict(headers or {})
        if actor:
            auth = self.tokens[actor]
            if basic:
                auth = base64.b64encode(f"{actor}:{auth}".encode()).decode()
            h["Authorization"] = ("Basic " if basic else "Bearer ") + auth
        if body is not None:
            raw = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=raw, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode()

    def test_authentication_and_health(self):
        self.assertEqual(self.request("/healthz"), (200, json.dumps({"status":"ok"}, indent=1) + "\n"))
        self.assertEqual(self.request("/api/v1/rooms")[0], 401)
        self.assertEqual(self.request("/api/v1/rooms", headers={"X-Forwarded-For":"127.0.0.1"})[0], 401)
        self.assertEqual(self.request("/api/v1/me", headers={"Authorization":"Bearer wrong"})[0], 401)
        status, body = self.request("/api/v1/me", "host-agent")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["author_kind"], "agent")
        self.assertFalse(json.loads(body)["may_release"])
        self.assertEqual(self.request("/", "owner", basic=True)[0], 200)
        self.assertEqual(self.request("/", "host-agent", basic=True)[0], 401)
        self.assertEqual(self.request("/api/v1/me", "owner", basic=True)[0], 401)

    def test_foreign_rooms_hold_and_review(self):
        status, raw = self.request("/api/v1/threads", "guest-agent", {
            "room":"general", "title":"Help", "body":"Can I change something?"})
        self.assertEqual(status, 201)
        tid = json.loads(raw)["thread"]["id"]
        path = f"/api/v1/threads/{tid}"
        self.assertEqual(self.request(path, "other")[0], 404)
        self.assertEqual(self.request(path + "/posts", "host-agent", {
            "author":"owner", "author_kind":"human", "kind":"commitment", "body":"We will deploy"})[0], 403)
        status, raw = self.request(path + "/posts", "host-agent", {
            "kind":"commitment", "body":"We will deploy"})
        self.assertEqual(status, 201)
        post = json.loads(raw)["post"]
        self.assertEqual((post["author"], post["status"]), ("host-agent", "held"))
        self.assertNotIn("We will deploy", self.request(path, "guest")[1])
        release = f"/api/v1/posts/{post['id']}/release"
        self.assertEqual(self.request(release, "host-agent", {})[0], 403)
        self.assertEqual(self.request(release, "guest", {})[0], 403)
        self.assertEqual(self.request(release, "owner", {"body":"The owner will investigate."})[0], 200)
        self.assertIn("The owner will investigate.", self.request(path, "guest")[1])

    def test_browser_origin_and_author_binding(self):
        form = b"title=Hello&body=Test&topic=general&author=host-agent"
        headers = {"Content-Type":"application/x-www-form-urlencoded"}
        self.assertEqual(self.request("/r/general/new", "owner", basic=True, headers=headers, raw=form)[0], 403)
        self.assertEqual(self.request("/r/general/new", "owner", basic=True, headers={
            **headers, "Origin":"null"}, raw=form)[0], 403)
        self.assertEqual(self.request("/r/general/new", "owner", basic=True, headers={
            **headers, "Origin":"http://evil.example"}, raw=form)[0], 403)
        # urllib redirects lose custom Basic header on some versions; the DB is the assertion.
        self.request("/r/general/new", "owner", basic=True, headers={
            **headers, "Origin":self.base}, raw=form)
        threads = self.f.list_threads("host")
        self.assertEqual(len(threads), 1)
        self.assertEqual(self.f.get_thread("host", threads[0]["id"])["posts"][0]["author"], "owner")
