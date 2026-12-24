#!/usr/bin/env python3
"""Today's TickTick tasks for the T3 Code desktop UI. See ../README.md.

GET /today[?fresh=1] -> {"tasks": [...]}   undone tasks of the last 14 days, today included, JST
GET /task?projectId=&taskId=               -> {"task": {...}}      one task with its notes, checklist items and etag
POST /update {projectId, taskId, etag, changes} -> {"result": "saved" | "changed", "task": {...}}
     changes: any of title, notes, priority (0, 1, 3, 5), item {id, done}, when {day, time or null}
POST /complete {projectId, taskId, startDate, dueDate} -> {"result": "done" | "already-done" | "changed"}
Failures answer {"error": "..."} with a 4xx or 5xx. A 504 to a POST means TickTick may have done it anyway.
"""
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PORT = int(os.environ.get("T3_TICKTICK_PORT", "47143"))
API = os.environ.get("T3_TICKTICK_API", "https://api.ticktick.com") + "/open/v1"
TOKEN_FILE = os.environ.get("T3_TICKTICK_TOKEN_FILE", os.path.expanduser("~/.config/t3-ticktick/token"))
ALLOWED_ORIGIN = "t3code://app"
JST = timezone(timedelta(hours=9))
CACHE_SECONDS = 5
PROJECT_CACHE_SECONDS = 600
UPSTREAM_TIMEOUT = 15
MAX_BODY = 1024 * 1024
ID = re.compile(r"[A-Za-z0-9]{1,64}")
CHECK_LINE = re.compile(r"^\s*[-*+] \[([ xX])\] (.+)$")

# Held for every TickTick call, so a list read never overlaps a completion.
lock = threading.Lock()
today_cache = None
project_cache = None


class Failure(Exception):
    """`refused`: TickTick did nothing, as opposed to an answer that leaves it open."""
    def __init__(self, status, message, refused=False):
        super().__init__(message)
        self.status = status
        self.refused = refused


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """urllib would follow one from a write as a read, and report that the write worked."""
    def redirect_request(self, *args):
        return None


opener = urllib.request.build_opener(NoRedirects)


def api(method, path, body=None):
    try:
        with open(TOKEN_FILE) as f:
            token = f.read().strip()
    except OSError:
        token = ""
    if not token:
        raise Failure(503, f"No TickTick token in {TOKEN_FILE}", refused=True)
    request = urllib.request.Request(
        API + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with opener.open(request, timeout=UPSTREAM_TIMEOUT) as response:
            raw = response.read()
        return json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise Failure(502, "TickTick refused the token", refused=True)
        if error.code == 404:
            raise Failure(404, "TickTick has no such task", refused=True)
        if error.code == 429:
            raise Failure(502, "TickTick is limiting requests; try again in a minute", refused=True)
        raise Failure(502, f"TickTick answered {error.code}", refused=error.code < 500)
    except ValueError:
        raise Failure(502, "TickTick returned something unexpected")
    except (OSError, http.client.HTTPException) as error:
        raise Failure(504, f"TickTick did not answer: {getattr(error, 'reason', error)}")


def instant(value):
    """A TickTick date as a datetime, None when absent."""
    if not value:
        return None
    # Its docs show dates with and without a fraction of a second.
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z" if "." in value else "%Y-%m-%dT%H:%M:%S%z")


def plain(text):
    """Markdown links as their text, without TickTick's backslash escapes."""
    text = re.sub(r"(?<!\\)\[((?:\\.|[^\]\\])*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"\\([\\`*_{}\[\]()#+\-.!~|>])", r"\1", text).strip()


def checklist(task):
    if task.get("items"):
        items = sorted(task["items"], key=lambda item: item.get("sortOrder") or 0)
        return [{"title": (item.get("title") or "").strip(), "done": item.get("status", 0) != 0} for item in items]
    lines = map(CHECK_LINE.match, (task.get("content") or "").splitlines())
    return [{"title": plain(line[2]), "done": line[1] != " "} for line in lines if line]


def projects():
    global project_cache
    if project_cache is None or time.monotonic() - project_cache[0] > PROJECT_CACHE_SECONDS:
        found = {}
        for project in api("GET", "/project") or []:
            name = project.get("name") or ""
            found[project["id"]] = {"name": re.sub(r"^\W+", "", name) or name, "color": project.get("color")}
        project_cache = (time.monotonic(), found)
    return project_cache[1]


def project_of(project_id):
    if project_id.startswith("inbox"):
        return {"name": "Inbox", "color": None}
    return projects().get(project_id) or {"name": "", "color": None}


def row(task):
    return {
        "id": task["id"],
        "projectId": task["projectId"],
        "project": project_of(task["projectId"]),
        "title": (task.get("title") or "").strip(),
        "startDate": task.get("startDate"),
        "dueDate": task.get("dueDate"),
        "isAllDay": bool(task.get("isAllDay")),
        "repeats": bool(task.get("repeatFlag")),
        "checklist": checklist(task),
    }


def notes_field(task):
    """TickTick keeps the notes of a task with checklist items apart from other notes."""
    return "desc" if task.get("kind") == "CHECKLIST" else "content"


def detail(task):
    items = sorted(task.get("items") or [], key=lambda item: item.get("sortOrder") or 0)
    return {
        **row(task),
        "etag": task.get("etag") or "",
        "open": task.get("status", 0) == 0,
        "notes": task.get(notes_field(task)) or "",
        "priority": task.get("priority") or 0,
        "tags": task.get("tags") or [],
        "items": [{"id": item["id"], "title": (item.get("title") or "").strip(), "done": item.get("status", 0) != 0}
                  for item in items],
    }


def today(fresh):
    global today_cache
    with lock:
        if not fresh and today_cache is not None and time.monotonic() - today_cache[0] < CACHE_SECONDS:
            return today_cache[1]
        midnight = datetime.now(JST).replace(hour=0, minute=0, second=0, microsecond=0)
        stamp = lambda when: when.strftime("%Y-%m-%dT%H:%M:%S.000%z")
        # The API allows at most 14 days in one range.
        tasks = api("POST", "/task/undone", {
            "startDate": stamp(midnight - timedelta(days=13)),
            "endDate": stamp(midnight + timedelta(days=1, seconds=-1)),
        })
        # Anything but a list is a failure: an empty list would read as "nothing left to do".
        if not isinstance(tasks, list):
            raise Failure(502, "TickTick returned something unexpected")
        body = {"tasks": [row(task) for task in tasks if task.get("status", 0) == 0 and task.get("kind") != "NOTE"]}
        today_cache = (time.monotonic(), body)
        return body


def read_task(project_id, task_id):
    task = api("GET", f"/project/{project_id}/task/{task_id}")
    if not isinstance(task, dict) or task.get("id") != task_id:
        raise Failure(502, "TickTick returned an unexpected task")
    return task


def read_before_write(project_id, task_id):
    """A read that fails here is no doubt about the write: a 504 would say there is one."""
    try:
        return read_task(project_id, task_id)
    except Failure as failure:
        raise Failure(404 if failure.status == 404 else 503, str(failure))


def write(path, body=None):
    try:
        return api("POST", path, body)
    except Failure as failure:
        if failure.refused:
            raise
        raise Failure(504, str(failure))


def one_task(project_id, task_id):
    with lock:
        return {"task": detail(read_task(project_id, task_id))}


def upstream_changes(task, changes):
    """The fields to send for `changes`; TickTick keeps every field that is left out."""
    body = {}
    if "title" in changes:
        body["title"] = changes["title"].strip()
        if not body["title"]:
            raise Failure(400, "A task needs a title")
    if "notes" in changes:
        body[notes_field(task)] = changes["notes"] + ""
    if "priority" in changes:
        if changes["priority"] not in (0, 1, 3, 5):
            raise Failure(400, "bad priority")
        body["priority"] = changes["priority"]
    if "item" in changes:
        # The items are sent as a whole, each as TickTick had it.
        items = [dict(item) for item in task.get("items") or []]
        found = [item for item in items if item["id"] == changes["item"]["id"]]
        if not found:
            raise Failure(400, "no such checklist item")
        found[0]["status"] = 1 if changes["item"]["done"] else 0
        body["items"] = items
    if "when" in changes:
        # The API drops the length of a task that has one.
        if instant(task.get("startDate")) != instant(task.get("dueDate")):
            raise Failure(400, "This task has a start and an end; change them in TickTick")
        time_of_day = changes["when"]["time"]
        when = datetime.strptime(f"{changes['when']['day']} {time_of_day or '00:00'}", "%Y-%m-%d %H:%M")
        stamp = when.replace(tzinfo=JST).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000%z")
        body.update(startDate=stamp, dueDate=stamp, isAllDay=time_of_day is None)
    if not body:
        raise Failure(400, "no changes")
    return body


def update(project_id, task_id, etag, changes):
    global today_cache
    with lock:
        try:
            task = read_before_write(project_id, task_id)
            # TickTick itself takes an update made from an old copy.
            if task.get("status", 0) != 0 or (task.get("etag") or "") != etag:
                return {"result": "changed", "task": detail(task)}
            body = upstream_changes(task, changes)
            write(f"/task/{task_id}", {"id": task_id, "projectId": project_id, **body})
            try:
                return {"result": "saved", "task": detail(read_task(project_id, task_id))}
            except Failure as failure:
                raise Failure(504, str(failure))
        finally:
            today_cache = None


def complete(project_id, task_id, start, due):
    global today_cache
    with lock:
        try:
            try:
                task = read_before_write(project_id, task_id)
            except Failure as failure:
                if failure.status == 404:
                    return "changed"
                raise
            status = task.get("status", 0)
            if status == 2:
                return "already-done"
            if status != 0:
                return "changed"
            # A repeating task keeps its id and only moves its dates, so other dates mean another day's task.
            if instant(task.get("startDate")) != start or instant(task.get("dueDate")) != due:
                return "changed"
            write(f"/project/{project_id}/task/{task_id}/complete")
            return "done"
        finally:
            today_cache = None


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, body=None, extra=()):
        data = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        for name, value in (*self.cors_headers(), *extra):
            self.send_header(name, value)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def cors_headers(self):
        # Always sent: the packaged app strips Origin from its requests but still checks the answer.
        return (("Access-Control-Allow-Origin", ALLOWED_ORIGIN), ("Vary", "Origin"))

    def allowed(self):
        """Web pages always send their Origin with a POST, so none means the app or a local program."""
        if self.headers.get("Host") not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
            self.reply(403, {"error": "host not allowed"})
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin != ALLOWED_ORIGIN:
            self.reply(403, {"error": "origin not allowed"})
            return False
        return True

    def answer(self, work):
        try:
            self.reply(200, work())
        except Failure as failure:
            self.reply(failure.status, {"error": str(failure)})
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            print(f"unexpected answer: {error!r}", flush=True)
            self.reply(502, {"error": "TickTick returned something unexpected"})

    def do_OPTIONS(self):
        if self.allowed():
            self.reply(204, extra=(("Access-Control-Allow-Methods", "GET, POST"),
                                   ("Access-Control-Allow-Headers", "Content-Type"),
                                   # Chromium asks this before a page may call a local address.
                                   ("Access-Control-Allow-Private-Network", "true")))

    def do_GET(self):
        if not self.allowed():
            return
        url = urlsplit(self.path)
        if url.path == "/health":
            return self.reply(200, {"ok": True})
        if url.path == "/task":
            query = parse_qs(url.query)
            ids = [query.get(name, [""])[0] for name in ("projectId", "taskId")]
            if not all(map(ID.fullmatch, ids)):
                return self.reply(400, {"error": "bad request"})
            return self.answer(lambda: one_task(*ids))
        if url.path != "/today":
            return self.reply(404, {"error": "not found"})
        self.answer(lambda: today(fresh="fresh" in parse_qs(url.query)))

    def do_POST(self):
        if not self.allowed():
            return
        path = urlsplit(self.path).path
        if path not in ("/complete", "/update"):
            return self.reply(404, {"error": "not found"})
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {"error": "send application/json"})
        try:
            length = int(self.headers.get("Content-Length", ""))
            if not 0 < length <= MAX_BODY:
                raise ValueError("body size")
            body = json.loads(self.rfile.read(length))
            project_id, task_id = body["projectId"], body["taskId"]
            if not ID.fullmatch(project_id) or not ID.fullmatch(task_id):
                raise ValueError("ids")
            if path == "/update":
                etag, changes = body["etag"], body["changes"]
                if not isinstance(changes, dict):
                    raise ValueError("changes")
            else:
                start, due = instant(body["startDate"]), instant(body["dueDate"])
        except (KeyError, TypeError, ValueError):
            return self.reply(400, {"error": "bad request"})
        if path == "/update":
            return self.answer(lambda: update(project_id, task_id, etag, changes))
        self.answer(lambda: {"result": complete(project_id, task_id, start, due)})

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} {fmt % args}", flush=True)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
