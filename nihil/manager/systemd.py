"""Systemd bootstrap copied into containers made from older Nihil images."""

BOOTSTRAP_PATH = "/opt/nihil-systemd.sh"

# Keep the service sandbox, but drop UID via exec instead of systemd's CAP_SYS_ADMIN path.
# Negative OOM scores also require a capability absent in standard Docker.
POSTGRESQL_DROPIN = '''[Service]
OOMScoreAdjust=0
ExecStartPre=
ExecStartPre=!/usr/bin/setpriv --reuid=postgres --regid=postgres --init-groups /usr/bin/postgresql-check-db-dir ${PGROOT}/data
ExecStart=
ExecStart=!/usr/bin/setpriv --reuid=postgres --regid=postgres --init-groups /usr/bin/postgres -D ${PGROOT}/data
'''

BOOTSTRAP = r'''#!/bin/bash
set -e

if [ "${1:-}" = systemd-setup ]; then
    while IFS= read -r -d '' entry; do
        if [[ "$entry" =~ ^[a-zA-Z_][a-zA-Z0-9_]*= ]]; then
            export "$entry"
        fi
    done < /proc/1/environ

    # Reuse the image's resource deployment and its first-start lock.
    /opt/nihil/runtime/entrypoint.sh cmd /usr/bin/true
    if [ "${NIHIL_BROWSER_UI:-0}" = 1 ]; then
        /opt/nihil/runtime/browser_ui.sh >/tmp/nihil_browser_ui_boot.log 2>&1 &
    fi
    if [ "${NIHIL_VPN:-0}" = 1 ]; then
        openvpn --config /opt/nihil/vpn/client.ovpn --daemon
    fi
    exit 0
fi

export container=docker
mkdir -p /run/systemd/system/multi-user.target.wants
# Docker archive uploads (VPN, startup scripts, restores) must reach /tmp.
ln -sfn /dev/null /run/systemd/system/tmp.mount
cat > /run/systemd/system/nihil-boot.service <<'UNIT'
[Unit]
Description=Nihil resources and runtime setup
After=local-fs.target
Before=multi-user.target

[Service]
Type=oneshot
ExecStart=/bin/bash /opt/nihil-systemd.sh systemd-setup
RemainAfterExit=yes
TimeoutStartSec=0

[Install]
WantedBy=multi-user.target
UNIT
ln -sfn /run/systemd/system/nihil-boot.service /run/systemd/system/multi-user.target.wants/nihil-boot.service
exec /usr/lib/systemd/systemd
'''
