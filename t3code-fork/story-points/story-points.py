#!/usr/bin/env python3
"""Story points for Azure DevOps work items, for the T3 Code desktop UI. See ../README.md.

GET /story-points?ids=org/123,org/456 -> {"org/123": 3, "org/456": null}
A number, null when the item has none, absent when it can't be read.
"""
import json
import os
import re
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PORT = int(os.environ.get("T3_STORY_POINTS_PORT", "47142"))
ALLOWED_ORIGIN = "t3code://app"
MAX_IDS = 200
RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"
FIELD = "Microsoft.VSTS.Scheduling.StoryPoints"
ORG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*$")
AZ = ["az", os.path.expanduser("~/.local/bin/az")]


def az_batch(org, ids):
    args = ["rest", "--method", "post",
            "--url", f"https://dev.azure.com/{org}/_apis/wit/workitemsbatch?api-version=7.1",
            "--resource", RESOURCE,
            "--body", json.dumps({"ids": ids, "fields": ["System.Id", FIELD], "errorPolicy": "omit"}),
            "--output", "json"]
    for az in AZ:
        try:
            out = subprocess.run([az, *args], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, timeout=20, check=True).stdout
            return json.loads(out)["value"]
        except FileNotFoundError:
            continue
        except Exception:
            return None
    return None


def story_points(refs):
    by_org = {}
    for org, item in refs:
        by_org.setdefault(org, set()).add(item)
    points = {}
    for org, ids in by_org.items():
        items = az_batch(org, sorted(ids))
        if not isinstance(items, list):
            continue
        for entry in items:
            fields = entry.get("fields", {}) if isinstance(entry, dict) else {}
            item, value = fields.get("System.Id"), fields.get(FIELD)
            if isinstance(item, int) and item in ids:
                ok = isinstance(value, (int, float)) and not isinstance(value, bool)
                points[f"{org}/{item}"] = value if ok else None
    return points


def parse_ids(raw):
    refs = []
    for ref in filter(None, raw.split(",")):
        org, _, item = ref.rpartition("/")
        if not ORG.match(org) or not item.isdigit() or int(item) <= 0:
            continue
        refs.append((org, int(item)))
    return refs


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, body=None, extra=()):
        data = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        for name, value in extra:
            self.send_header(name, value)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def cors(self):
        if self.headers.get("Host") not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
            self.reply(403, {"error": "host not allowed"})
            return None
        origin = self.headers.get("Origin")
        if origin is not None and origin != ALLOWED_ORIGIN:
            self.reply(403, {"error": "origin not allowed"})
            return None
        # Always sent: the packaged app strips Origin from its requests but still checks the answer.
        return [("Access-Control-Allow-Origin", ALLOWED_ORIGIN), ("Vary", "Origin")]

    def do_GET(self):
        headers = self.cors()
        if headers is None:
            return
        url = urlsplit(self.path)
        if url.path == "/health":
            return self.reply(200, {"ok": True}, headers)
        if url.path != "/story-points":
            return self.reply(404, {"error": "not found"}, headers)
        refs = parse_ids(",".join(parse_qs(url.query).get("ids", [])))
        if len(refs) > MAX_IDS:
            return self.reply(400, {"error": f"at most {MAX_IDS} ids"}, headers)
        self.reply(200, story_points(refs), headers)

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} {fmt % args}", flush=True)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
