# t3code-fork

Keeps small UI patches in the T3 Code desktop app on rr-gazelle. The desktop app is the stock
nightly AppImage and updates itself from GitHub. The patches are web-only: this builds the web UI
with them for the installed version and publishes it to `~/.t3/fork/frontend`, which the app
loads through View → Use Custom Frontend…. The T3 server is never touched.

## Why it works this way

- The custom frontend replaces only the web UI; the desktop shell, its updater and the server stay
  stock, so nothing here builds Electron, an AppImage or native code. A web build takes about a
  minute.
- The build sets `APP_VERSION` to the installed version (`apps/web/vite.config.ts` reads it).
  Without it the rebased tree reports another version and the UI flags the server as outdated
  (`apps/web/src/versionSkew.ts`).
- Publishing copies the assets first, then puts `index.html` in place by an atomic rename. The app
  watches the folder and reloads the window when `index.html` changes, so a publish shows up
  without a restart. `index.html` is never deleted: if the app starts while it's missing, it uses
  the bundled UI for the whole session.
- `~/.t3/fork/frontend` must stay a real directory, not a symlink: the app keeps the folder only
  while its realpath equals the saved path.
- Old assets stay after a publish, because open pop-out windows still load old chunks. Each run
  deletes files that have left the build (`~/.t3/fork/frontend.files` lists the current ones) once
  they are 2 days old; publishing stamps leaving files, so their age counts from then.
- Story points don't go through the desktop bridge any more. `t3-story-points.service` serves them
  on `http://127.0.0.1:47142/story-points?ids=org/123,org/456` (up to 200 ids) with one
  `az rest` workitemsbatch call per organization (`az` from PATH, then `~/.local/bin/az`, 20 s
  timeout). It answers a number, `null` when the item has none, and leaves out an id it can't
  read (including one the batch didn't return). It allows the `t3code://app` origin (the desktop app's page) and requests without an
  Origin (curl), and rejects any other Origin or Host. The UI hides the points when the service
  doesn't answer. `/health` answers `{"ok": true}`.
- `t3-ticktick.service` is the TickTick panel's way to TickTick's open API, on `http://127.0.0.1:47143`,
  for the app's page or a local program, never for another web page. The page never sees the API
  token; the service reads it from `~/.config/t3-ticktick/token` (mode 0600) on every call.
  - Reads: `/today` (the last 14 days, today included, JST), `/open` (every open task, 200 at most
    because TickTick stops there), `/completed` (the last 30 days), `/search?q=`, `/lists` (with
    groups and tags), `/columns`, `/task` and `/comments`.
  - Writes: `/create`, `/update`, `/move`, `/delete`, `/complete`, `/comment` and `/uncomment`.
  - Before it completes a task it reads the task again and answers `changed` when the dates differ
    from the ones on screen: a repeating task keeps its id and only moves its date, so an old row
    would complete the next occurrence. The API has no conditional completion, so a date moved
    between that read and the write goes unseen.
  - Every other edit of a task names the version (etag) it was made on, and the service refuses it
    when TickTick has a newer one, because TickTick itself does not check.
  - A task with checklist items keeps its notes in another field (`desc`, not `content`), so the
    service moves the notes when the first item is added and when the last one goes.
  - The open API has no attachments, no way to set a task's length (it drops the start or the end),
    no trash and no list settings, so the panel has none either.
  - `ticktick/verify.py` tests the service against a fake TickTick.
- Which tasks belong to a thread is kept by T3's own server, as issue links of the tracker
  `ticktick` (`thread.issue.link`), so a link outlives completing the task and settling the
  thread. A link's key is the task id, with `@<day>` for a repeating task. "Link task" is in the
  thread details and in Linked items. A thread that is the only one with a task's title gets the
  link on its own, unless a task was unlinked from it before.
- The panel keeps four things in its own localStorage: the tasks of drafts, which have no thread to
  link yet, with a copy of the server's links for threads the app has not loaded
  (`t3code:ticktick-links:v1`), the threads that a task was unlinked from
  (`t3code:ticktick-unlinked:v1`), notes that are not saved yet (`t3code:ticktick-notes:v1`,
  because the window reloads on every publish) and the chosen list, grouping and sorting
  (`t3code:ticktick-layout:v1`). The notes editor holds the markdown itself and only styles it, so
  notes come back exactly as TickTick had them.
- A timer, not a path unit: the updater unlinks the AppImage and then moves the new one in, and a
  path unit can miss the second event. Each run reads the installed version only when the file's
  inode, size or mtime changed, and asks GitHub (`gh api`) for the newest nightly.
- Each run also unmounts dead `/tmp/.mount_T3-*` folders. When the app relaunches itself after
  an update, the new process inherits PATH entries for earlier AppImage mounts; once one of those
  dies, looking up `xdg-open` fails with "Transport endpoint is not connected" and links stop
  opening in the browser.
- Public cloud config (Clerk key, relay URL) comes from the repo's `.env.example`, the same
  values the stock build uses.

## Pieces

| What | Where |
| --- | --- |
| Patches | branch `fork/desktop` in `~/Code/t3code`: a nightly tag plus the web patch commits. Not pushed. |
| Build worktree | `~/Code/t3code/.worktrees/fork-build` (detached, reset every run); the build lands in its `apps/web/dist` |
| Published UI | `~/.t3/fork/frontend`, with `frontend.version`, `frontend.tip` (the branch tip it was built from) and `frontend.files` next to it |
| Script | `t3-fork`, symlinked to `~/.local/bin/t3-fork` |
| Story points | `story-points/story-points.py`, port 47142 |
| TickTick tasks | `ticktick/ticktick.py`, port 47143; token in `~/.config/t3-ticktick/token` |
| State | `~/.t3/fork/`: logs, `installed.*` (cached installed version), `checked` (last newer nightly the patches built on), `failed.<tag>`, `fix-thread.<tag>`, `drift.*`, `last-result` |
| Units | `systemd/t3-fork.timer` (every 10 minutes) starts `t3-fork.service`; `systemd/t3-story-points.service`; `systemd/t3-ticktick.service` |

```sh
t3-fork status        # installed version, published frontend, what the app loads, both services
t3-fork run [--force] # publish for the installed version if needed; check a newer nightly
journalctl --user -u t3-fork.service   # or ~/.t3/fork/logs/
```

## What a run does

1. **Installed version changed, branch tip moved, or `--force`:** rebase `fork/desktop` onto the
   installed version's tag in the build worktree, build, check the build (version string and
   patch markers in the bundle), publish. The branch moves forward to that tag, never back.
2. **A newer nightly is out than the installed one:** rebase onto it and build, as a check only,
   so a conflict reaches a fix thread before the app updates. Nothing is published; step 1
   publishes it once the app is on that version.
3. **Drift checks:** notify once when `customFrontend` in `~/.t3/userdata/desktop-settings.json`
   doesn't point at `~/.t3/fork/frontend`, or when `t3-story-points` or `t3-ticktick` doesn't answer,
   and log when it clears. `t3-fork status` shows all three.

If the branch already sits on a newer nightly than the installed one (a fix thread rebased it
ahead) and doesn't apply to or build on the older tag, the run waits for the app to update
instead of failing. A patch that follows an upstream change (such as a moved import) often still
applies to the older tag but no longer builds there.

## Install the units

```sh
ln -sfn ~/Code/linux-tools/t3code-fork/systemd/{t3-fork.service,t3-fork.timer,t3-story-points.service,t3-ticktick.service} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now t3-fork.timer t3-story-points.service t3-ticktick.service
```

`t3-ticktick` needs an API token: in TickTick's web app, Settings → Account → API Token. Put it in
`~/.config/t3-ticktick/token` with mode 0600; no restart is needed.

Then in T3 Code: View → Use Custom Frontend…, pick `~/.t3/fork/frontend`, then Trust and Use.

## Each nightly

1. T3 Code offers the stock update; install it. The app relaunches on stock with its bundled UI
   until the next step (or keeps loading the older published UI, which then reports the old
   version).
2. Within 10 minutes the timer builds the patched UI for the new version and publishes it; the
   window reloads on its own. Only the UI reloads; the T3 server and its agent threads keep
   running.

If the patch no longer applies, or the build or its checks fail, nothing is published. The run
records `failed.<tag>` with the branch tip and retries that tag only when the branch moves, after
3 hours, or with `--force`. It also opens a T3 thread in the `~/Code/linux-tools` project ("Fix T3 fork build
on <tag>", `t3 thread start`) that rebases or fixes `fork/desktop` and runs `t3-fork run`, and
notifies. The thread commits its fixes: patch changes on `fork/desktop` (never pushed), and
changes to `t3code-fork/`, reviewed with sol-loop, then pushed to `main`. It opens one thread per
nightly tag and records it in `~/.t3/fork/fix-thread.<tag>`; later runs that fail on the same tag
only log. Delete that file to have the next failing run open a new thread. `T3_FORK_FIX_PROJECT`,
`T3_FORK_FIX_PROVIDER` and `T3_FORK_FIX_MODEL` choose where it runs and on which model; for a
manual test run, `T3_FORK_T3_CLI=/bin/false` keeps it from opening one.

To fix it by hand instead: rebase `fork/desktop` onto the new tag, then `t3-fork run`.

`~/Code/linux-tools/t3.json` offers scripts for status and rebuild. Import them once from
"From t3.json" in the T3 scripts menu.

## Adding a patch

Patches must stay web-only (`apps/web`); the desktop app is stock. Commit the patch on
`fork/desktop` (on top of the current nightly tag). The repo's pre-commit hook needs git 2.32,
and this machine has 2.25, so check the files yourself in `.worktrees/fork-build` while holding
`flock ~/.t3/fork/lock`: `vp fmt --check <files>`, then `effect-tsgo vp lint <files>` with
`typeAware` and `typeCheck` set to false in that tree's `vite.config.ts`. Reset the tree with
`git checkout -- .` afterwards, then commit with `--no-verify`. `t3-fork run` publishes it (the
moved branch tip triggers a rebuild); add a string only the new patch puts in the bundle to
`PATCH_MARKERS` in `t3-fork`.

## Build prerequisites

Node 26.12.1 under `~/.nvm`, `corepack` on PATH (the run puts a corepack `pnpm` shim in
`~/.t3/fork/bin`, since Vite+ needs `pnpm` on PATH), `rsync`.

There is no typecheck step and no type-aware lint: upstream's checker (`effect-tsgo tsrs`) is a
binary that needs glibc 2.34, and Ubuntu 20.04 has 2.31. The run instead checks that the version
and the patches are in the built bundle.
