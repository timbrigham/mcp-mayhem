#!/bin/bash
# In the VM, as root: run Ollama with one OCR model as a service with no network, and pass port 8081
# to it. Run fetch_ocr.sh first. The model store is in /srv/ocr-models, owned by root:
# `blobs/`, `manifests/` and `manifests-v2/`. Without the last, Ollama fails on a read-only store.
# /srv/ocr-cache holds the GPU code that the driver compiles on first use, about 70 s of work. The
# container cannot write there and works on a copy in memory, as the driver ignores a read-only one.
# After a driver or image update, fill it again: read a page, then run fill_ocr_cache.sh.
# Ollama listens on TCP only, so the port's proxy is started INSIDE the container's network
# namespace: the listening socket belongs to the VM, the connection it makes to the container.
set -euo pipefail
cat > /etc/systemd/system/ocr.service <<'U'
[Unit]
Description=OCR model container
After=docker.service
Requires=docker.service
[Service]
ExecStartPre=-/usr/bin/docker rm -f ocr
ExecStart=/usr/bin/docker run --rm --name ocr --network none --read-only --tmpfs /tmp \
  --user 65534:65534 --cap-drop ALL --security-opt no-new-privileges --pids-limit 512 \
  --memory 4g --memory-swap 4g --device /dev/dxg -v /usr/lib/wsl:/usr/lib/wsl:ro \
  -v /srv/ocr-models:/models:ro -v /srv/ocr-cache:/cache:ro -e CUDA_CACHE_PATH=/tmp/nv \
  -e LD_LIBRARY_PATH=/usr/lib/wsl/lib -e HOME=/tmp \
  -e OLLAMA_MODELS=/models -e OLLAMA_NOPRUNE=1 -e OLLAMA_HOST=127.0.0.1:11434 \
  -e OLLAMA_KEEP_ALIVE=60s -e OLLAMA_FLASH_ATTENTION=1 -e OLLAMA_KV_CACHE_TYPE=q8_0 \
  --entrypoint /bin/sh ollama/ollama@sha256:d77166071334b4e4f1047054cbf9492e444b2d34dcd4b4dea571ef3aeeed896d \
  -c 'cp -r /cache /tmp/nv; exec ollama serve'
ExecStop=/usr/bin/docker stop -t 3 ocr
Restart=always
RestartSec=2
[Install]
WantedBy=multi-user.target
U
cat > /etc/systemd/system/ocr-port.socket <<'U'
[Socket]
ListenStream=8081
[Install]
WantedBy=sockets.target
U
cat > /etc/systemd/system/ocr-port.service <<'U'
[Unit]
Requires=ocr-port.socket
BindsTo=ocr.service
After=ocr.service
[Service]
ExecStart=/bin/bash -c 'exec nsenter --net=/proc/$(docker inspect -f "{{.State.Pid}}" ocr)/ns/net /usr/lib/systemd/systemd-socket-proxyd 127.0.0.1:11434'
U
systemctl daemon-reload
systemctl enable --now ocr.service ocr-port.socket
systemctl restart ocr.service
