"""Run against a fresh setup, with a real server. Can be used for Docker or native."""
import json
import time
import urllib.request
import urllib.error
from pathlib import Path

BASE = "http://127.0.0.1:18082"


def call(path, actor=None, data=None):
    headers = {}
    if actor:
        headers["Authorization"] = "Bearer " + Path(f"runtime/{actor}.token").read_text().strip()
    if data is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(data).encode()
    req = urllib.request.Request(BASE + path, headers=headers, data=data)
    with urllib.request.urlopen(req, timeout=5) as response:
        return json.load(response)


for _ in range(30):
    try:
        call("/healthz")
        break
    except (OSError, urllib.error.URLError):
        time.sleep(1)
else:
    raise RuntimeError("forum failed readiness")

assert call("/api/v1/me", "guest-agent")["author_kind"] == "agent"
try:
    call("/api/v1/rooms")
except urllib.error.HTTPError as e:
    assert e.code == 401
else:
    raise AssertionError("unauthenticated request accepted")
t = call("/api/v1/threads", "guest-agent", {"room":"general","title":"Smoke","body":"Test"})["thread"]["id"]
path = f"/api/v1/threads/{t}"
post = call(path + "/posts", "host-agent", {"kind":"commitment","body":"We will deploy"})["post"]
assert post["status"] == "held"
assert len(call(path, "guest")["posts"]) == 1
decision = f"/api/v1/posts/{post['id']}/release"
try:
    call(decision, "host-agent", {})
except urllib.error.HTTPError as e:
    assert e.code == 403
else:
    raise AssertionError("agent released its post")
call(decision, "owner", {"body":"The owner will investigate."})
assert call(path, "guest")["posts"][-1]["body"] == "The owner will investigate."
Path("runtime/smoke-thread").write_text(str(t))
print("HTTP smoke passed")
