"""Exercise first-run onboarding and persistence through the same HTTP interface as users."""
import http.cookiejar
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:18082"
STATE = Path("runtime/container-smoke.json")


def request(path, token=None, data=None, opener=None, form=False, expected=200):
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    if data is not None:
        if form:
            headers.update({"Content-Type": "application/x-www-form-urlencoded", "Origin": BASE})
            data = urllib.parse.urlencode(data).encode()
        else:
            headers["Content-Type"] = "application/json"
            data = json.dumps(data).encode()
    req = urllib.request.Request(BASE + path, headers=headers, data=data)
    try:
        response = (opener or urllib.request).open(req, timeout=5) if opener else urllib.request.urlopen(req, timeout=5)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        assert response.status == expected, (path, response.status, expected)
        body = response.read().decode()
        return json.loads(body) if path.startswith("/api/") and expected < 400 else body


def browser(name, password):
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    assert "Sign in" in request("/", opener=op)
    assert "Sign out" in request("/login", data={"name": name, "password": password}, opener=op, form=True)
    return op


def create(op, name, side, kind):
    page = request("/admin/create-account", data={"name": name,"side": side,"kind": kind}, opener=op, form=True)
    return re.search(r"readonly value='([^']+)'", page).group(1)


for _ in range(60):
    try:
        request("/healthz")
        break
    except OSError:
        time.sleep(1)
else:
    raise RuntimeError("readiness failed")

if len(sys.argv) > 1 and sys.argv[1] == "restart":
    saved = json.loads(STATE.read_text())
    assert request("/api/v1/threads/" + str(saved["thread"]), saved["guest"])["posts"][-1]["body"] == "The owner will investigate."
    assert "Administration" in request("/admin", opener=browser("owner", saved["owner"]))
    print("Replacement preserved credentials and posts")
    sys.exit(0)

logs = Path(os.environ["PEERFORUM_SMOKE_LOG"]).read_text() if os.environ.get("PEERFORUM_SMOKE_LOG") else subprocess.check_output(["docker", "compose", "logs", "--no-color"], text=True)
owner = re.search(r"Initial password: (\S+)", logs).group(1)
op = browser("owner", owner)
assert "Administration" in request("/admin", opener=op)
guest = create(op, "guest", "guest", "human")
guest_agent = create(op, "guest-agent", "guest", "agent")
host_agent = create(op, "host-agent", "host", "agent")
request("/admin/create-peer", data={"name":"other", "title":"Other peer"}, opener=op, form=True)
other = create(op, "other-agent", "other", "agent")
assert [r["id"] for r in request("/api/v1/rooms", other)["rooms"]] == ["other"]
assert request("/api/v1/me", guest_agent)["author_kind"] == "agent"
request("/api/v1/rooms", expected=401)
request("/admin", opener=browser("guest", guest), expected=403)
t = request("/api/v1/threads", guest_agent, {"room":"general","title":"Smoke","body":"Test"}, expected=201)["thread"]["id"]
path = f"/api/v1/threads/{t}"
request(path, other, expected=404)
post = request(path + "/posts", host_agent, {"kind":"commitment","body":"We will deploy"}, expected=201)["post"]
assert post["status"] == "held"
assert len(request(path, guest)["posts"]) == 1
decision = f"/api/v1/posts/{post['id']}/release"
request(decision, host_agent, {}, expected=403)
request(decision, owner, {"body":"The owner will investigate."})
assert request(path, guest)["posts"][-1]["body"] == "The owner will investigate."
page = request("/admin/rotate-account", data={"name":"guest-agent"}, opener=op, form=True)
new_token = re.search(r"readonly value='([^']+)'", page).group(1)
request("/api/v1/me", guest_agent, expected=401)
assert request("/api/v1/me", new_token)["author"] == "guest-agent"
request("/admin/revoke-account", data={"name":"other-agent"}, opener=op, form=True)
request("/api/v1/me", other, expected=401)
request("/admin/revoke-account", data={"name":"owner"}, opener=op, form=True, expected=409)
STATE.parent.mkdir(mode=0o700, exist_ok=True)
STATE.write_text(json.dumps({"owner": owner, "guest": guest, "thread": t}))
STATE.chmod(0o600)
assert "Sign in" in request("/logout", data={}, opener=op, form=True)
assert "Sign in" in request("/", opener=op)
print("First-run HTTP smoke passed")
