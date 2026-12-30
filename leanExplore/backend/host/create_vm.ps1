# On the Windows host: create and start the VM. It changes no other VM and refuses to reuse a name
# or a folder. Run as an account that may manage Hyper-V.
#   .\create_vm.ps1 -BaseImage D:\images\ubuntu-24.04.vhdx [-Name leanexplore] [-Root C:\Hyper-V]
param(
    [Parameter(Mandatory)][string]$BaseImage,
    [ValidatePattern('^[A-Za-z0-9-]+$')][string]$Name = 'leanexplore',
    [string]$Root = 'C:\Hyper-V',
    [string]$Switch = 'Default Switch',
    [uint64]$Memory = 10GB,
    [int]$Processors = 8
)
$ErrorActionPreference = 'Stop'
$dir = Join-Path $Root $Name
if (Test-Path $dir) { throw "$dir exists" }
if (Get-VM | Where-Object Name -eq $Name) { throw "a VM named $Name exists" }
# By vendor id: on a machine with two cards, Hyper-V would otherwise pick one itself.
$gpu = @(Get-VMHostPartitionableGpu | Where-Object Name -match 'VEN_10DE')
if ($gpu.Count -ne 1) { throw "Hyper-V can share $($gpu.Count) NVIDIA cards; this script needs exactly one" }
& python -c 'import pycdlib'
if ($LASTEXITCODE) { throw 'python needs pycdlib: pip install pycdlib' }
New-Item -ItemType Directory "$dir\disks", "$dir\seed", "$dir\ssh" | Out-Null

# A key for this VM only. ssh refuses a key file that other accounts can read.
& "$env:WINDIR\System32\OpenSSH\ssh-keygen.exe" -q -t ed25519 -N '""' -C "$Name-vm" -f "$dir\ssh\id_ed25519"
if ($LASTEXITCODE) { throw 'ssh-keygen failed' }
& icacls "$dir\ssh\id_ed25519" /inheritance:r /grant:r "$env:USERDOMAIN\${env:USERNAME}:F" | Out-Null
if ($LASTEXITCODE) { throw 'icacls failed' }
$pub = (Get-Content "$dir\ssh\id_ed25519.pub").Trim()
$fwd = $dir -replace '\\', '/'
$suffix = if ($Switch -eq 'Default Switch') { '.mshome.net' } else { '' }
[IO.File]::WriteAllText("$dir\ssh\config", @"
Host lx
  HostName $Name$suffix
  User lx
  IdentityFile "$fwd/ssh/id_ed25519"
  IdentitiesOnly yes
  UserKnownHostsFile "$fwd/ssh/known_hosts"
  StrictHostKeyChecking accept-new
  ConnectTimeout 5
  BatchMode yes
"@)

# First-boot settings: one user, key login only.
[IO.File]::WriteAllText("$dir\seed\user-data", @"
#cloud-config
hostname: $Name
users:
  - name: lx
    shell: /bin/bash
    sudo: "ALL=(ALL) NOPASSWD:ALL"
    lock_passwd: true
    ssh_authorized_keys:
      - $pub
ssh_pwauth: false
package_update: true
packages: [git, curl, ca-certificates, build-essential, dkms, docker.io, linux-cloud-tools-virtual]
growpart: {mode: auto, devices: ['/']}
runcmd:
  - [usermod, -aG, docker, lx]
"@)
[IO.File]::WriteAllText("$dir\seed\meta-data", "instance-id: $Name-001`nlocal-hostname: $Name`n")
& python "$PSScriptRoot\make_seed.py" "$dir\seed" "$dir\seed\seed.iso"
if ($LASTEXITCODE) { throw 'the seed disk could not be written' }

$disk = "$dir\disks\$Name.vhdx"
Convert-VHD -Path $BaseImage -DestinationPath $disk -VHDType Dynamic
Resize-VHD $disk -SizeBytes 60GB
New-VM -Name $Name -Generation 2 -MemoryStartupBytes $Memory -VHDPath $disk -Path $Root -SwitchName $Switch | Out-Null
# Checkpoints are off because a GPU share is attached. The front door acts only on a VM whose Notes
# contain 'leanexplore-backend'.
Set-VM -Name $Name -ProcessorCount $Processors -StaticMemory -CheckpointType Disabled `
    -AutomaticStopAction ShutDown -AutomaticStartAction Nothing -GuestControlledCacheTypes $true `
    -LowMemoryMappedIoSpace 1GB -HighMemoryMappedIoSpace 32GB `
    -Notes 'leanexplore-backend: search service of mcp-mayhem leanExplore. Its front door starts and stops it.'
Set-VMFirmware -VMName $Name -EnableSecureBoot Off      # the driver built in the VM is not signed
Add-VMDvdDrive -VMName $Name -Path "$dir\seed\seed.iso"
Set-VMFirmware -VMName $Name -FirstBootDevice (Get-VMHardDiskDrive -VMName $Name)
Add-VMGpuPartitionAdapter -VMName $Name -InstancePath $gpu[0].Name
Start-VM $Name
"$Name is starting. Log in with: ssh -F `"$dir\ssh\config`" lx"
