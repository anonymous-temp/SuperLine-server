#!/bin/sh
set -eu
source_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if ! command -v logrotate >/dev/null 2>&1; then
    printf '%s\n' 'Install the distro logrotate package before running this installer.' >&2
    exit 1
fi
install -d -m 0700 /root/superline/ops /root/superline/backups
install -m 0700 "$source_dir/backup.py" /root/superline/ops/backup.py
install -m 0644 "$source_dir/superline-backup.service" "$source_dir/superline-backup.timer" /etc/systemd/system/
install -m 0644 "$source_dir/superline.logrotate" /etc/logrotate.d/superline
systemctl daemon-reload
systemctl enable --now logrotate.timer superline-backup.timer
