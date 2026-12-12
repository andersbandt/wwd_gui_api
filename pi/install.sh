#!/usr/bin/env bash
# Install or update the watch time sync on a Raspberry Pi: sudo pi/install.sh
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if ! /usr/bin/python3 -c 'import dbus, gi' 2>/dev/null; then
    apt-get install -y python3-dbus python3-gi
fi
install -D -m 644 "$repo/common/ble_client.py" /opt/wwd-time-sync/common/ble_client.py
install -D -m 644 "$repo/pi/wwd_time_sync.py" /opt/wwd-time-sync/pi/wwd_time_sync.py
install -m 644 "$repo/pi/wwd-time-sync.service" "$repo/pi/wwd-time-sync.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now wwd-time-sync.timer

echo "Installed. The watch will be set to this machine's local time: $(date)"
echo "Sync now:  sudo systemctl start wwd-time-sync"
echo "Log:       journalctl -u wwd-time-sync"
echo "Remove:    sudo systemctl disable --now wwd-time-sync.timer && sudo rm -r /opt/wwd-time-sync /etc/systemd/system/wwd-time-sync.*"
