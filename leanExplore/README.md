# leanExplore

Search over Lean 4 declarations by name or by meaning, from a local copy of
[LeanExplore](https://www.leanexplore.com/)'s data, shared by every session on this machine.

It is an MCP server for Windows with Hyper-V, reached at `http://127.0.0.1:8019/mcp`.

LeanExplore is third-party code that holds two language models, about 4 GB of GPU memory in use.
Here it runs in a container inside its own Hyper-V VM, with a share of the host's graphics card.
A small front door on the host starts that VM when a search arrives and shuts it down after ten
idle minutes, which returns the GPU memory without relying on the code in the container to let it go.
The shutdown is `Stop-VM -Force`; if it fails and the VM is still running, it is tried again and `status` says so.

**Measured 2026-12-30** (RTX 4070 SUPER, Windows 11 Pro, 10 GB VM):

| | |
|---|---|
| first answer with the VM off | 27 s |
| searches after that, on the GPU | 0.6 to 0.7 s |
| the same on the CPU, when the card is full | about 22 s; 0.6 s with `rerank_top=0` |
| host GPU memory while loaded | 2.7 GB after loading, 4.4 GB after a full search |
| after the idle shutdown | back to its earlier level |

## Tools

All read-only. `search_summary` first, then one field at a time by id.

| tool | returns |
|---|---|
| `search_summary` | id, name and short description of each match |
| `get_source_code`, `get_source_link`, `get_docstring`, `get_module`, `get_dependencies` | that field of one declaration |
| `get_description` | an AI-written description; not evidence of what the declaration states |
| `status` | VM state, which device holds the models, idle time; never starts the VM |

Every search result and field carries `source`: the package version and the date of the data. Quote the date with
any "not found".

## OCR in the same VM

The VM can hold a second container: [Ollama](https://ollama.com/) with one OCR model. The front door
passes on two of Ollama's own calls, `GET /ocr/api/tags` and `POST /ocr/api/generate`, at
`http://127.0.0.1:8019/ocr`. Of a generate call only `model`, `prompt`, `images` and `options` pass, and
the answer is never streamed. `repoSearch`'s OCR command
takes it as `ocr_url` in `papers.json`.

Either service starts the VM, and it stays up until both have been idle. A page being read counts as use.

- **Card too full for the model:** the call is refused with 503 and the reason, also when the free memory
  cannot be read. Which device Ollama then uses is not checked.
- **503 means no answer could be had from the service**, so a script should stop. A page that takes over
  280 s gives 503 too. 400, 403 and 413 can be the front door's own refusals; Ollama's errors keep their code.
- **No other Ollama call passes**, so nothing can be pulled or deleted this way. Requests that carry a
  browser's headers are refused.

**Measured 2026-12-30** with `glm-ocr`, 4 photos and 4 scanned pages, against the same Ollama version and
model directly on Windows: the same words on all 8 pages in the first run of each. A second run of either
can differ in a few words on a page. A page took 4 to 9 s in the VM and 3 to 6 s on Windows, and the model
adds 3.4 GB to the host's GPU use in both.

## How it behaves

- **First call after a quiet spell** waits for the VM to boot and the models to load.
- **Card already busy** (less than `LEANEXPLORE_GPU_NEEDS_MB` free on the host when the models load):
  the models go on the CPU until the next shutdown. `status` shows which device is in use, read
  from the embedding model.
- **Queries stay here.** The HTTP call log is forced off, and the service in `backend/serve.py` never
  logs request text or returns it in an error.
- **Other VMs are safe.** The VM's Notes must contain `leanexplore-backend`; without it, every
  start and stop is refused.

## Configuration

| variable | meaning |
|---|---|
| `LEANEXPLORE_VM` | VM name (letters, digits, `-`, `_`) |
| `LEANEXPLORE_URL` | the service in it, e.g. `http://<vm-name>.mshome.net:8080` |
| `LEANEXPLORE_OCR_URL` | optional: the OCR service, e.g. `http://<vm-name>.mshome.net:8081` |
| `LEANEXPLORE_IDLE_MINUTES` | default 10 |
| `LEANEXPLORE_START_TIMEOUT` | seconds, default 300 |
| `LEANEXPLORE_GPU_NEEDS_MB` | default 5000 |
| `LEANEXPLORE_HOST`, `LEANEXPLORE_PORT` | default `127.0.0.1:8019`; loopback only |

The account running the server must be able to manage Hyper-V VMs.

## The VM

The guest reaches the card by GPU paravirtualization. **Microsoft documents this for Windows Server
and professional cards, not for Windows 11 with a GeForce card.** Community guides report it working
there with an Ubuntu 24.04 guest. It works on the machine above.

- **VM:** generation 2, Secure Boot off, fixed 10 GB memory, checkpoints off,
  `-GuestControlledCacheTypes $true -LowMemoryMappedIoSpace 1GB -HighMemoryMappedIoSpace 32GB`,
  `Add-VMGpuPartitionAdapter`, and `leanexplore-backend` in its Notes.
- **Kernel:** Ubuntu 24.04's `linux-image-generic` (6.8), not the cloud image's rolling `azure` one.
- **Driver:** `backend/build_dxgkrnl.sh` builds `dxgkrnl` from Microsoft's WSL2 kernel source with DKMS.
- **Libraries:** `System32\lxss\lib` and `Program Files\WSL\lib` go to `/usr/lib/wsl/lib`; the Linux
  files of the active `DriverStore\FileRepository\nv_disp*` folder go to
  `/usr/lib/wsl/drivers/<same folder name>`. **Copy both again after every NVIDIA update on the host.**
- **Service:** `backend/Containerfile` builds the image, `backend/setup_service.sh` runs it. Check the
  card first with the `torch` build stage and `backend/gputest.py`.
- **OCR service:** `backend/setup_ocr.sh`. Copy the model's `blobs`, `manifests` and `manifests-v2` files from
  an Ollama store. Fill `/srv/ocr-cache` as the script says, or the first page after each start takes over
  a minute.
- **Boot menu:** set `GRUB_TIMEOUT=0` and `GRUB_RECORDFAIL_TIMEOUT=0`; the cloud image's wait doubled
  the cold start.

Neither container has any network (the VM forwards one port to each), and both have a read-only file
system, no capabilities, and a memory cap. Data and models are mounted read-only.

**What this does not cover.** The VM itself is on a network, and its two ports have no password, so
anything that can reach the VM can call the services without the front door. The containers also talk to
the host's graphics driver, which is part of what they could attack.

## Run

    python -m leanexplore_server.server

## Tests

    python -m pytest -q
