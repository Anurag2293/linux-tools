# sysview: see what runs in the background on RRJP104

## Goal

One page showing everything running unattended on this machine: what exists, its state now, and
when it ran. Readable from RRJP104, the Mac and the phone over the tailnet. Read-only: it never
starts, stops or changes anything. It's a personal tool, so working beats elegant.

## Rows and their sources

| Group | Source | Notes |
|---|---|---|
| Services | `systemctl --user show` / `systemctl show` on units whose FragmentPath is under `~/.config/systemd/user` or `/etc/systemd/system`, plus an allowlist of vendor units sysview depends on (`tailscaled`, `docker`) | One combined call per manager, explicit properties only |
| Schedules | timers of those units; `crontab -l` | Cron shows the schedule plus the mtime of the file the job appends to (parsed from `>> file` in the line) |
| One-off runs | transient `.service` units, from the journal for the range plus the live inventory; `--collect` units vanish when they exit, so the journal is the main source | Transient scopes are left out (Chrome, VTE, GNOME, snap), except `t3code-*.scope` |
| Agent sessions | `t3code-*.scope` from the journal | Shown as one aggregated row, with a lane of sessions and a count; expands to the list |
| Containers | `docker ps -a` plus `docker inspect` (StartedAt, FinishedAt, ExitCode, RestartPolicy) | History comes from the events store below |
| Login items | `~/.config/autostart/*.desktop` | Is it running: match Exec against `/proc` |
| Exposed | `tailscale serve status --json`, plus listeners on the tailnet IP and on `0.0.0.0` from `ss -ltnp`, plus long-running children of the T3 desktop app that aren't agents (e.g. `cloudflared tunnel`) | What can be reached from outside this process tree |

Where two rows are the same thing (the `rdt-cli` service is a `tail -f` wrapper around the `rdt_cli`
container), link them: the service row names the container. Don't try to merge them automatically.

## History (lanes)

- **systemd, user:**
  - `journalctl --user -o json --since <range> _UID=1001 SYSLOG_IDENTIFIER=systemd
    --output-fields=USER_UNIT,UNIT,MESSAGE_ID,JOB_TYPE,JOB_RESULT,USER_INVOCATION_ID,INVOCATION_ID,EXIT_CODE,EXIT_STATUS,MESSAGE`.
    `_PID` doesn't survive reboots.
  - Keep the parsed events in memory per range. Later polls fetch only `--since <last timestamp>`
    and append.
  - Message IDs:
    - `39f53479…` "Started"/"Finished" (JOB_RESULT done; a failed start is JOB_RESULT failed);
    - `7ad2d189…` "Succeeded";
    - `d9b373ed…` "Failed with result" and `98e32220…` for the process exit;
    - "Scheduled restart" messages are what count restarts;
    - `c772d24e…` is a manager warning about a unit, such as an unknown key.
  - Pair a start with its end by invocation id. A timer's own firings log nothing; its ticks come
    from the service it activates.
- **systemd, system** (`net-watchdog`, `cscored`): the user isn't in `systemd-journal`, so
  sysview can't read the system journal. Feature-detect at startup:
  - readable (`journalctl -n1 _PID=1` returns a line): the same query as for user units, with
    `UNIT`/`INVOCATION_ID`;
  - not readable: show only the last run, from `systemctl show -p Result,ExecMainStatus,ExecMainStartTimestamp,ExecMainExitTimestamp`,
    with a note on the row.
- **Docker:** `docker events` keeps only about a day in memory. sysview follows `docker events
  --filter event=start --filter event=die --filter event=restart --format '{{json .}}'` in a
  background thread and appends to `~/.local/share/sysview/docker-events.jsonl`, dropping entries
  older than 8 days once a day. On startup it seeds each container's current run from `docker
  inspect`.
- **Cron:** no per-run history, only the schedule and the log file's mtime.
- **Bucketing:** the server buckets ticks per lane into a fixed number of columns, about 240 (count,
  any failed), so a per-minute timer over 7 days isn't 10,000 DOM nodes.

## Flags

- An enabled timer that isn't active or has no next elapse (`t3-fork.timer` sits in this state
  between runs, so check which state is normal for it first).
- For timers with `OnUnitActiveUSec` or `OnCalendar` intervals, the last run older than twice the
  interval. Parse `TimersMonotonic`/`TimersCalendar` for that. `NextElapseUSecRealtime` is empty
  for monotonic timers; convert `NextElapseUSecMonotonic` from boot time.
- Failed runs or Scheduled restarts in the range (this catches crash loops that `Result` hides).
- Manager warnings about the unit.
- A transient service running for more than 24 h.
- A service whose last 50 log lines are one repeated message, ignoring digits so timestamps in the
  text don't hide repeats.
- A container running for more than 3 days with `restart=no` (likely forgotten).

## Layout

The user picked an inventory with a lane in each row.

- **Groups:** Services, Schedules, One-off runs, Agent sessions, Containers, Login items, Exposed.
- **Rows:** each row is a status dot, the name, the description, a state text (uptime, or last and
  next run, plus the flag), and a lane for the chosen range (6 h, 24 h or 7 d):
  - a long-running service is a bar, broken at restarts;
  - each timer run is a tick, red when it failed.
- **Phone layout:** the lane drops under the name line.
- **Details:** click a row for its last 200 log lines (`journalctl --user -u <unit> -n 200
  --output=short-iso`), with identical consecutive lines (digits ignored) collapsed into "×N since
  …", plus ExecStart, the schedule and the exact `journalctl` command.
- **Refresh:** the page polls every 30 s. Times are shown in JST, AM/PM.

## Serving

- `sysview.service` is a systemd user unit running one Python 3.8 stdlib process on
  127.0.0.1:8790.
- It's exposed with `tailscale serve --bg --https=443 --set-path /sysview http://127.0.0.1:8790`;
  fileview keeps `/`.
- Every URL in the page is relative (`api/state`, `static/app.js`). `/sysview` without a trailing
  slash redirects to `/sysview/`. Check how Tailscale strips the prefix, and test both the slash
  and no-slash URLs through the tailnet hostname.
- No auth beyond the tailnet, like gh-event-log and fileview.

## Files

`~/Code/linux-tools/sysview/`: `sysview.py`, `static/` (`index.html`, `app.js`, `app.css`), `sysview.service`,
`install.sh` (link and enable the unit, add the Tailscale path), and `README.md`. This follows the
layout of `~/Code/linux-tools/gh-event-log` and `~/Code/linux-tools/fileview`.
