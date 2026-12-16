#!/usr/bin/env python3
"""sysview: a read-only page of everything that runs unattended on this machine.

Serves 127.0.0.1:8790. Routes (relative to the mount point, /sysview behind Tailscale Serve):
  /                 the page
  /static/<file>    app.js, app.css
  /api/state?range=6h|24h|7d
  /api/logs?id=<row id>
  /health

It only reads: systemctl show, journalctl, docker ps/inspect/events/logs, crontab -l,
tailscale serve status, ss and /proc. It never starts, stops or changes anything.
"""
import calendar
import datetime
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ["TZ"] = "Asia/Tokyo"
time.tzset()

HOST = "127.0.0.1"
PORT = int(os.environ.get("SYSVIEW_PORT", "8790"))
HOME = os.path.expanduser("~")
UID = os.getuid()
HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
USER_UNIT_DIR = os.path.join(HOME, ".config/systemd/user")
SYSTEM_UNIT_DIR = "/etc/systemd/system"
VENDOR_SYSTEM_UNITS = ["tailscaled.service", "docker.service"]
DATA_DIR = os.path.join(HOME, ".local/share/sysview")
DOCKER_EVENTS = os.path.join(DATA_DIR, "docker-events.jsonl")
CONFIG_PATH = os.environ.get("SYSVIEW_CONFIG", os.path.join(HOME, ".config/sysview/config.json"))
RANGES = {"6h": 6 * 3600, "24h": 24 * 3600, "7d": 7 * 86400}
KEEP = 7 * 86400 + 3600
BUCKETS = 240
DOCKER_KEEP = 8 * 86400

MID_STARTING = "7d4958e842da4a758f6c1cdc7b36dcc5"
MID_STARTED = "39f53479d3a045ac8e11786248231fbf"
MID_FAILED_START = "be02cf6855d2428ba40df7e9d022f03d"
MID_SUCCEEDED = "7ad2d189f7e94e70a38c781354912448"
MID_FAILED = "d9b373ed55a64feb8242e02dbe79a49c"
MID_EXITED = "98e322203f7a4ed290d09fe03c09fe15"
MID_STOPPED = "9d1aaa27d60140bd96365438aad20286"
MID_RESTART = "5eb03494b6584870a536b337290809b3"
MID_WARNING = "c772d24e9a884cbeb9ea12625c306c01"

SHOW_PROPS = [
    "Id", "Description", "LoadState", "ActiveState", "SubState", "Result", "Type", "FragmentPath",
    "UnitFileState", "Transient", "ExecStart", "ActiveEnterTimestamp", "ActiveExitTimestamp",
    "ExecMainStartTimestamp", "ExecMainExitTimestamp", "ExecMainStatus", "ExecMainCode",
    "InvocationID", "NRestarts", "MainPID", "Triggers", "TriggeredBy", "TimersMonotonic",
    "TimersCalendar", "NextElapseUSecRealtime", "NextElapseUSecMonotonic", "LastTriggerUSec",
]


def log(*args):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *args, file=sys.stderr, flush=True)


def run(cmd, timeout=15):
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return p.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired) as e:
        log("command failed:", " ".join(cmd)[:200], e)
        return ""


def load_config():
    cfg = {"links": {}}
    try:
        with open(CONFIG_PATH) as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        log("config:", e)
    return cfg


# ---------------------------------------------------------------- formatting

def fmt_time(ts, now=None, seconds=False):
    if not ts:
        return ""
    now = now or time.time()
    t = time.localtime(ts)
    hm = time.strftime("%I:%M:%S" if seconds else "%I:%M", t).lstrip("0") + time.strftime(" %p", t)
    if time.strftime("%Y-%m-%d", t) == time.strftime("%Y-%m-%d", time.localtime(now)):
        return hm
    return time.strftime("%Y-%m-%d ", t) + hm


def fmt_dur(sec):
    if sec is None:
        return ""
    sec = max(0, int(sec))
    if sec < 60:
        return "%d s" % sec
    if sec < 3600:
        return "%d min" % (sec // 60)
    if sec < 86400:
        h, m = divmod(sec // 60, 60)
        return "%d h %d min" % (h, m) if m and h < 10 else "%d h" % h
    d, h = divmod(sec // 3600, 24)
    return "%d d %d h" % (d, h) if h and d < 3 else "%d d" % d


def fmt_every(sec):
    if not sec:
        return ""
    for unit, n in (("d", 86400), ("h", 3600), ("min", 60)):
        if sec >= n and sec % n == 0:
            return "every %d %s" % (sec // n, unit)
    return "every %d s" % sec


# ---------------------------------------------------------------- systemd parsing

def parse_ts(s):
    """'Wed 2026-12-16 15:08:04 JST' -> epoch seconds, local time."""
    parts = (s or "").split()
    if len(parts) < 3:
        return None
    try:
        return time.mktime(time.strptime(parts[1] + " " + parts[2], "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return None


SPAN_UNITS = {"y": 31557600, "month": 2629800, "w": 604800, "d": 86400, "h": 3600, "min": 60,
              "s": 1, "ms": 1e-3, "us": 1e-6}


def parse_span(s):
    """'1w 4d 4h 21min 36.95s' -> seconds; None for infinity or empty."""
    s = (s or "").strip()
    if not s or s == "infinity":
        return None
    if re.fullmatch(r"[\d.]+", s):
        return float(s)
    total = 0.0
    for num, unit in re.findall(r"([\d.]+)\s*([a-z]+)", s):
        total += float(num) * SPAN_UNITS.get(unit, 0)
    return total


def parse_show(text):
    units = []
    cur = {}
    for line in text.splitlines():
        if not line.strip():
            if cur:
                units.append(cur)
                cur = {}
            continue
        k, _, v = line.partition("=")
        cur.setdefault(k, []).append(v)
    if cur:
        units.append(cur)
    out = {}
    for u in units:
        uid = (u.get("Id") or [""])[0]
        if uid:
            out[uid] = u
    return out


def g(u, key, default=""):
    v = u.get(key)
    return v[0] if v else default


def exec_argv(u):
    m = re.search(r"argv\[\]=(.*?) ; ignore_errors=", g(u, "ExecStart"))
    return m.group(1) if m else ""


def systemctl(user, *args):
    return run(["systemctl"] + (["--user"] if user else []) + ["--no-pager"] + list(args))


def show_units(user, names):
    if not names:
        return {}
    return parse_show(systemctl(user, "show", "-p", ",".join(SHOW_PROPS), "--", *names))


def unit_file_names(user):
    out = systemctl(user, "list-unit-files", "--no-legend", "--type=service,timer")
    return {line.split()[0] for line in out.splitlines() if line.strip()}


def loaded_service_names(user):
    out = systemctl(user, "list-units", "--all", "--plain", "--no-legend", "--type=service,timer")
    return [line.split()[0] for line in out.splitlines() if line.strip()]


_calendar_cache = {}


def calendar_interval(spec):
    if spec in _calendar_cache:
        return _calendar_cache[spec]
    out = run(["systemd-analyze", "calendar", "--iterations=3", spec], timeout=5)
    times = []
    for line in out.splitlines():
        m = re.search(r"(?:Next elapse|Iter\. #\d+):\s+(.*)$", line)
        if m:
            ts = parse_ts(m.group(1))
            if ts:
                times.append(ts)
    iv = None
    if len(times) >= 3 and abs((times[2] - times[1]) - (times[1] - times[0])) < 1:
        iv = int(times[1] - times[0])
    _calendar_cache[spec] = iv
    return iv


def timer_info(u, now):
    """Return (description of schedule, interval seconds or None, next run ts)."""
    parts, intervals = [], []
    for v in u.get("TimersMonotonic", []):
        m = re.search(r"\{ (\w+)=(.*?) ; next_elapse", v)
        if not m:
            continue
        kind, span = m.group(1), parse_span(m.group(2))
        if kind in ("OnUnitActiveUSec", "OnUnitInactiveUSec") and span:
            intervals.append(int(span))
            parts.append(fmt_every(int(span)))
    for v in u.get("TimersCalendar", []):
        m = re.search(r"\{ OnCalendar=(.*?) ; next_elapse", v)
        if not m:
            continue
        iv = calendar_interval(m.group(1))
        if iv:
            intervals.append(iv)
            parts.append(fmt_every(iv))
        else:
            parts.append(m.group(1))
    nxt = []
    rt = parse_ts(g(u, "NextElapseUSecRealtime"))
    if rt:
        nxt.append(rt)
    mono = parse_span(g(u, "NextElapseUSecMonotonic"))
    if mono:
        nxt.append(now + mono - time.monotonic())
    return (" · ".join(parts) or "timer"), (min(intervals) if intervals else None), (min(nxt) if nxt else None)


# ---------------------------------------------------------------- journal store

def jmsg(e):
    m = e.get("MESSAGE", "")
    if isinstance(m, list):
        m = bytes(m).decode("utf-8", "replace")
    return m or ""


class Journal:
    """systemd job events for one manager, parsed into runs keyed by invocation id."""

    def __init__(self, user):
        self.user = user
        self.unit_f = "USER_UNIT" if user else "UNIT"
        self.inv_f = "USER_INVOCATION_ID" if user else "INVOCATION_ID"
        self.cursor = None
        self.runs = {}
        self.open_by_unit = {}
        self.warnings = {}
        self.scope_desc = {}
        self.lock = threading.Lock()
        self.loaded = False
        self.last_prune = 0

    def query(self):
        cmd = ["journalctl"] + (["--user", "_UID=%d" % UID] if self.user else ["_PID=1"])
        cmd += ["SYSLOG_IDENTIFIER=systemd", "-o", "json", "--no-pager", "--output-fields=" + ",".join([
            "USER_UNIT", "UNIT", "MESSAGE_ID", "JOB_TYPE", "JOB_RESULT", "USER_INVOCATION_ID",
            "INVOCATION_ID", "EXIT_CODE", "EXIT_STATUS", "MESSAGE"])]
        if self.cursor:
            cmd += ["--after-cursor", self.cursor]
        else:
            cmd += ["--since", "-%ds" % KEEP]
        return cmd

    def update(self):
        with self.lock:
            try:
                p = subprocess.Popen(self.query(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except OSError as e:
                log("journalctl:", e)
                return
            for line in p.stdout:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                self.cursor = e.get("__CURSOR", self.cursor)
                self.feed(e)
            p.wait()
            self.loaded = True
            if time.time() - self.last_prune > 600:
                self.prune()

    def feed(self, e):
        unit = e.get(self.unit_f)
        if not unit or not isinstance(unit, str):
            return
        if not (unit.endswith(".service") or (unit.startswith("t3code-") and unit.endswith(".scope"))):
            return
        ts = int(e.get("__REALTIME_TIMESTAMP", "0")) / 1e6
        mid = e.get("MESSAGE_ID", "")
        msg = jmsg(e)
        if mid == MID_WARNING:
            self.warnings.setdefault(unit, []).append((ts, msg))
            return
        if mid not in (MID_STARTING, MID_STARTED, MID_FAILED_START, MID_SUCCEEDED, MID_FAILED,
                       MID_EXITED, MID_STOPPED, MID_RESTART):
            return
        inv = e.get(self.inv_f) or self.open_by_unit.get(unit)
        if not inv:
            inv = "noinv-%d" % ts
        key = (unit, inv)
        r = self.runs.get(key)
        if r is None:
            r = {"start": ts, "end": None, "failed": False, "restart": False, "result": "", "exit": ""}
            self.runs[key] = r
            self.open_by_unit[unit] = inv
        r["start"] = min(r["start"], ts)
        jr = e.get("JOB_RESULT")
        if mid in (MID_STARTING, MID_STARTED) and unit not in self.scope_desc:
            m = re.match(r"(?:Starting|Started|Finished) (.*?)(?:\.\.\.|\.)?$", msg)
            if m:
                self.scope_desc[unit] = m.group(1)
        if mid == MID_STARTED:
            if jr and jr != "done":
                r["failed"] = True
                r["end"] = ts
        elif mid == MID_FAILED_START:
            r["failed"] = True
            r["end"] = ts
            r["result"] = r["result"] or (jr or "failed")
        elif mid == MID_SUCCEEDED:
            r["end"] = ts
        elif mid == MID_FAILED:
            r["failed"] = True
            r["end"] = ts
            m = re.search(r"Failed with result '([^']+)'", msg)
            r["result"] = m.group(1) if m else "failed"
        elif mid == MID_EXITED:
            r["exit"] = msg.split(": ", 1)[-1]
        elif mid == MID_STOPPED:
            r["end"] = r["end"] or ts
        elif mid == MID_RESTART:
            r["restart"] = True
            r["end"] = r["end"] or ts
        if r["end"] is not None and self.open_by_unit.get(unit) == inv:
            del self.open_by_unit[unit]

    def prune(self):
        cut = time.time() - KEEP
        for k in [k for k, r in self.runs.items() if r["end"] is not None and r["end"] < cut]:
            del self.runs[k]
        for u in list(self.warnings):
            self.warnings[u] = [w for w in self.warnings[u] if w[0] >= cut]
            if not self.warnings[u]:
                del self.warnings[u]
        self.last_prune = time.time()

    def by_unit(self):
        with self.lock:
            out = {}
            for (unit, inv), r in self.runs.items():
                d = dict(r)
                d["inv"] = inv
                out.setdefault(unit, []).append(d)
            for runs in out.values():
                runs.sort(key=lambda r: r["start"])
            return out, {u: list(w) for u, w in self.warnings.items()}, dict(self.scope_desc)


def system_journal_readable():
    return bool(run(["journalctl", "-n1", "-o", "json", "_PID=1"], timeout=5).strip())


# ---------------------------------------------------------------- docker events store

class DockerEvents:
    def __init__(self):
        self.events = []
        self.keys = set()
        self.lock = threading.Lock()
        self.last_prune = 0
        os.makedirs(DATA_DIR, exist_ok=True)
        try:
            with open(DOCKER_EVENTS) as f:
                for line in f:
                    try:
                        self._add(json.loads(line))
                    except ValueError:
                        pass
        except FileNotFoundError:
            pass

    def _add(self, ev):
        k = (ev["id"], ev["action"], ev["tn"])
        if k in self.keys:
            return False
        self.keys.add(k)
        self.events.append(ev)
        return True

    def follow(self):
        while True:
            since = max([e["t"] for e in self.events] or [time.time() - DOCKER_KEEP])
            cmd = ["docker", "events", "--since", "%d" % int(since - 1), "--filter", "type=container",
                   "--filter", "event=start", "--filter", "event=die", "--filter", "event=restart",
                   "--format", "{{json .}}"]
            try:
                p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                for line in p.stdout:
                    try:
                        raw = json.loads(line)
                    except ValueError:
                        continue
                    attrs = (raw.get("Actor") or {}).get("Attributes") or {}
                    tn = int(raw.get("timeNano") or int(raw.get("time", 0)) * 10 ** 9)
                    ev = {"t": tn / 1e9, "tn": tn, "id": raw.get("id", "")[:12], "name": attrs.get("name", ""),
                          "action": raw.get("Action") or raw.get("status", ""), "exit": attrs.get("exitCode")}
                    with self.lock:
                        if self._add(ev):
                            with open(DOCKER_EVENTS, "a") as f:
                                f.write(json.dumps(ev) + "\n")
                        if time.time() - self.last_prune > 86400:
                            self.prune()
                p.wait()
            except OSError as e:
                log("docker events:", e)
            time.sleep(15)

    def prune(self):
        cut = time.time() - DOCKER_KEEP
        self.events = [e for e in self.events if e["t"] >= cut]
        self.keys = {(e["id"], e["action"], e["tn"]) for e in self.events}
        tmp = DOCKER_EVENTS + ".tmp"
        with open(tmp, "w") as f:
            for e in self.events:
                f.write(json.dumps(e) + "\n")
        os.replace(tmp, DOCKER_EVENTS)
        self.last_prune = time.time()

    def by_container(self):
        with self.lock:
            out = {}
            for e in self.events:
                out.setdefault(e["id"], []).append(dict(e))
            for v in out.values():
                v.sort(key=lambda e: e["t"])
            return out


# ---------------------------------------------------------------- lanes

def lane_bars(runs, t0, t1, color=None):
    span = t1 - t0
    segs, marks = [], []
    for r in runs:
        s, e = r["start"], r["end"] if r["end"] is not None else t1
        if e < t0 or s > t1:
            continue
        a, b = max(s, t0), min(e, t1)
        segs.append([round((a - t0) / span, 5), round((b - t0) / span, 5), 1 if r.get("failed") else 0])
        if r["end"] is not None and t0 <= r["end"] <= t1 and (r.get("failed") or r.get("restart")):
            marks.append([round((r["end"] - t0) / span, 5), "bad" if r.get("failed") else "warn"])
    if len(segs) > 400:
        merged = []
        for sg in segs:
            if merged and sg[0] - merged[-1][1] < 1.0 / BUCKETS:
                merged[-1][1] = max(merged[-1][1], sg[1])
                merged[-1][2] |= sg[2]
            else:
                merged.append(sg)
        segs = merged
    if len(marks) > BUCKETS:
        seen = {}
        for m in marks:
            i = int(m[0] * BUCKETS)
            if i not in seen or m[1] == "bad":
                seen[i] = [(i + 0.5) / BUCKETS, m[1]]
        marks = sorted(seen.values())
    lane = {"kind": "bars", "bars": segs, "marks": marks}
    if color:
        lane["color"] = color
    return lane


def lane_ticks(times, t0, t1, expected=()):
    """times: list of (ts, failed)."""
    span = t1 - t0
    b = {}
    for ts, failed in times:
        if t0 <= ts <= t1:
            i = min(BUCKETS - 1, int((ts - t0) / span * BUCKETS))
            c = b.setdefault(i, [i, 0, 0])
            c[1] += 1
            c[2] |= 1 if failed else 0
    exp = sorted({min(BUCKETS - 1, int((ts - t0) / span * BUCKETS)) for ts in expected if t0 <= ts <= t1})
    return {"kind": "ticks", "n": BUCKETS, "ticks": sorted(b.values()), "expected": exp}


def range_stats(runs, t0):
    fails = sum(1 for r in runs if r.get("failed") and (r["end"] or r["start"]) >= t0)
    restarts = sum(1 for r in runs if r.get("restart") and (r["end"] or r["start"]) >= t0)
    return fails, restarts


def run_flags(runs, t0, label):
    flags = []
    fails, restarts = range_stats(runs, t0)
    if fails:
        flags.append({"level": "bad", "text": "%d failed in %s" % (fails, label)})
    if restarts:
        flags.append({"level": "warn", "text": "%d restarts in %s" % (restarts, label)})
    return flags


# ---------------------------------------------------------------- /proc helpers

def proc_table():
    out = []
    hz = os.sysconf("SC_CLK_TCK")
    try:
        with open("/proc/stat") as f:
            btime = int(next(line for line in f if line.startswith("btime")).split()[1])
    except (OSError, StopIteration):
        btime = 0
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
            if not argv:
                continue
            with open("/proc/%s/stat" % pid) as f:
                st = f.read().rsplit(")", 1)[1].split()
            with open("/proc/%s/cgroup" % pid) as f:
                cg = f.read()
            uid = os.stat("/proc/%s" % pid).st_uid
        except (OSError, IndexError):
            continue
        out.append({"pid": int(pid), "ppid": int(st[1]), "argv": argv, "start": btime + int(st[19]) / hz,
                    "uid": uid, "cgroup": cg})
    return out


def unit_of_cgroup(cg):
    m = re.findall(r"/([^/\n]+\.(?:service|scope))\n", cg + "\n")
    return m[-1] if m else ""


# ---------------------------------------------------------------- cron

def cron_field(spec, lo, hi):
    vals = set()
    for part in spec.split(","):
        step = 1
        if "/" in part:
            part, step = part.split("/", 1)
            step = int(step)
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            a, b = (int(x) for x in part.split("-", 1))
        else:
            a = b = int(part)
            if step > 1:
                b = hi
        vals.update(range(a, b + 1, step))
    return vals


CRON_ALIASES = {"@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *",
                "@weekly": "0 0 * * 0", "@monthly": "0 0 1 * *", "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *"}


def cron_times(spec, t0, t1, limit=2000):
    spec = CRON_ALIASES.get(spec, spec)
    f = spec.split()
    if len(f) != 5:
        return []
    try:
        mins, hours = cron_field(f[0], 0, 59), cron_field(f[1], 0, 23)
        dom, mon = cron_field(f[2], 1, 31), cron_field(f[3], 1, 12)
        dow = {d % 7 for d in cron_field(f[4], 0, 7)}
    except ValueError:
        return []
    out = []
    t = datetime.datetime.fromtimestamp(t0).replace(second=0, microsecond=0) + datetime.timedelta(minutes=1)
    end = datetime.datetime.fromtimestamp(t1)
    while t <= end and len(out) < limit:
        if t.month not in mon:
            t = (t.replace(day=1, hour=0, minute=0) + datetime.timedelta(days=32)).replace(day=1)
            continue
        dmatch = t.day in dom
        wmatch = (t.isoweekday() % 7) in dow
        if f[2] != "*" and f[4] != "*":
            day_ok = dmatch or wmatch
        else:
            day_ok = dmatch and wmatch
        if not day_ok:
            t = t.replace(hour=0, minute=0) + datetime.timedelta(days=1)
            continue
        if t.hour not in hours:
            t = t.replace(minute=0) + datetime.timedelta(hours=1)
            continue
        if t.minute in mins:
            out.append(time.mktime(t.timetuple()))
        t += datetime.timedelta(minutes=1)
    return out


DAYS = ["Sundays", "Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays"]


def cron_human(spec):
    f = CRON_ALIASES.get(spec, spec).split()
    if len(f) == 5 and f[0].isdigit() and f[1].isdigit() and f[2] == "*" and f[3] == "*":
        hm = time.strftime("%I:%M %p", time.strptime("%s:%s" % (f[1], f[0]), "%H:%M")).lstrip("0")
        if f[4] == "*":
            return "daily " + hm
        if f[4].isdigit():
            return "%s %s" % (DAYS[int(f[4]) % 7], hm)
    return "cron " + spec


_crontab = [0.0, ""]


def crontab_jobs():
    # crontab -l logs a syslog line on every call, so read it at most every 10 minutes
    if time.time() - _crontab[0] > 600:
        _crontab[:] = [time.time(), run(["crontab", "-l"], timeout=5)]
    out = _crontab[1]
    jobs, comment = [], ""
    for line in out.splitlines():
        s = line.strip()
        if not s:
            comment = ""
            continue
        if s.startswith("#"):
            comment = s.lstrip("# ")
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*=", s):
            continue
        if s.startswith("@"):
            spec, _, cmd = s.partition(" ")
        else:
            parts = s.split(None, 5)
            if len(parts) < 6:
                continue
            spec, cmd = " ".join(parts[:5]), parts[5]
        m = re.search(r">>?\s*(\S+)", cmd)
        logf = os.path.expanduser(m.group(1)) if m and m.group(1) not in ("/dev/null", "&1") else ""
        jobs.append({"spec": spec, "cmd": cmd.strip(), "log": logf, "comment": comment})
        comment = ""
    return jobs


# ---------------------------------------------------------------- logs (details)

def collapse(lines):
    """lines: list of (ts, text). Identical consecutive texts (digits ignored) fold into one entry."""
    out = []
    for ts, text in lines:
        key = re.sub(r"\d+", "#", text).strip()
        if out and out[-1]["key"] == key:
            out[-1]["n"] += 1
            out[-1]["ts"] = ts
            out[-1]["text"] = text
            continue
        out.append({"key": key, "first": ts, "ts": ts, "text": text, "n": 1})
    now = time.time()
    return [{"t": fmt_time(o["ts"], now, True), "since": fmt_time(o["first"], now, True) if o["n"] > 1 else "",
             "n": o["n"], "text": o["text"]} for o in out]


def journal_lines(user, unit, n, skip_ident=()):
    cmd = ["journalctl"] + (["--user"] if user else []) + ["-u", unit, "-n", str(n), "-o", "json",
                                                           "--no-pager", "--output-fields=MESSAGE,SYSLOG_IDENTIFIER"]
    lines = []
    for line in run(cmd).splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("SYSLOG_IDENTIFIER") in skip_ident:
            continue
        lines.append((int(e.get("__REALTIME_TIMESTAMP", "0")) / 1e6, jmsg(e)))
    return lines


def docker_log_lines(name, n=200):
    try:
        p = subprocess.run(["docker", "logs", "--tail", str(n), "--timestamps", name],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10)
        text = p.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired) as e:
        return [(time.time(), "docker logs failed: %s" % e)]
    lines = []
    for line in text.splitlines():
        ts, _, msg = line.partition(" ")
        lines.append((iso_ts(ts) or 0, msg))
    return lines


def iso_ts(s):
    if not s or s.startswith("0001-"):
        return None
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)?", s)
    if not m:
        return None
    base = calendar.timegm(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S"))
    frac = float("0." + m.group(2)) if m.group(2) else 0.0
    tz = m.group(3) or "Z"
    off = 0
    if tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        off = sign * (int(tz[1:3]) * 3600 + int(tz[4:6]) * 60)
    return base + frac - off


def tail_file(path, n=200):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 256 * 1024))
            data = f.read().decode("utf-8", "replace").splitlines()[-n:]
        mt = os.path.getmtime(path)
    except OSError as e:
        return [(time.time(), "cannot read %s: %s" % (path, e))]
    return [(mt, line) for line in data]


# ---------------------------------------------------------------- the collector

class Collector:
    def __init__(self):
        self.ujournal = Journal(True)
        self.sys_readable = system_journal_readable()
        self.sjournal = Journal(False) if self.sys_readable else None
        self.docker = DockerEvents()
        self.lock = threading.Lock()
        self.cache = {}
        self.details = {}
        self.repeat_cache = {}
        log("system journal readable:", self.sys_readable)

    def start(self):
        threading.Thread(target=self.docker.follow, daemon=True).start()
        threading.Thread(target=self.warm, daemon=True).start()

    def warm(self):
        t = time.time()
        self.ujournal.update()
        if self.sjournal:
            self.sjournal.update()
        log("journal loaded in %.1f s, %d runs" % (time.time() - t, len(self.ujournal.runs)))

    # repeated-message flag, cached per unit for 2 minutes
    def repeated(self, user, unit):
        key = (user, unit)
        hit = self.repeat_cache.get(key)
        if hit and time.time() - hit[0] < 120:
            return hit[1]
        lines = journal_lines(user, unit, 80, skip_ident=("crontab",))[-50:]
        res = None
        if len(lines) >= 50:
            keys = {re.sub(r"\d+", "#", t).strip() for _, t in lines}
            if len(keys) == 1:
                res = lines[-1][1]
        self.repeat_cache[key] = (time.time(), res)
        return res

    def state(self, rng):
        with self.lock:
            hit = self.cache.get(rng)
            if hit and time.time() - hit[0] < 10:
                return hit[1]
            t = time.time()
            st = self.compute(rng)
            st["took"] = round(time.time() - t, 3)
            self.cache[rng] = (time.time(), st)
            return st

    def compute(self, rng):
        now = time.time()
        span = RANGES[rng]
        t0 = now - span
        label = {"6h": "6 h", "24h": "24 h", "7d": "7 d"}[rng]
        cfg = load_config()
        self.ujournal.update()
        if self.sjournal:
            self.sjournal.update()
        uruns, uwarn, scope_desc = self.ujournal.by_unit()
        if self.sjournal:
            sruns, swarn, sdesc = self.sjournal.by_unit()
        else:
            sruns, swarn, sdesc = {}, {}, {}
        procs = proc_table()
        details = {}
        ctx = dict(now=now, t0=t0, label=label, details=details, procs=procs, cfg=cfg)

        # unit inventory per manager
        u_files = unit_file_names(True)
        s_files = unit_file_names(False) if self.sys_readable else set()
        u_names = sorted({f for f in os.listdir(USER_UNIT_DIR) if f.endswith((".service", ".timer")) and "@." not in f}
                         | set(loaded_service_names(True)))
        uunits = show_units(True, u_names)
        try:
            s_names = sorted({f for f in os.listdir(SYSTEM_UNIT_DIR) if f.endswith((".service", ".timer"))
                              and "@." not in f and not f.startswith("snap.")} | set(VENDOR_SYSTEM_UNITS))
        except OSError:
            s_names = list(VENDOR_SYSTEM_UNITS)
        sunits = show_units(False, s_names + [n for n in loaded_service_names(False) if n not in s_names])

        containers = self.containers(ctx)
        links = dict(cfg.get("links") or {})
        cnames = {c["name"] for c in containers}
        services, schedules, oneoffs = [], [], []
        for user, units, runs, warns, udesc in ((True, uunits, uruns, uwarn, scope_desc),
                                                (False, sunits, sruns, swarn, sdesc)):
            own_dir = USER_UNIT_DIR if user else SYSTEM_UNIT_DIR
            trans_dir = "/run/user/%d/systemd/transient/" % UID if user else "/run/systemd/transient/"
            triggered = {}
            for name, u in units.items():
                if name.endswith(".timer"):
                    for t in g(u, "Triggers").split():
                        triggered[t] = name
            for name, u in sorted(units.items()):
                frag = g(u, "FragmentPath")
                if g(u, "LoadState") != "loaded":
                    continue
                if name.endswith(".timer"):
                    if frag.startswith(own_dir + "/"):
                        svc = g(u, "Triggers").split()[0] if g(u, "Triggers") else ""
                        schedules.append(self.timer_row(user, u, units.get(svc, {}), runs.get(svc, []),
                                                        warns, ctx))
                    continue
                if name in triggered:
                    continue
                transient = frag.startswith(trans_dir) or g(u, "Transient") == "yes"
                if transient:
                    if name.endswith(".service"):
                        oneoffs.append(self.oneoff_row(user, name, u, runs.get(name, []), warns, ctx,
                                                       udesc.get(name, "")))
                    continue
                vendor = (not user) and name in VENDOR_SYSTEM_UNITS
                if name.startswith("snap."):
                    continue
                if frag.startswith(own_dir + "/") or vendor:
                    services.append(self.service_row(user, u, runs.get(name, []), warns, ctx))
            # one-off runs that are gone: units in the journal with no unit file and not loaded
            known = set(units) | (u_files if user else s_files)
            for name, rs in runs.items():
                if name in known or not name.endswith(".service"):
                    continue
                if any((r["end"] or now) >= t0 for r in rs):
                    oneoffs.append(self.oneoff_row(user, name, {}, rs, warns, ctx, udesc.get(name, "")))

        for row in services + oneoffs:
            link = links.get(row["name"]) or links.get(row["name"] + ".service")
            if not link:
                m = re.search(r"docker\s+(?:exec|attach|logs|start|stop)\s+(?:-\S+\s+)*([\w.-]+)", row.get("exec", ""))
                if m and m.group(1) in cnames:
                    link = m.group(1)
            if link:
                row["link"] = link
                for c in containers:
                    if c["name"] == link:
                        c.setdefault("linked_from", []).append(row["name"])
        for c in containers:
            if c.get("linked_from"):
                c["desc"] = "used by " + ", ".join(c.pop("linked_from")) + " · " + c["desc"]

        schedules += self.cron_rows(ctx)
        agents = self.agent_rows(uruns, scope_desc, ctx)
        logins = self.login_rows(ctx)
        exposed = self.exposed_rows(ctx, uunits)

        sev = {"bad": 0, "warn": 1, "ok": 2, "idle": 3}
        services.sort(key=lambda r: (sev[r["status"]], r["name"]))
        schedules.sort(key=lambda r: (sev[r["status"]], r["name"]))
        oneoffs.sort(key=lambda r: (0 if r.get("running") else 1, -(r.get("last") or 0)))

        groups = [
            {"id": "services", "title": "Services", "right": "uptime", "rows": services},
            {"id": "schedules", "title": "Schedules", "right": "last · next", "rows": schedules},
            {"id": "oneoff", "title": "One-off runs", "right": "state", "rows": oneoffs},
            {"id": "agents", "title": "Agent sessions", "right": "sessions", "rows": agents},
            {"id": "containers", "title": "Containers", "right": "up", "rows": containers},
            {"id": "login", "title": "Login items", "right": "running", "rows": logins},
            {"id": "exposed", "title": "Exposed", "right": "owner", "rows": exposed},
        ]
        for grp in groups:
            for i, row in enumerate(grp["rows"]):
                row.setdefault("id", "%s-%d" % (grp["id"], i))
                row.setdefault("flags", [])
        self.details[rng] = details
        notes = []
        if not self.sys_readable:
            notes.append("The system journal is not readable by this user, so system units show only their last run.")
        return {"range": rng, "t0": t0, "t1": now, "now": fmt_time(now, now), "host": os.uname().nodename,
                "groups": groups, "notes": notes}

    # ---------------- rows

    def unit_detail(self, ctx, rid, user, unit, extra):
        cmd = "journalctl %s-u %s -n 200 --output=short-iso" % ("--user " if user else "", unit)
        info = [("Unit", unit + ("" if user else " (system)"))] + [x for x in extra if x[1]]
        info.append(("Logs", cmd))
        ctx["details"][rid] = {"kind": "unit", "user": user, "unit": unit, "info": info}
        return rid

    def service_row(self, user, u, runs, warns, ctx):
        now, t0 = ctx["now"], ctx["t0"]
        name = g(u, "Id")
        active, sub = g(u, "ActiveState"), g(u, "SubState")
        since = parse_ts(g(u, "ActiveEnterTimestamp"))
        runs = list(runs)
        inv = g(u, "InvocationID")
        if active in ("active", "activating", "reloading") and since and not any(r["inv"] == inv for r in runs):
            runs.append({"inv": inv, "start": since, "end": None, "failed": False, "restart": False})
        if not user and not self.sys_readable:
            st = parse_ts(g(u, "ExecMainStartTimestamp"))
            ex = parse_ts(g(u, "ExecMainExitTimestamp"))
            if st and not runs:
                runs.append({"inv": inv, "start": st, "end": ex, "failed": g(u, "Result") != "success",
                             "restart": False})
        flags = run_flags(runs, t0, ctx["label"])
        for ts, msg in (warns.get(name) or []):
            if ts >= t0:
                flags.append({"level": "warn", "text": "manager warning: " + msg.split(": ", 1)[-1]})
                break
        if active == "active" and sub == "running":
            rep = self.repeated(user, name) if (user or self.sys_readable) else None
            if rep:
                flags.append({"level": "warn", "text": "log repeats: " + rep[:120]})
        if active == "failed":
            status, state = "bad", "failed " + fmt_time(parse_ts(g(u, "ActiveExitTimestamp")) or 0, now)
        elif active in ("active", "reloading"):
            status = "ok"
            if sub == "exited":
                state = "ran " + fmt_time(since, now)
            else:
                state = "up " + fmt_dur(now - since) if since else sub
        elif active == "activating":
            status, state = "ok", "starting"
        else:
            status, state = "idle", "stopped"
            if g(u, "Result") not in ("", "success"):
                status, state = "bad", "stopped, " + g(u, "Result")
        if status == "ok" and flags:
            status = "bad" if any(f["level"] == "bad" for f in flags) and active != "active" else "warn"
        rid = "svc-%s-%s" % ("u" if user else "s", name)
        note = "" if (user or self.sys_readable) else "system journal not readable: last run only"
        row = {"id": rid, "name": name[:-8] if name.endswith(".service") else name,
               "desc": g(u, "Description"), "status": status, "state": state, "flags": flags,
               "lane": lane_bars(runs, t0, now), "exec": exec_argv(u), "note": note}
        self.unit_detail(ctx, rid, user, name, [("ExecStart", exec_argv(u)), ("Type", g(u, "Type")),
                                                ("Unit file", g(u, "FragmentPath")), ("Note", note)])
        return row

    def timer_row(self, user, tu, su, runs, warns, ctx):
        now, t0 = ctx["now"], ctx["t0"]
        tname = g(tu, "Id")
        svc = g(su, "Id") or tname.replace(".timer", ".service")
        sched, interval, nxt = timer_info(tu, now)
        last = parse_ts(g(tu, "LastTriggerUSec"))
        runs = list(runs)
        if not user and not self.sys_readable:
            st = parse_ts(g(su, "ExecMainStartTimestamp"))
            if st:
                runs = [{"inv": "", "start": st, "end": parse_ts(g(su, "ExecMainExitTimestamp")),
                         "failed": g(su, "Result") not in ("success", ""), "restart": False}]
        if g(su, "ActiveState") in ("active", "activating") and not any(r["inv"] == g(su, "InvocationID") for r in runs):
            st = parse_ts(g(su, "ExecMainStartTimestamp")) or parse_ts(g(su, "ActiveEnterTimestamp"))
            if st:
                runs.append({"inv": g(su, "InvocationID"), "start": st, "end": None, "failed": False, "restart": False})
        flags = []
        enabled = g(tu, "UnitFileState") in ("enabled", "enabled-runtime", "linked")
        if enabled and (g(tu, "ActiveState") != "active" or not nxt):
            flags.append({"level": "bad", "text": "timer is %s, no next run" % g(tu, "ActiveState")})
        if interval and last and now - last > 2 * interval:
            flags.append({"level": "warn", "text": "late: last run %s ago, %s" % (fmt_dur(now - last), fmt_every(interval))})
        flags += run_flags(runs, t0, ctx["label"])
        for ts, msg in (warns.get(tname, []) + warns.get(svc, [])):
            if ts >= t0:
                flags.append({"level": "warn", "text": "manager warning: " + msg.split(": ", 1)[-1]})
                break
        last_failed = runs[-1]["failed"] if runs else g(su, "Result") not in ("success", "")
        running = g(su, "ActiveState") in ("active", "activating") and g(su, "SubState") != "exited"
        if last_failed or any(f["text"].startswith("timer is") for f in flags):
            status = "bad"
        elif flags:
            status = "warn"
        else:
            status = "ok"
        if g(tu, "UnitFileState") not in ("enabled", "enabled-runtime", "linked", "static") and g(tu, "ActiveState") != "active":
            status = "idle"
        state = "%s · %s" % (fmt_time(last, now) or "never", ("running" if running else fmt_time(nxt, now)) or "none")
        rid = "tmr-%s-%s" % ("u" if user else "s", tname)
        note = "" if (user or self.sys_readable) else "system journal not readable: last run only"
        desc = sched + " · " + (g(su, "Description") or g(tu, "Description"))
        row = {"id": rid, "name": tname[:-6], "desc": desc, "status": status, "state": state, "flags": flags,
               "lane": lane_ticks([(r["start"], r["failed"]) for r in runs], t0, now), "note": note,
               "runs": sum(1 for r in runs if r["start"] >= t0)}
        self.unit_detail(ctx, rid, user, svc, [("Schedule", sched), ("Timer", tname + " (" + g(tu, "FragmentPath") + ")"),
                                               ("ExecStart", exec_argv(su)), ("Note", note)])
        return row

    def oneoff_row(self, user, name, u, runs, warns, ctx, jdesc=""):
        now, t0 = ctx["now"], ctx["t0"]
        runs = list(runs)
        active = g(u, "ActiveState")
        inv = g(u, "InvocationID")
        since = parse_ts(g(u, "ActiveEnterTimestamp")) or parse_ts(g(u, "ExecMainStartTimestamp"))
        if active in ("active", "activating") and since and not any(r["inv"] == inv for r in runs):
            runs.append({"inv": inv, "start": since, "end": None, "failed": False, "restart": False})
        running = active in ("active", "activating")
        if running and runs:
            for r in runs[:-1]:
                if r["end"] is None:
                    r["end"] = r["start"]
        last = runs[-1] if runs else None
        flags = run_flags(runs, t0, ctx["label"])
        if running and since and now - since > 86400:
            flags.insert(0, {"level": "warn", "text": "running %s" % fmt_dur(now - since)})
        if running:
            rep = self.repeated(user, name)
            if rep:
                flags.append({"level": "warn", "text": "log repeats: " + rep[:120]})
        if running:
            state = "running " + fmt_dur(now - (since or last["start"]))
            status = "warn" if flags else "ok"
        elif last:
            end = last["end"] or last["start"]
            state = "ran %s, %s" % (fmt_time(last["start"], now), fmt_dur(end - last["start"]))
            if last["failed"]:
                state += ", " + (last.get("result") or "failed")
            status = "bad" if last["failed"] else "idle"
        else:
            state, status = "", "idle"
        desc = g(u, "Description") or jdesc
        if not desc or desc == name:
            desc = exec_argv(u) or jdesc
        rid = "one-%s-%s" % ("u" if user else "s", name)
        row = {"id": rid, "name": name[:-8], "desc": desc, "status": status, "state": state, "flags": flags,
               "lane": lane_bars(runs, t0, now), "running": running, "last": last["start"] if last else 0,
               "exec": exec_argv(u), "runs": len(runs)}
        self.unit_detail(ctx, rid, user, name, [("ExecStart", exec_argv(u)),
                                                ("Runs in journal", str(len(runs)))])
        return row

    def agent_rows(self, uruns, scope_desc, ctx):
        now, t0 = ctx["now"], ctx["t0"]
        live = set()
        out = systemctl(True, "list-units", "--all", "--plain", "--no-legend", "--type=scope", "t3code-*")
        for line in out.splitlines():
            parts = line.split()
            if parts and parts[2:3] == ["active"]:
                live.add(parts[0])
        sessions = []
        for unit, rs in uruns.items():
            if not unit.endswith(".scope"):
                continue
            for r in rs:
                if r["end"] is None and unit not in live:
                    r = dict(r, end=r["start"])
                if (r["end"] or now) < t0:
                    continue
                sessions.append(dict(r, unit=unit))
        for unit in live:
            if unit not in uruns:
                sessions.append({"unit": unit, "start": t0, "end": None, "failed": False, "restart": False})
        sessions.sort(key=lambda s: s["start"], reverse=True)
        running = [s for s in sessions if s["end"] is None]
        items = []
        for s in sessions[:200]:
            kind = s["unit"].split("-")[1] if s["unit"].count("-") >= 2 else ""
            items.append({"name": s["unit"][:-6], "kind": kind, "start": fmt_time(s["start"], now),
                          "dur": fmt_dur((s["end"] or now) - s["start"]), "running": s["end"] is None,
                          "failed": s.get("failed", False),
                          "desc": scope_desc.get(s["unit"], "")[:200]})
        # union of sessions for the lane
        segs = sorted([dict(start=s["start"], end=s["end"], failed=False, restart=False) for s in sessions],
                      key=lambda s: s["start"])
        merged = []
        for s in segs:
            if merged and (merged[-1]["end"] is None or s["start"] <= merged[-1]["end"]):
                if merged[-1]["end"] is not None:
                    merged[-1]["end"] = None if s["end"] is None else max(merged[-1]["end"], s["end"])
                continue
            merged.append(dict(s))
        kinds = {}
        for s in sessions:
            k = s["unit"].split("-")[1] if s["unit"].count("-") >= 2 else "?"
            kinds[k] = kinds.get(k, 0) + 1
        desc = ", ".join("%d %s" % (n, k) for k, n in sorted(kinds.items())) or "no sessions in range"
        row = {"id": "agents", "name": "T3 agent sessions", "desc": desc + " · t3code-*.scope",
               "status": "ok" if running else "idle",
               "state": "%d running · %d in %s" % (len(running), len(sessions), ctx["label"]),
               "lane": lane_bars(merged, t0, now, color="info"), "sessions": items}
        ctx["details"]["agents"] = {"kind": "agents"}
        return [row]

    def containers(self, ctx):
        now, t0 = ctx["now"], ctx["t0"]
        ids = run(["docker", "ps", "-aq", "--no-trunc"], timeout=10).split()
        if not ids:
            return []
        try:
            data = json.loads(run(["docker", "inspect"] + ids, timeout=15) or "[]")
        except ValueError:
            data = []
        evs = self.docker.by_container()
        rows = []
        for c in data:
            st = c.get("State") or {}
            name = c.get("Name", "").lstrip("/")
            cid = c.get("Id", "")[:12]
            started, finished = iso_ts(st.get("StartedAt")), iso_ts(st.get("FinishedAt"))
            policy = ((c.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name") or "no"
            image = (c.get("Config") or {}).get("Image", "")
            runs, cur = [], None
            for e in evs.get(cid, []):
                if e["action"] == "start":
                    if cur:
                        cur["end"] = e["t"]
                        runs.append(cur)
                    cur = {"start": e["t"], "end": None, "failed": False, "restart": False}
                elif e["action"] == "die":
                    if cur is None:
                        cur = {"start": max(t0 - 1, (started or t0)), "end": None, "failed": False, "restart": False}
                    cur["end"] = e["t"]
                    cur["failed"] = str(e.get("exit") or "0") not in ("0", "")
                    runs.append(cur)
                    cur = None
                elif e["action"] == "restart" and runs:
                    runs[-1]["restart"] = True
            if cur:
                runs.append(cur)
            running = bool(st.get("Running"))
            if running and started and not (runs and runs[-1]["end"] is None):
                runs.append({"start": started, "end": None, "failed": False, "restart": False})
            if not running and started and finished and finished > started and not any(
                    r["end"] and abs(r["end"] - finished) < 5 for r in runs):
                runs.append({"start": started, "end": finished, "failed": st.get("ExitCode", 0) != 0, "restart": False})
            runs.sort(key=lambda r: r["start"])
            flags = []
            if running and started and now - started > 3 * 86400 and policy == "no":
                flags.append({"level": "warn", "text": "up %s, restart=no" % fmt_dur(now - started)})
            fails = sum(1 for r in runs if r["failed"] and (r["end"] or 0) >= t0)
            if fails:
                flags.append({"level": "bad", "text": "%d non-zero exits in %s" % (fails, ctx["label"])})
            if running:
                state = "up " + fmt_dur(now - started) if started else st.get("Status", "")
                status = "warn" if flags else "ok"
            else:
                state = "exited %s · %s" % (st.get("ExitCode", ""), fmt_time(finished, now))
                status = "idle"
            rid = "ctr-" + name
            rows.append({"id": rid, "name": name, "desc": image, "status": status, "state": state, "flags": flags,
                         "lane": lane_bars(runs, t0, now)})
            ctx["details"][rid] = {"kind": "container", "name": name, "info": [
                ("Container", "%s (%s)" % (name, cid)), ("Image", image), ("Restart policy", policy),
                ("Command", " ".join((c.get("Config") or {}).get("Cmd") or [])),
                ("Started", fmt_time(started, now)), ("Finished", fmt_time(finished, now) if not running else ""),
                ("Logs", "docker logs --tail 200 --timestamps " + name)]}
        sev = {"bad": 0, "warn": 1, "ok": 2, "idle": 3}
        rows.sort(key=lambda r: (sev[r["status"]], r["name"]))
        return rows

    def cron_rows(self, ctx):
        now, t0 = ctx["now"], ctx["t0"]
        rows = []
        for i, job in enumerate(crontab_jobs()):
            mt = None
            if job["log"]:
                try:
                    mt = os.path.getmtime(job["log"])
                except OSError:
                    mt = None
            expected = cron_times(job["spec"], t0, now) if not job["spec"].startswith("@reboot") else []
            prev = cron_times(job["spec"], now - 32 * 86400, now)
            nxt = cron_times(job["spec"], now, now + 32 * 86400, limit=1)
            ticks = [(mt, False)] if mt else []
            state = "%s · %s" % (fmt_time(prev[-1], now) if prev else "?", fmt_time(nxt[0], now) if nxt else "?")
            desc = cron_human(job["spec"]) + " · " + (job["comment"] or job["cmd"])
            rid = "cron-%d" % i
            rows.append({"id": rid, "name": os.path.basename(shlex.split(job["cmd"])[0]) if job["cmd"] else "cron",
                         "desc": desc, "status": "ok", "state": state, "flags": [],
                         "note": ("log written " + fmt_time(mt, now)) if mt else "no log file",
                         "lane": lane_ticks(ticks, t0, now, expected)})
            info = [("Schedule", job["spec"] + " (" + cron_human(job["spec"]) + ")"), ("Command", job["cmd"]),
                    ("Log file", job["log"]), ("Log written", fmt_time(mt, now) if mt else "never"),
                    ("Note", "cron keeps no run history; the lane shows the scheduled times (dim) and the "
                             "log file's last write")]
            ctx["details"][rid] = {"kind": "file", "path": job["log"], "info": info}
        return rows

    def login_rows(self, ctx):
        now, t0 = ctx["now"], ctx["t0"]
        d = os.path.join(HOME, ".config/autostart")
        rows = []
        try:
            files = sorted(f for f in os.listdir(d) if f.endswith(".desktop"))
        except OSError:
            files = []
        mine = [p for p in ctx["procs"] if p["uid"] == UID]
        for f in files:
            kv = {}
            try:
                with open(os.path.join(d, f), errors="replace") as fh:
                    section = ""
                    for line in fh:
                        line = line.strip()
                        if line.startswith("["):
                            section = line
                            continue
                        if section == "[Desktop Entry]" and "=" in line:
                            k, v = line.split("=", 1)
                            kv.setdefault(k.strip(), v.strip())
            except OSError:
                continue
            ex = kv.get("Exec", "")
            enabled = kv.get("Hidden", "false").lower() != "true" and \
                kv.get("X-GNOME-Autostart-enabled", "true").lower() != "false"
            try:
                argv = [a for a in shlex.split(ex) if not re.fullmatch(r"%[a-zA-Z]", a)]
            except ValueError:
                argv = ex.split()
            matches = match_exec(argv, mine)
            flags = []
            if matches:
                start = min(p["start"] for p in matches)
                state, status = "since " + fmt_time(start, now), "ok"
                runs = [{"start": start, "end": None, "failed": False, "restart": False}]
            elif enabled:
                state, status, runs = "not running", "warn", []
                flags.append({"level": "warn", "text": "enabled but not running"})
            else:
                state, status, runs = "disabled", "idle", []
            rid = "login-" + f
            rows.append({"id": rid, "name": kv.get("Name", f[:-8]), "desc": kv.get("Comment", ""),
                         "status": status, "state": state, "flags": flags, "lane": lane_bars(runs, t0, now)})
            ctx["details"][rid] = {"kind": "info", "info": [
                ("File", os.path.join(d, f)), ("Exec", ex), ("Enabled", "yes" if enabled else "no"),
                ("Processes", ", ".join("%d %s" % (p["pid"], " ".join(p["argv"])[:120]) for p in matches) or "none")]}
        return rows

    def exposed_rows(self, ctx, uunits):
        now, t0 = ctx["now"], ctx["t0"]
        procs = {p["pid"]: p for p in ctx["procs"]}
        rows = []
        ts_ips = run(["tailscale", "ip"], timeout=5).split()
        listeners = []
        for line in run(["ss", "-ltnpH"], timeout=5).splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            local = parts[3]
            addr, _, port = local.rpartition(":")
            addr = addr.strip("[]").split("%")[0]
            pids = [int(x) for x in re.findall(r"pid=(\d+)", line)]
            pname = (re.findall(r'\(\("([^"]+)"', line) or [""])[0]
            listeners.append({"addr": addr, "port": port, "pids": pids, "pname": pname,
                              "iface": local.split("%")[1].split(":")[0] if "%" in local else ""})
        by_port = {}
        for ls in listeners:
            if ls["addr"] in ("127.0.0.1", "::1") or ls["addr"].startswith("127."):
                by_port.setdefault(ls["port"], ls)

        def owner(pids):
            for pid in pids:
                p = procs.get(pid)
                if p:
                    return unit_of_cgroup(p["cgroup"]), p
            return "", None

        # Tailscale Serve / Funnel
        try:
            serve = json.loads(run(["tailscale", "serve", "status", "--json"], timeout=5) or "{}")
        except ValueError:
            serve = {}
        funnel = serve.get("AllowFunnel") or {}
        for hostport, web in sorted((serve.get("Web") or {}).items()):
            for path, h in sorted((web.get("Handlers") or {}).items()):
                target = h.get("Proxy") or h.get("Path") or ("text" if h.get("Text") else "")
                m = re.search(r":(\d+)", h.get("Proxy", ""))
                unit, p = owner(by_port.get(m.group(1), {}).get("pids", [])) if m else ("", None)
                flags = []
                if funnel.get(hostport):
                    flags.append({"level": "warn", "text": "public on the internet (Funnel)"})
                url = "https://%s%s" % (hostport[:-4] if hostport.endswith(":443") else hostport, path)
                rid = "exp-serve-%s%s" % (hostport, path)
                rows.append({"id": rid, "name": "serve " + path, "desc": "%s → %s" % (url, target),
                             "status": "ok" if p or not m else "warn", "state": unit or ("no listener" if m else ""),
                             "flags": flags,
                             "lane": lane_bars([{"start": p["start"], "end": None, "failed": False}] if p else [], t0, now)})
                ctx["details"][rid] = {"kind": "info", "info": [("URL", url), ("Handler", json.dumps(h)),
                                                               ("Served by", unit), ("Source", "tailscale serve status --json")]}
        for port, tcp in sorted((serve.get("TCP") or {}).items()):
            if tcp.get("TCPForward"):
                rid = "exp-tcp-" + port
                rows.append({"id": rid, "name": "serve tcp :" + port, "desc": "→ " + tcp["TCPForward"],
                             "status": "ok", "state": "", "flags": [], "lane": lane_bars([], t0, now)})
                ctx["details"][rid] = {"kind": "info", "info": [("Forward", json.dumps(tcp))]}

        # listeners on the tailnet IP or on all interfaces
        seen = {}
        for ls in listeners:
            a = ls["addr"]
            if a in ("0.0.0.0", "::", "*"):
                scope = "all interfaces"
            elif a in ts_ips:
                scope = "tailnet only"
            else:
                continue
            if scope == "tailnet only" and not ls["pids"] and ls["iface"] == "tailscale0":
                continue
            key = (ls["port"], ls["pname"], scope)
            if key in seen:
                continue
            seen[key] = 1
            unit, p = owner(ls["pids"])
            who = ls["pname"] or "root process"
            rid = "exp-port-%s-%s" % (ls["port"], scope.split()[0])
            rows.append({"id": rid, "name": ":%s %s" % (ls["port"], who),
                         "desc": "%s (%s)" % (scope, a if a not in ("::", "*") else "0.0.0.0 / [::]"),
                         "status": "ok" if p else "idle",
                         "state": unit or ("owner not visible without root" if not ls["pids"] else ""),
                         "flags": [],
                         "lane": lane_bars([{"start": p["start"], "end": None, "failed": False}] if p else [], t0, now)})
            ctx["details"][rid] = {"kind": "info", "info": [
                ("Listen", "%s:%s" % (a, ls["port"])), ("Process", " ".join(p["argv"])[:300] if p else who),
                ("PID", ", ".join(map(str, ls["pids"]))), ("Unit", unit), ("Source", "ss -ltnp")]}

        # long-running children of the T3 server that are not agents
        for p in ctx["procs"]:
            if p["uid"] != UID or unit_of_cgroup(p["cgroup"]) != "t3code.service":
                continue
            exe = p["argv"][0]
            base = os.path.basename(exe)
            if exe.startswith(os.path.join(HOME, ".t3/runtime")) or base in ("sh", "bash", "sleep", "systemd-inhibit",
                                                                              "systemd-run", "node") \
                    or now - p["start"] < 600:
                continue
            rid = "exp-t3-%d" % p["pid"]
            rows.append({"id": rid, "name": base, "desc": " ".join(p["argv"][1:4]) + " · child of the T3 server",
                         "status": "ok", "state": "t3code.service", "flags": [],
                         "lane": lane_bars([{"start": p["start"], "end": None, "failed": False}], t0, now)})
            ctx["details"][rid] = {"kind": "info", "info": [("Process", " ".join(p["argv"])), ("PID", str(p["pid"])),
                                                           ("Started", fmt_time(p["start"], now)),
                                                           ("Unit", "t3code.service")]}
        return rows

    # ---------------- details

    def logs(self, rid):
        d = None
        for details in list(self.details.values()):
            d = details.get(rid) or d
        if d is None:
            return None
        out = {"info": [[k, v] for k, v in d.get("info", []) if v]}
        if d["kind"] == "unit":
            if not d["user"] and not self.sys_readable:
                out["lines"] = []
                out["empty"] = "The system journal is not readable by this user."
            else:
                out["lines"] = collapse(journal_lines(d["user"], d["unit"], 200))
        elif d["kind"] == "container":
            out["lines"] = collapse(docker_log_lines(d["name"]))
        elif d["kind"] == "file" and d.get("path"):
            out["lines"] = collapse(tail_file(d["path"]))
        else:
            out["lines"] = []
        return out


def match_exec(argv, procs):
    if not argv:
        return []
    if os.path.basename(argv[0]) == "flatpak" and "run" in argv:
        rest = [a for a in argv[argv.index("run") + 1:] if not a.startswith("-")]
        app = rest[0] if rest else ""
        return [p for p in procs if app and any(app in a for a in p["argv"][:40])
                and os.path.basename(p["argv"][0]) not in ("flatpak", "bwrap")] or \
               [p for p in procs if app and any(a.endswith(app) or a == app for a in p["argv"])]
    exe = argv[0]
    full = exe if exe.startswith("/") else ""
    base = os.path.basename(exe)
    targets = {full} if full else set()
    if full:
        targets |= wrapper_targets(full)
    out = []
    for p in procs:
        a = p["argv"]
        heads = a[:2]
        if targets & set(heads):
            out.append(p)
        elif not full and (os.path.basename(a[0]) == base or (len(a) > 1 and os.path.basename(a[1]) == base)):
            out.append(p)
    return out


def wrapper_targets(path):
    """Paths a '#!/bin/sh ... exec X' wrapper hands over to."""
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
    except OSError:
        return set()
    if not head.startswith(b"#!") or b"\0" in head:
        return set()
    out = set()
    for line in head.decode("utf-8", "replace").splitlines():
        m = re.match(r"\s*exec\s+(.*)", line)
        if m:
            try:
                toks = shlex.split(m.group(1))
            except ValueError:
                continue
            out |= {t for t in toks[:2] if t.startswith("/")}
    return out


# ---------------------------------------------------------------- HTTP

COLLECTOR = None


class Handler(BaseHTTPRequestHandler):
    server_version = "sysview"

    def log_message(self, fmt, *args):
        pass

    def send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store" if ctype.startswith(("application/json", "text/html")) else "max-age=300")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        path = url.path
        q = urllib.parse.parse_qs(url.query)
        if path == "/sysview":
            return self.send(301, "", "text/plain", {"Location": "/sysview/" + ("?" + url.query if url.query else "")})
        if path.startswith("/sysview/"):
            path = path[len("/sysview"):]
        try:
            if path in ("/", "/index.html", ""):
                with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as f:
                    html = f.read()
                v = str(int(max(os.path.getmtime(os.path.join(STATIC, n)) for n in ("app.js", "app.css"))))
                return self.send(200, html.replace("{{v}}", v), "text/html; charset=utf-8")
            if path.startswith("/static/"):
                name = os.path.basename(path)
                fp = os.path.join(STATIC, name)
                if name in ("app.js", "app.css") and os.path.isfile(fp):
                    with open(fp, "rb") as f:
                        data = f.read()
                    ctype = "text/javascript; charset=utf-8" if name.endswith(".js") else "text/css; charset=utf-8"
                    return self.send(200, data, ctype)
                return self.send(404, "not found", "text/plain")
            if path == "/api/state":
                rng = (q.get("range") or ["24h"])[0]
                if rng not in RANGES:
                    rng = "24h"
                return self.send(200, json.dumps(COLLECTOR.state(rng)))
            if path == "/api/logs":
                res = COLLECTOR.logs((q.get("id") or [""])[0])
                if res is None:
                    return self.send(404, json.dumps({"error": "unknown row; reload the page"}))
                return self.send(200, json.dumps(res))
            if path == "/health":
                return self.send(200, json.dumps({"ok": True, "journal_loaded": COLLECTOR.ujournal.loaded,
                                                  "system_journal": COLLECTOR.sys_readable}))
            return self.send(404, "not found", "text/plain")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # keep serving; report the error to the page
            log("error on", self.path, repr(e))
            import traceback
            traceback.print_exc()
            try:
                self.send(500, json.dumps({"error": repr(e)}))
            except OSError:
                pass


def main():
    global COLLECTOR
    COLLECTOR = Collector()
    COLLECTOR.start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    log("sysview on http://%s:%d" % (HOST, PORT))
    srv.serve_forever()


if __name__ == "__main__":
    main()
