# linux-tools

Small tools I use every day on Ubuntu 20.04 (GNOME on X11). Each folder is a
self-contained tool with its own README and install steps.

| Tool | What it does |
| --- | --- |
| [custom-emoji-picker](custom-emoji-picker/) | Keyboard-first GTK emoji picker |
| [ferry](ferry/) | Phone screenshots from the Pixel over adb (Wi-Fi or Tailscale) |
| [fileview](fileview/) | Tailnet file viewer behind agent links (systemd user service) |
| [gh-event-log](gh-event-log/) | Log your GitHub PR activity via `gh` and serve it read-only on the tailnet |
| [lens](lens/) | Translate everything on screen in place (Japanese to English) |
| [macos-look](macos-look/) | macOS look for GNOME 3.36: WhiteSur theme, bottom dock, clock and banners on the right |
| [snap-corner](snap-corner/) | Native GTK screenshot tool |
| [sysview](sysview/) | Read-only tailnet page of everything that runs unattended: services, timers, one-off runs, containers |
| [ticktick-cli](ticktick-cli/) | TickTick from the shell, for agents, without task cards in T3 Code threads |

## Conventions

- One folder per tool, named after the tool. Nothing tool-specific at the root.
- Each tool has a `README.md` covering what it does, dependencies, and how to install it.
- Installed copies point back here with symlinks (`~/.local/bin`, `~/.config/systemd/user`,
  and so on), so editing the repo is editing the live tool.
- Commit messages start with the tool name: `fileview: play videos embedded in pptx`.
- Upstream projects checked out alongside (for example `t3code/`) are gitignored.

## License

[MIT](LICENSE)
