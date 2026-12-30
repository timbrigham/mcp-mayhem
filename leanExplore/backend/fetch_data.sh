#!/bin/bash
# In the VM, as root, after the `leanexplore` image is built: download the search data (3.6 GB) and
# the two models (2.4 GB). This is the only time that image runs with a network.
set -euo pipefail
version=20260714_172516         # also LEAN_EXPLORE_VERSION in setup_service.sh
mkdir -p /srv/data /srv/models
docker run --rm -i --user 0 --cap-drop ALL --security-opt no-new-privileges \
  -v /srv/data:/data -v /srv/models:/models -e HF_HUB_OFFLINE=0 -e VERSION=$version leanexplore bash -s <<'I'
set -euo pipefail
lean-explore data fetch --version "$VERSION"
python - <<'P'
from pathlib import Path
from huggingface_hub import snapshot_download
for repo, commit in (("Qwen/Qwen3-Embedding-0.6B", "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3"),
                     ("Qwen/Qwen3-Reranker-0.6B", "e61197ed45024b0ed8a2d74b80b4d909f1255473")):
    folder = Path(snapshot_download(repo, revision=commit)).parents[1]
    # The service asks for "main" while offline, and a download by commit does not record it.
    (folder / "refs").mkdir(exist_ok=True)
    (folder / "refs" / "main").write_text(commit)
P
I
chown -R root:root /srv/data /srv/models; chmod -R u=rwX,go=rX /srv/data /srv/models
