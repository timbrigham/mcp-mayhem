#!/bin/bash
# In the VM, as root, for the optional OCR service: download the OCR model (2.5 GB) with the same
# Ollama that will run it. This is the only time that container has a network.
set -euo pipefail
image=ollama/ollama@sha256:d77166071334b4e4f1047054cbf9492e444b2d34dcd4b4dea571ef3aeeed896d   # 0.40.25, as in setup_ocr.sh
mkdir -p /srv/ocr-models /srv/ocr-cache
docker run --rm --cap-drop ALL --security-opt no-new-privileges -v /srv/ocr-models:/models \
  -e OLLAMA_MODELS=/models -e HOME=/tmp --entrypoint /bin/sh "$image" -c \
  'ollama serve >/tmp/log 2>&1 & for i in $(seq 30); do ollama list >/dev/null 2>&1 && break; sleep 1; done; ollama pull glm-ocr && ollama list'
chown -R root:root /srv/ocr-models; chmod -R u=rwX,go=rX /srv/ocr-models
