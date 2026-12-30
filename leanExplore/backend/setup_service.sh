#!/bin/bash
# In the VM, as root: run the container as a service with no network, and pass port 8080 to its
# socket. Data in /srv/data, models in /srv/models, image `leanexplore` already built (fetch_data.sh).
set -euo pipefail
cat > /etc/systemd/system/leanexplore.service <<'U'
[Unit]
Description=LeanExplore search container
After=docker.service
Requires=docker.service
[Service]
ExecStartPre=/usr/bin/install -d -o 65534 -g 65534 -m 0700 /run/leanexplore
ExecStartPre=-/usr/bin/docker rm -f leanexplore
ExecStart=/usr/bin/docker run --rm --name leanexplore --network none --read-only --tmpfs /tmp \
  --cap-drop ALL --security-opt no-new-privileges --pids-limit 512 --memory 9g --memory-swap 9g \
  --device /dev/dxg -v /usr/lib/wsl:/usr/lib/wsl:ro \
  -v /srv/data:/data:ro -v /srv/models:/models:ro -v /run/leanexplore:/run/lx \
  -e LEAN_EXPLORE_VERSION=20260714_172516 leanexplore
ExecStop=/usr/bin/docker stop -t 3 leanexplore
Restart=always
RestartSec=2
[Install]
WantedBy=multi-user.target
U
cat > /etc/systemd/system/leanexplore-port.socket <<'U'
[Socket]
ListenStream=8080
[Install]
WantedBy=sockets.target
U
cat > /etc/systemd/system/leanexplore-port.service <<'U'
[Unit]
Requires=leanexplore-port.socket
[Service]
ExecStart=/usr/lib/systemd/systemd-socket-proxyd /run/leanexplore/http.sock
U
# The VM is switched off whenever it is idle, which must not land in the middle of an upgrade.
systemctl disable --now unattended-upgrades apt-daily.timer apt-daily-upgrade.timer 2>/dev/null || true
touch /etc/cloud/cloud-init.disabled
systemctl daemon-reload
systemctl enable --now leanexplore.service leanexplore-port.socket
systemctl restart leanexplore.service
