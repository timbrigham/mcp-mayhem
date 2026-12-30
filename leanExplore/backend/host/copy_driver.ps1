# On the Windows host: copy the Linux half of the installed NVIDIA driver into the VM. Run it when
# building the VM and again after every NVIDIA update, with the VM running.
#   .\copy_driver.ps1 [-SshConfig C:\Hyper-V\leanexplore\ssh\config]
param([string]$SshConfig = 'C:\Hyper-V\leanexplore\ssh\config')
$ErrorActionPreference = 'Stop'
# Windows' own tools: Git's tar, often first on PATH, reads C: as the name of a host.
$sys = "$env:WINDIR\System32"
$card = @(Get-CimInstance Win32_VideoController | Where-Object Name -match 'NVIDIA')[0]
if (-not $card) { throw 'no NVIDIA card found' }
$driver = Split-Path (($card.InstalledDisplayDrivers -split ',')[0])        # the folder in use now
$folder = Split-Path $driver -Leaf
if ($folder -notmatch '^nv[\w.-]+$') { throw "unexpected driver folder: $driver" }
$libs = 'C:\Windows\System32\lxss\lib', 'C:\Program Files\WSL\lib'
foreach ($p in $libs) { if (-not (Test-Path $p)) { throw "$p is missing: install or update WSL (wsl --update)" } }

$tmp = Join-Path ([IO.Path]::GetTempPath()) ("lx-driver-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory $tmp | Out-Null
try {
    $names = @(Get-ChildItem $driver -File | Where-Object Name -match '\.so(\.|$)|^nvidia-smi$|\.bin$' | ForEach-Object Name)
    if ($names -notcontains 'nvidia-smi') { throw "$driver holds no Linux files" }
    # -h: some of these are links on the host, and the VM needs the files.
    & "$sys\tar.exe" -chf "$tmp\driver.tar" -C $driver $names
    if ($LASTEXITCODE) { throw 'tar failed' }
    & "$sys\tar.exe" -chf "$tmp\lib.tar" -C $libs[0] . -C $libs[1] .
    if ($LASTEXITCODE) { throw 'tar failed' }
    & "$sys\OpenSSH\scp.exe" -q -F $SshConfig "$tmp\driver.tar" "$tmp\lib.tar" lx:/tmp/
    if ($LASTEXITCODE) { throw 'scp failed: is the VM running?' }
} finally { Remove-Item -Recurse -Force $tmp }

# The VM needs the driver folder under the SAME name as on the host.
$sh = "set -e; sudo rm -rf /usr/lib/wsl; sudo mkdir -p /usr/lib/wsl/lib /usr/lib/wsl/drivers/$folder; " +
    "sudo tar xf /tmp/driver.tar --no-same-owner -C /usr/lib/wsl/drivers/$folder; " +
    "sudo tar xf /tmp/lib.tar --no-same-owner -C /usr/lib/wsl/lib; rm /tmp/driver.tar /tmp/lib.tar; " +
    "sudo chown -R root:root /usr/lib/wsl; sudo chmod -R u=rwX,go=rX /usr/lib/wsl; " +
    "sudo chmod 755 /usr/lib/wsl/lib/nvidia-smi /usr/lib/wsl/drivers/$folder/nvidia-smi; " +
    "echo /usr/lib/wsl/lib | sudo tee /etc/ld.so.conf.d/ld.wsl.conf >/dev/null; sudo ldconfig 2>/dev/null; " +
    "echo copied driver $folder"
& "$sys\OpenSSH\ssh.exe" -F $SshConfig lx $sh
if ($LASTEXITCODE) { throw 'the files could not be put in place' }
