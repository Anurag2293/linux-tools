# sysview

A read-only page of everything that runs unattended on this machine: what exists, its state now,
and when it ran over the last 6 h, 24 h or 7 d. It is served on the tailnet at
`https://<machine>.<tailnet>.ts.net/sysview/` and works on the desktop, other machines and a phone.

It only reads. It never starts, stops or changes a unit, a container or a process.

Dependencies: Python 3.8+ (standard library only), systemd, and optionally `docker` (user in the
`docker` group), `tailscale` and `ss`. Each source that is missing just leaves its group empty.

## What it shows

Each row is a status dot, the name, a description, the state (uptime, or last and next run), any
flags, and a lane for the chosen range: a long-running thing is a bar, broken at restarts; each
timer run is a tick, red when it failed. Click a row for its last 200 log lines (identical
consecutive lines, digits ignored, fold into "×N since …"), its command and the `journalctl`
command that shows the same log.

| Group | Source |
| --- | --- |
| Services | `systemctl [--user] show` on units whose unit file is in `~/.config/systemd/user` or `/etc/systemd/system`, plus `tailscaled` and `docker` |
| Schedules | timers from the same places, and `crontab -l` (schedule plus the mtime of the file the job appends to) |
| One-off runs | transient services (`systemd-run`), live and from the journal; `--collect` units vanish when they exit, so the journal is the main source |
| Agent sessions | `t3code-*.scope` from the journal, as one row; click for the list |
| Containers | `docker ps -a`, `docker inspect`, and the event store below |
| Login items | `~/.config/autostart/*.desktop`, matched against `/proc` (follows `exec` wrapper scripts and `flatpak run`) |
| Exposed | `tailscale serve status --json`, listeners on the tailnet IP and on all interfaces (`ss -ltnp`, owner unit from `/proc/<pid>/cgroup`), and long-running children of the T3 server that aren't agents (e.g. `cloudflared tunnel`) |

Flags:

- an enabled timer that is not active or has no next run;
- a timer whose last run is older than twice its interval (`OnUnitActiveUSec` or an `OnCalendar` with a fixed step);
- failed runs or scheduled restarts in the range;
- systemd manager warnings about the unit (unknown keys and the like);
- a transient service running for more than 24 h;
- a running service whose last 50 log lines are one repeated message, digits ignored;
- a container running for more than 3 days with `restart=no`;
- a login item that is enabled but not running.

## History

- **systemd, user:** `journalctl --user -o json _UID=<uid> SYSLOG_IDENTIFIER=systemd` for 7 days at
  startup, then `--after-cursor` on each refresh. Runs are paired by invocation id: "Starting",
  "Started"/"Finished", "Succeeded", "Failed with result", "Main process exited", "Stopped",
  "Scheduled restart" and manager warnings (message ids in `sysview.py`).
- **systemd, system:** the same query, if the system journal is readable (user in
  `systemd-journal` or `adm`). Otherwise system units show only their last run, from
  `systemctl show`, with a note on the row.
- **Docker:** `docker events` only remembers about a day, so sysview follows it in a background
  thread and appends start, die and restart events to `~/.local/share/sysview/docker-events.jsonl`,
  dropping entries older than 8 days once a day. The current run comes from `docker inspect`.
- **Cron:** no run history; the lane shows the scheduled times (dim) and the log file's last write.

The server buckets ticks into 240 columns per lane, so a per-minute timer over 7 days is still a
few hundred elements. A state request takes about 0.6 s; results are cached for 10 s.

## Configure

Optional, `~/.config/sysview/config.json` (override with `SYSVIEW_CONFIG`). `links` names the
container a service drives when sysview can't tell from the command line (it finds
`docker exec|attach|logs|start|stop <name>` on its own):

```json
{
  "links": {
    "my-tail.service": "my_container"
  }
}
```

## Install

```bash
./install.sh
```

It links `sysview.service` into `~/.config/systemd/user`, enables it (`127.0.0.1:8790`), saves
`tailscale serve status --json` to `~/.local/share/sysview/`, and adds the Serve path:

```bash
tailscale serve --bg --https=443 --set-path /sysview http://127.0.0.1:8790
```

On a node without a Tailscale operator that last step needs root; the script prints the `sudo`
command instead of running it. Every URL in the page is relative, and `/sysview` redirects to
`/sysview/`.

After editing `sysview.py`, run `systemctl --user restart sysview`. Changes to `static/` need only
a reload.

## Test

```bash
python3 tests/test_journal.py
```

`tests/journal-sample.jsonl` is real `journalctl --user -o json` output from systemd 245, limited
to personal units and with agent command lines shortened.

## Files

| Path | Purpose |
| --- | --- |
| `sysview.py` | The server and all collectors |
| `static/` | `index.html`, `app.js`, `app.css` |
| `sysview.service` | systemd user unit |
| `install.sh` | Link and enable the unit, add the Serve path |
| `tests/` | Journal parser tests and the captured sample |
| `DESIGN.md` | The design this was built from |
