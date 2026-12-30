# leanExplore

Search over Lean 4 declarations by name or by meaning, from a local copy of
[LeanExplore](https://www.leanexplore.com/)'s data, shared by every session on this machine.

LeanExplore is third-party code that holds two language models, about 4 GB of GPU memory in use.
Here it runs in a container inside its own Hyper-V VM, with a share of the host's graphics card.
A small front door on the host starts that VM when a search arrives and shuts it down after ten
idle minutes, which returns the GPU memory whatever the code inside does.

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

Every answer carries `source`: the package version and the date of the data. Quote the date with
any "not found".

## How it behaves

- **First call after a quiet spell** waits for the VM to boot and the models to load.
- **Card already busy** (less than `LEANEXPLORE_GPU_NEEDS_MB` free on the host when the models load):
  the models go on the CPU until the next shutdown. `status` shows which device is in use, read
  from the model itself.
- **Queries stay here.** The HTTP call log is forced off, and the container's service never logs or
  returns request text in an error.
- **Other VMs are safe.** The VM's Notes must contain `leanexplore-backend`; without it, every
  start and stop is refused.

## Configuration

| variable | meaning |
|---|---|
| `LEANEXPLORE_VM` | VM name (letters, digits, `-`, `_`) |
| `LEANEXPLORE_URL` | the service in it, e.g. `http://<vm-name>.mshome.net:8080` |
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
- **Boot menu:** set `GRUB_TIMEOUT=0` and `GRUB_RECORDFAIL_TIMEOUT=0`; the cloud image's wait doubled
  the cold start.

The container has no network at all (it answers on a unix socket that the VM forwards), a read-only
file system, no capabilities, and a memory cap. Data and models are mounted read-only.

## Tests

    python -m pytest -q
