# Building the VM

From a stock Ubuntu 24.04 image to a working search server. The commands on Windows are PowerShell, run
from this folder (`leanExplore`). `backend/` holds what runs in the VM, `backend/host/` what runs on
Windows.

**Tested 2026-12-30** by building a second VM with these steps, OCR included, on Windows 11 Pro with an RTX
4070 SUPER. It took about 20 minutes, downloads included. The base image was Ubuntu's Azure one, set to read the
seed disk as described below, so the generic image itself is untested. With the VM off, the first search took
24 s and later ones about 0.6 s. With the idle limit set to 2 minutes, it shut down and gave the graphics
memory back.

## What you need

- Windows 11 Pro with Hyper-V on, and an account that may manage it.
- An NVIDIA card with about 5 GB free. Built and measured on an RTX 4070 SUPER with 12 GB.
- WSL installed (`wsl --install --no-distribution`). Only its GPU library files are used.
- Python 3.11 or later, with `pip install "mcp>=1.27,<2" pycdlib`. Version 2 of `mcp` does not work here.
- 10 GB of **free** memory whenever the VM runs, or it will not start. About 40 GB of disk: the VM's disk file is 38 GB here.
- About 10 GB of downloads for search, and 6 GB more for OCR.
- **An Ubuntu 24.04 server cloud image as a `.vhd` or `.vhdx`.** Its cloud-init must read a NoCloud seed
  disk. Ubuntu's generic image does; one made for Azure looks only for Azure's settings until
  `datasource_list: [ NoCloud, None ]` is set in it. An `.img` file has to be converted first, for example with
  `qemu-img convert -O vhdx`.

Sharing a card this way is documented by Microsoft for Windows Server and professional cards, not for
Windows 11 with a GeForce card. **Save your work first:** the card also drives your screen.

## 1. Create the VM

```powershell
powershell -ExecutionPolicy Bypass -File backend\host\create_vm.ps1 -BaseImage D:\images\ubuntu-24.04.vhdx
```

It makes `C:\Hyper-V\leanexplore`, a login key for this VM only, and a VM with a share of the card. It
refuses to reuse a name or folder, so after a failed try, remove both as at the end of this page. The first boot also installs packages, which took under a minute here.

The steps below use this shorthand:

```powershell
$cfg = 'C:\Hyper-V\leanexplore\ssh\config'
function Wait-Lx { do { Start-Sleep 3; ssh -F $cfg lx true 2>$null } until ($LASTEXITCODE -eq 0) }
Wait-Lx
ssh -F $cfg lx 'cloud-init status --wait'
```

## 2. Kernel and driver

```powershell
scp -r -F $cfg backend lx:app
ssh -F $cfg lx 'sudo bash app/prepare_vm.sh'
Stop-VM leanexplore
Get-VMDvdDrive -VMName leanexplore | Remove-VMDvdDrive
Start-VM leanexplore; Wait-Lx
powershell -ExecutionPolicy Bypass -File backend\host\copy_driver.ps1
ssh -F $cfg lx 'sudo bash app/build_dxgkrnl.sh /usr/src/wsl2-kernel && ls -l /dev/dxg && /usr/lib/wsl/lib/nvidia-smi'
```

`uname -r` in the VM should now say 6.8, and `nvidia-smi` should show your card.

## 3. Check the card before going on

```powershell
ssh -F $cfg lx 'cd app && docker build --target torch -t lx-torch -f Containerfile . && docker run --rm --network none --read-only --tmpfs /tmp --cap-drop ALL --device /dev/dxg -v /usr/lib/wsl:/usr/lib/wsl:ro lx-torch python /app/gputest.py'
```

The last line must say `matches cpu: True | half precision: True`. A warning about NumPy before it does no harm. **If it fails, stop here:** everything after this depends on it.

## 4. The search service

```powershell
ssh -F $cfg lx 'cd app && docker build -t leanexplore -f Containerfile . && sudo bash fetch_data.sh && sudo bash setup_service.sh'
Start-Sleep 20; curl.exe -s http://leanexplore.mshome.net:8080/health
```

An answer with `"ready": false` is right at this point: the models are loaded by the first search.

The search data is version `20260714_172516`, pinned in `fetch_data.sh` and `setup_service.sh`. Change both
together. The models are pinned by commit.

## 5. OCR (optional)

```powershell
ssh -F $cfg lx 'cd app && sudo bash fetch_ocr.sh && sudo bash setup_ocr.sh'
```

Now do step 6, then read one page through the front door and keep the GPU code that was compiled for it.
Without this, the first page after every start takes over a minute:

```powershell
$page = [Convert]::ToBase64String([IO.File]::ReadAllBytes('C:\path\to\page.png'))
$body = @{ model = 'glm-ocr'; prompt = 'Text Recognition:'; images = @($page) } | ConvertTo-Json
(Invoke-RestMethod http://127.0.0.1:8019/ocr/api/generate -Method Post -ContentType application/json -Body $body).response
ssh -F $cfg lx 'sudo bash app/fill_ocr_cache.sh'
```

## 6. The front door

```powershell
$env:LEANEXPLORE_VM = 'leanexplore'
$env:LEANEXPLORE_URL = 'http://leanexplore.mshome.net:8080'
$env:LEANEXPLORE_OCR_URL = 'http://leanexplore.mshome.net:8081'   # only with step 5
python -m leanexplore_server.server
```

Register it in your MCP client, for Claude Code:

```powershell
claude mcp add --transport http --scope user leanExplore http://127.0.0.1:8019/mcp
```

To keep it running, use the `leanExplore` entry in
[`mcpSupervisor/mcp-servers.sample.json`](../mcpSupervisor/mcp-servers.sample.json). With OCR, add
`LEANEXPLORE_OCR_URL` to its `env`.

**Check the whole path:** switch the VM off with `Stop-VM leanexplore` and search. The first answer should
come after about half a minute. After ten idle minutes, `Get-VM leanexplore` should say `Off`.

## Upkeep

**Stop the front door first,** and start it again afterwards. It shuts down any running `leanexplore` VM that
it has not been asked to use for ten minutes, also one that you started by hand.

- **After every NVIDIA update on Windows:** start the VM, run `copy_driver.ps1`, and restart the VM. With OCR,
  then start the front door, read a page through it, and run `fill_ocr_cache.sh` while the VM is still up.
- **Updates in the VM are off,** because a shutdown could land in the middle of one. Run them by hand. A new
  kernel gets the driver rebuilt by DKMS; a kernel newer than 6.8 may need changes to it.

## If something fails

| what you see | likely cause |
|---|---|
| `ssh` cannot log in after the first boot | the image did not read the seed disk: see the last point under "What you need" |
| `ssh` says the host key changed | the seed disk was taken out before `prepare_vm.sh` ran |
| `Start-VM` says it cannot allocate memory | less than 10 GB is free on Windows |
| the driver does not build | the VM still runs another kernel: `uname -r` |
| `nvidia-smi` fails after a Windows driver update | the copied files are the old driver's: run `copy_driver.ps1` |
| the search container restarts again and again | `docker logs leanexplore`; the VM may have less than 10 GB |
| OCR's first page takes over a minute each time | `/srv/ocr-cache` is empty or from another driver |

To remove everything: `Stop-VM leanexplore; Remove-VM leanexplore`, then delete `C:\Hyper-V\leanexplore`.
