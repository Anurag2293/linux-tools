#!/usr/bin/env python3
"""Tests for the journal parser and lane helpers.

journal-sample.jsonl is real `journalctl --user -o json` output from RRJP104 (systemd 245),
limited to personal units and with agent command lines shortened. Run:
    python3 tests/test_journal.py
"""
import collections
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import sysview as S  # noqa: E402

SAMPLE = os.path.join(HERE, "journal-sample.jsonl")


def load_sample():
    with open(SAMPLE) as f:
        return [json.loads(line) for line in f]


def feed(events, user=True):
    j = S.Journal(user)
    for e in events:
        j.feed(e)
    runs, warns, desc = j.by_unit()
    return j, runs, warns, desc


def ev(ts, mid, unit="x.service", inv="i1", user=True, **kw):
    e = {"__REALTIME_TIMESTAMP": str(int(ts * 1e6)), "MESSAGE_ID": mid}
    e["USER_UNIT" if user else "UNIT"] = unit
    if inv:
        e["USER_INVOCATION_ID" if user else "INVOCATION_ID"] = inv
    e.update(kw)
    return e


class RealSample(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.events = load_sample()
        cls.j, cls.runs, cls.warns, cls.desc = feed(cls.events)

    def raw_count(self, unit, pred):
        return sum(1 for e in self.events if e.get("USER_UNIT") == unit and pred(e))

    def test_every_invocation_is_one_run(self):
        invs = collections.defaultdict(set)
        for e in self.events:
            u = e.get("USER_UNIT", "")
            if (u.endswith(".service") or u.endswith(".scope")) and e.get("USER_INVOCATION_ID") and \
                    e.get("MESSAGE_ID") != S.MID_WARNING:
                invs[u].add(e["USER_INVOCATION_ID"])
        for unit, ids in invs.items():
            self.assertEqual(len(self.runs.get(unit, [])), len(ids), unit)

    def test_oneshot_timer_runs_end_and_succeed(self):
        runs = self.runs["claude-group-sync.service"]
        self.assertGreater(len(runs), 50)
        ended = [r for r in runs if r["end"] is not None]
        self.assertGreaterEqual(len(ended), len(runs) - 1)
        self.assertFalse(any(r["failed"] for r in runs))
        for r in ended:
            self.assertGreaterEqual(r["end"], r["start"])
            self.assertLess(r["end"] - r["start"], 120)

    def test_failed_oneshot_runs(self):
        want = self.raw_count("t3-fork.service", lambda e: e.get("MESSAGE_ID") == S.MID_FAILED)
        self.assertEqual(want, 2)
        failed = [r for r in self.runs["t3-fork.service"] if r["failed"]]
        self.assertEqual(len(failed), want)
        self.assertTrue(all(r["result"] == "exit-code" for r in failed))
        self.assertTrue(all("status=1" in r["exit"] for r in failed))

    def test_crash_looping_vendor_unit(self):
        want = self.raw_count("xdg-desktop-portal.service", lambda e: e.get("MESSAGE_ID") == S.MID_FAILED)
        failed = [r for r in self.runs["xdg-desktop-portal.service"] if r["failed"]]
        self.assertEqual(len(failed), want)
        self.assertTrue(all(r["result"] == "signal" for r in failed))

    def test_transient_unit_failure_and_description(self):
        manual = {u: rs for u, rs in self.runs.items() if u.startswith("t3-fork-manual-")}
        self.assertTrue(manual)
        self.assertEqual(sum(1 for rs in manual.values() for r in rs if r["failed"]), 1)
        for u in manual:
            self.assertTrue(self.desc[u].startswith("/home/anurag/Code/t3code-fork/t3-fork run"), self.desc[u])

    def test_manager_warnings(self):
        self.assertEqual(len(self.warns["t3code.service"]), 4)
        self.assertIn("ManagedOOMPreference", self.warns["t3code.service"][0][1])

    def test_agent_scopes(self):
        scopes = [u for u in self.runs if u.startswith("t3code-claude-")]
        self.assertGreater(len(scopes), 50)
        self.assertTrue(all(self.desc[u].startswith("/home/anurag/.local/bin/claude") for u in scopes if u in self.desc))
        done = [r for u in scopes for r in self.runs[u] if r["end"] is not None]
        self.assertGreater(len(done), 50)

    def test_lane_ticks_bucket_a_dense_timer(self):
        runs = self.runs["claude-group-sync.service"]
        t0, t1 = runs[0]["start"] - 1, runs[-1]["start"] + 1
        lane = S.lane_ticks([(r["start"], r["failed"]) for r in runs], t0, t1)
        self.assertLessEqual(len(lane["ticks"]), S.BUCKETS)
        self.assertEqual(sum(t[1] for t in lane["ticks"]), len(runs))

    def test_lane_bars_mark_failures(self):
        runs = self.runs["xdg-desktop-portal.service"]
        t0, t1 = runs[0]["start"] - 1, runs[-1]["start"] + 3600
        lane = S.lane_bars(runs, t0, t1)
        self.assertTrue(any(b[2] for b in lane["bars"]))
        self.assertTrue(any(m[1] == "bad" for m in lane["marks"]))
        for b in lane["bars"]:
            self.assertTrue(0 <= b[0] <= b[1] <= 1, b)


class Synthetic(unittest.TestCase):
    def test_scheduled_restart_counts(self):
        _, runs, _, _ = feed([
            ev(100, S.MID_STARTED, inv="a", JOB_TYPE="start", JOB_RESULT="done"),
            ev(200, S.MID_EXITED, inv="a", MESSAGE="x.service: Main process exited, code=exited, status=1/FAILURE"),
            ev(200, S.MID_FAILED, inv="a", MESSAGE="x.service: Failed with result 'exit-code'."),
            ev(210, S.MID_RESTART, inv="a", MESSAGE="x.service: Scheduled restart job, restart counter is at 1."),
            ev(210, S.MID_STARTED, inv="b", JOB_TYPE="start", JOB_RESULT="done"),
        ])
        a, b = runs["x.service"]
        self.assertTrue(a["failed"] and a["restart"])
        self.assertEqual(a["end"], 200)
        self.assertIsNone(b["end"])
        self.assertEqual(S.range_stats(runs["x.service"], 0), (1, 1))

    def test_failed_start_job(self):
        _, runs, _, _ = feed([
            ev(100, S.MID_STARTING, JOB_TYPE="start"),
            ev(105, S.MID_FAILED_START, JOB_TYPE="start", JOB_RESULT="failed"),
        ])
        r = runs["x.service"][0]
        self.assertTrue(r["failed"])
        self.assertEqual((r["start"], r["end"]), (100, 105))

    def test_system_manager_fields(self):
        _, runs, _, _ = feed([
            ev(100, S.MID_STARTING, unit="net-watchdog.service", inv="s1", user=False),
            ev(101, S.MID_SUCCEEDED, unit="net-watchdog.service", inv="s1", user=False),
            ev(102, S.MID_STARTED, unit="net-watchdog.service", inv="s1", user=False, JOB_RESULT="done"),
        ], user=False)
        r = runs["net-watchdog.service"][0]
        self.assertEqual((r["start"], r["end"], r["failed"]), (100, 101, False))

    def test_missing_invocation_attaches_to_open_run(self):
        _, runs, _, _ = feed([
            ev(100, S.MID_STARTED, inv="a", JOB_RESULT="done"),
            ev(150, S.MID_FAILED, inv=None, MESSAGE="x.service: Failed with result 'timeout'."),
        ])
        self.assertEqual(len(runs["x.service"]), 1)
        self.assertEqual(runs["x.service"][0]["result"], "timeout")

    def test_ignores_slices_and_foreign_scopes(self):
        _, runs, _, _ = feed([
            ev(100, S.MID_STARTED, unit="app-gnome-foo-123.scope"),
            ev(100, S.MID_STOPPED, unit="app-t3code-agents-1.slice"),
            ev(100, S.MID_STARTED, unit="t3code-claude-1.scope", MESSAGE="Started claude."),
        ])
        self.assertEqual(list(runs), ["t3code-claude-1.scope"])

    def test_collapse_ignores_digits(self):
        lines = [(1, "poll ok, +0 events"), (2, "poll ok, +3 events"), (3, "poll ok, +12 events"), (4, "other")]
        out = S.collapse(lines)
        self.assertEqual([o["n"] for o in out], [3, 1])
        self.assertEqual(out[0]["text"], "poll ok, +12 events")

    def test_parse_span_and_ts(self):
        self.assertAlmostEqual(S.parse_span("1w 4d 4h 21min 36.953678s"), 268 * 3600 + 21 * 60 + 36.953678, places=3)
        self.assertIsNone(S.parse_span("infinity"))
        self.assertEqual(S.parse_span("5min"), 300)
        self.assertIsNotNone(S.parse_ts("Wed 2026-12-16 15:08:04 JST"))
        self.assertIsNone(S.parse_ts(""))

    def test_cron_times(self):
        import time
        t0 = time.mktime((2026, 12, 13, 0, 0, 0, 0, 0, -1))
        times = S.cron_times("0 9 * * 1", t0, t0 + 14 * 86400)
        self.assertEqual([time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) for t in times],
                         ["2026-12-14 09:00", "2026-12-21 09:00"])
        self.assertEqual(S.cron_human("0 9 * * 1"), "Mondays 9:00 AM")


if __name__ == "__main__":
    unittest.main(verbosity=2)
