#!/usr/bin/env python3
"""Checks ticktick.py against a fake TickTick, so no real task is touched: python3 verify.py"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 47943
INBOX, CODE = "inbox1", "c0de"
D1, D2 = "2026-12-24T02:00:00.000+0000", "2026-12-25T02:00:00.000+0000"
tasks = {}
completed, ranges = [], []
fail = {}


def reset():
    tasks.clear(), completed.clear(), fail.clear()
    tasks["a1"] = {"id": "a1", "projectId": CODE, "title": "A1 One ", "startDate": D1, "dueDate": D1, "status": 0,
                   "isAllDay": False, "kind": "TEXT",
                   "content": "x\n- [x] [15 3Sum](https://l/3)\n- [ ] reply \\(3 can\\)\n- plain"}
    tasks["b1"] = {"id": "b1", "projectId": INBOX, "title": "B1 Routine", "startDate": D1, "dueDate": D1, "status": 0,
                   "isAllDay": False, "repeatFlag": "RRULE:FREQ=DAILY", "kind": "CHECKLIST",
                   "items": [{"title": "two", "status": 0, "sortOrder": 2}, {"title": "one", "status": 1, "sortOrder": 1}]}
    tasks["n1"] = {"id": "n1", "projectId": CODE, "title": "Note", "status": 0, "kind": "NOTE"}


class Fake(BaseHTTPRequestHandler):
    def send(self, status, body=None):
        data = b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "/open/v1/project")
        self.send_header("Content-Length", str(len(data) + fail.get("missing", 0)))
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path[len("/open/v1"):]
        assert self.headers["Authorization"] == "Bearer secret"
        if fail.get("status") and path.endswith(fail.get("path", "")):
            return self.send(fail["status"], fail.get("body", {}))
        if path == "/project":
            return self.send(200, [{"id": CODE, "name": "\U0001F4BB Code", "color": "#F678AC"}])
        if path == "/task/undone":
            ranges.append(json.loads(body))
            if "list" in fail:
                return self.send(200, fail["list"])
            return self.send(200, [t for t in tasks.values() if t["status"] == 0])
        _, _, project, _, task, *rest = path.split("/")
        found = tasks.get(task)
        if not found or found["projectId"] != project:
            return self.send(404, {})
        if not rest:
            return self.send(200, found)
        completed.append((task, found["startDate"]))
        if found.get("repeatFlag"):
            found["startDate"] = found["dueDate"] = D2
        else:
            found["status"] = 2
        self.send(200)

    do_GET = do_POST = handle_any

    def log_message(self, *args):
        pass


def call(method, path, body=None, origin="t3code://app", ctype="application/json", host=None):
    headers = {k: v for k, v in (("Origin", origin), ("Content-Type", ctype), ("Host", host)) if v}
    data = None if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
    request = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", method=method, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None, response.headers
    except urllib.error.HTTPError as error:
        raw = error.read()
        return error.code, json.loads(raw) if raw else None, error.headers


def check(name, got, want):
    if got != want:
        raise SystemExit(f"FAIL {name}\n  got  {got!r}\n  want {want!r}")
    print(f"ok   {name}")


def done(task, project, start=D1, due=D1, **kw):
    return call("POST", "/complete", {"projectId": project, "taskId": task, "startDate": start, "dueDate": due}, **kw)


fake = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=fake.serve_forever, daemon=True).start()
with tempfile.TemporaryDirectory() as tmp:
    token = os.path.join(tmp, "token")
    env = {**os.environ, "T3_TICKTICK_PORT": str(PORT), "T3_TICKTICK_TOKEN_FILE": token,
           "T3_TICKTICK_API": f"http://127.0.0.1:{fake.server_port}"}
    service = subprocess.Popen([sys.executable, os.path.join(HERE, "ticktick.py")], env=env, stdout=subprocess.DEVNULL)
    try:
        reset()
        for _ in range(50):
            try:
                call("GET", "/health")
                break
            except OSError:
                time.sleep(0.1)
        check("no token says so", call("GET", "/today")[:2], (503, {"error": f"No TickTick token in {token}"}))
        with open(token, "w") as f:
            f.write("secret\n")
        status, body, headers = call("GET", "/today")
        rows = {t["id"]: t for t in body["tasks"]}
        check("lists tasks, not notes", (status, sorted(rows)), (200, ["a1", "b1"]))
        check("project names", (rows["a1"]["project"], rows["b1"]["project"]),
              ({"name": "Code", "color": "#F678AC"}, {"name": "Inbox", "color": None}))
        check("checklist from notes", rows["a1"]["checklist"],
              [{"title": "15 3Sum", "done": True}, {"title": "reply (3 can)", "done": False}])
        check("checklist from items, in order", rows["b1"]["checklist"],
              [{"title": "one", "done": True}, {"title": "two", "done": False}])
        check("title trimmed, repeats set", (rows["a1"]["title"], rows["a1"]["repeats"], rows["b1"]["repeats"]),
              ("A1 One", False, True))
        check("cors", headers["Access-Control-Allow-Origin"], "t3code://app")
        reads = len(ranges)
        call("GET", "/today")
        check("cached", len(ranges), reads)
        call("GET", "/today?fresh=1")
        check("fresh skips the cache", len(ranges), reads + 1)

        check("complete", done("a1", CODE)[:2], (200, {"result": "done"}))
        check("completion clears the cache", [t["id"] for t in call("GET", "/today")[1]["tasks"]], ["b1"])
        check("again: already done", done("a1", CODE)[:2], (200, {"result": "already-done"}))
        check("repeating task", done("b1", INBOX, "2026-12-24T11:00:00.000+0900")[:2], (200, {"result": "done"}))
        check("again: next day's task untouched", done("b1", INBOX)[:2], (200, {"result": "changed"}))
        check("unknown task", done("zz", CODE)[:2], (200, {"result": "changed"}))
        check("completed exactly once each", completed, [("a1", D1), ("b1", D1)])

        reset()
        plain = D1.replace(".000", "")
        check("shown without a fraction, stored with one", done("a1", CODE, plain, plain)[:2], (200, {"result": "done"}))
        reset()
        check("another fraction is another date", done("a1", CODE, D1.replace(".000", ".900"))[:2], (200, {"result": "changed"}))
        tasks["a1"].update(startDate=plain, dueDate=plain)
        shown = next(t for t in call("GET", "/today?fresh=1")[1]["tasks"] if t["id"] == "a1")
        check("listed and stored without a fraction", done("a1", CODE, shown["startDate"], shown["dueDate"])[:2],
              (200, {"result": "done"}))

        reset()
        results = []
        threads = [threading.Thread(target=lambda: results.append(done("b1", INBOX)[1]["result"])) for _ in range(5)]
        [t.start() for t in threads], [t.join() for t in threads]
        check("five at once complete one", (sorted(results), len(completed)), (["changed"] * 4 + ["done"], 1))

        check("other origin refused", (done("a1", CODE, origin="https://evil.example")[0],
                                       call("GET", "/today", origin="https://evil.example")[0]), (403, 403))
        check("other host refused", call("GET", "/today", host="evil.example")[0], 403)
        check("text/plain refused", done("a1", CODE, ctype="text/plain")[0], 415)
        check("bad id refused", (done("../a1", CODE)[0], done("a1\n", CODE)[0]), (400, 400))
        check("bad json refused", (call("POST", "/complete", b"[]")[0], call("POST", "/complete", b"{")[0]), (400, 400))
        status, _, headers = call("OPTIONS", "/complete")
        check("preflight", (status, headers["Access-Control-Allow-Methods"], headers["Access-Control-Allow-Headers"]),
              (204, "GET, POST", "Content-Type"))
        check("nothing completed by refused calls", len(completed), 1)
        # The packaged app strips Origin on the way out, and its page still needs the CORS answer.
        for method, path, body in (("GET", "/today", None), ("OPTIONS", "/complete", None)):
            check(f"cors without an Origin: {method}",
                  call(method, path, body, origin=None)[2]["Access-Control-Allow-Origin"], "t3code://app")
        status, body, headers = done("a1", CODE, origin=None)
        check("complete without an Origin", (status, body, headers["Access-Control-Allow-Origin"]),
              (200, {"result": "done"}, "t3code://app"))
        reset()
        tasks["a1"]["status"] = -1
        check("abandoned is not done", done("a1", CODE)[:2], (200, {"result": "changed"}))
        reset()
        tasks["a1"]["title"] = None
        check("a task without a title", {t["id"]: t["title"] for t in call("GET", "/today?fresh=1")[1]["tasks"]},
              {"a1": "", "b1": "B1 Routine"})
        reset()
        fail["missing"] = 5
        check("cut-off list", call("GET", "/today?fresh=1")[0], 504)
        check("cut-off read before the write", (done("a1", CODE)[0], completed), (503, []))
        fail.clear()
        fail.update(status=302, path="/complete")
        check("a redirected write is not done", done("a1", CODE)[:2], (502, {"error": "TickTick answered 302"}))
        reset()
        fail.update(status=500, path="/complete")
        check("failed write is not a refusal", done("a1", CODE)[:2], (504, {"error": "TickTick answered 500"}))
        fail.update(status=200, body=b"<html>")
        check("unreadable write answer is not a refusal", done("a1", CODE)[0], 504)
        fail.pop("body")
        fail["status"] = 429
        check("limited write is a refusal", done("a1", CODE)[0], 502)
        fail.clear()
        for shape in (None, {}, False, b"<html>"):
            fail["list"] = shape
            check(f"{shape!r} is not an empty list", call("GET", "/today?fresh=1")[0], 502)
        fail.clear()
        fail["status"] = 401
        check("refused token says so", call("GET", "/today?fresh=1")[:2], (502, {"error": "TickTick refused the token"}))
        fail["status"] = 500
        check("failed read before the write", done("a1", CODE)[:2], (503, {"error": "TickTick answered 500"}))
        fake.shutdown(), fake.server_close()
        check("TickTick down", call("GET", "/today?fresh=1")[0], 504)
    finally:
        service.terminate()
        service.wait()
print("all checks passed")
