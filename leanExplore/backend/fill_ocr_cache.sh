#!/bin/bash
# In the VM, as root, after the OCR service has read one page: keep the GPU code that the driver
# compiled for it. Without this the first page after every start takes over a minute. Run it again
# after a driver or image update.
set -euo pipefail
# /tmp/nv starts as a copy of what was kept before, so only a difference shows that something is new.
if docker exec ocr diff -rq /cache /tmp/nv >/dev/null; then echo 'nothing new to keep: read a page first'; exit 1; fi
rm -rf /srv/ocr-cache.new; mkdir -p /srv/ocr-cache.new
docker exec ocr tar cf - -C /tmp/nv . | tar xf - --no-same-owner -C /srv/ocr-cache.new
chown -R root:root /srv/ocr-cache.new; chmod -R u=rwX,go=rX /srv/ocr-cache.new
rm -rf /srv/ocr-cache; mv /srv/ocr-cache.new /srv/ocr-cache; du -sh /srv/ocr-cache
