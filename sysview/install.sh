#!/usr/bin/env bash
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
unit_dir="$HOME/.config/systemd/user"
state_dir="$HOME/.local/share/sysview"

mkdir -p "$unit_dir" "$state_dir"
if [ "$here" = "$HOME/Code/linux-tools/sysview" ]; then
    ln -sf "$here/sysview.service" "$unit_dir/sysview.service"
else
    sed "s|%h/Code/linux-tools/sysview|$here|" "$here/sysview.service" > "$unit_dir/sysview.service"
fi

systemctl --user daemon-reload
systemctl --user enable --now sysview.service
systemctl --user --no-pager status sysview.service | head -5

serve=(tailscale serve --bg --https=443 --set-path /sysview http://127.0.0.1:8790)
if ! tailscale serve status --json | grep -q '"/sysview"'; then
    backup="$state_dir/serve-before-sysview-$(date +%Y%m%d-%H%M%S).json"
    tailscale serve status --json > "$backup"
    echo "saved the current Serve config to $backup"
    if ! "${serve[@]}"; then
        echo "Serve needs root here. Run once: sudo ${serve[*]}"
        echo "(or let your user manage Serve: sudo tailscale set --operator=\$USER)"
        exit 1
    fi
fi
tailscale serve status
