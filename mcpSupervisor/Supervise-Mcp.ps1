<#
  Supervise-Mcp.ps1 - the watchdog loop.

  Run continuously by the MCP-Supervisor scheduled task (at logon, as the
  logged-on user). Every pollSeconds it repairs each server in the manifest:
  adopts the healthy, restarts the dead. One bad server never kills the loop.

  Manual use:  powershell -NoProfile -ExecutionPolicy Bypass -File Supervise-Mcp.ps1
  Stop with Ctrl+C (interactive) or by stopping the scheduled task.
#>
param(
  [switch]$Once   # run a single repair pass over all servers, then exit (for testing)
)

$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSScriptRoot 'McpSupervisor.psm1') -Force

$LockFile = Join-Path $PSScriptRoot 'logs\supervisor.lock'

function Test-AnotherInstance {
  if (-not (Test-Path $LockFile)) { return $false }
  try {
    $otherPid = [int](Get-Content -Raw -Path $LockFile).Trim()
  } catch { return $false }
  if ($otherPid -eq $PID) { return $false }
  $p = Get-Process -Id $otherPid -ErrorAction SilentlyContinue
  if ($p -and $p.ProcessName -match 'powershell|pwsh') { return $true }
  return $false
}

function Repair-AllOnce {
  $manifest = Get-McpManifest
  foreach ($server in $manifest.servers) {
    try {
      Repair-McpServer -Server $server | Out-Null
    } catch {
      Write-McpLog -Level 'ERROR' -Message "$($server.name): repair threw - $($_.Exception.Message)"
    }
  }
}

# ---- one-shot mode -------------------------------------------------------
if ($Once) {
  Write-McpLog 'single repair pass (-Once)'
  Repair-AllOnce
  return
}

# ---- persistent loop -----------------------------------------------------
if (Test-AnotherInstance) {
  Write-McpLog -Level 'WARN' -Message "another supervisor instance is already running (pid in lock) - exiting."
  return
}
if (-not (Test-Path (Split-Path $LockFile))) {
  New-Item -ItemType Directory -Path (Split-Path $LockFile) -Force | Out-Null
}
Set-Content -Path $LockFile -Value $PID

$manifest = Get-McpManifest
$poll = if ($manifest.PSObject.Properties.Name -contains 'pollSeconds') { [int]$manifest.pollSeconds } else { 30 }
# Consecutive SLOW HTTP answers (still listening) before the loop restarts a server. A dead
# process still restarts on the first poll. See Get-McpRepairAction for the 2026-10-04 measurement.
$httpMisses = if ($manifest.PSObject.Properties.Name -contains 'httpMissesBeforeRestart') { [int]$manifest.httpMissesBeforeRestart } else { 3 }
$fails = @{}          # server name -> consecutive failed repairs
$lastState = @{}      # server name -> last Health, for change-only logging
$heartbeatEvery = 20  # ticks between "all healthy" heartbeat lines
$tick = 0

# ⚠ THE RUN-DATA BACKUP. 30 minutes rather than the poll interval, on purpose: the
# poll exists to catch a dead server within seconds, while committing an append-only
# stream every 30s would produce ~2900 commits a day and make `git log` useless --
# which is precisely what verdictLedger.md §7 warned about when it argued the stream
# should live in no repo at all. Config, not a constant, like every other threshold.
$backupMins = if ($manifest.PSObject.Properties.Name -contains 'backupMinutes') { [int]$manifest.backupMinutes } else { 30 }
$backupRepo = if ($manifest.PSObject.Properties.Name -contains 'backupRepo') { Resolve-McpToken $manifest.backupRepo } else { Join-Path $PSScriptRoot '..\.mcp-local' }
$backupEvery = [Math]::Max(1, [int][Math]::Round(($backupMins * 60) / $poll))
# ⭐ MORE REPOS ON THE SAME SCHEDULE, added 2026-12-15 after a restore drill found Claude's memory and
# config had no copy anywhere. Each is committed and pushed like the run-data repo, but WITHOUT the
# manifest: server exports belong to the run-data repo only. Each gets its own last-backup.json, so a
# failing one is reported on its own rather than hidden behind a green run-data backup.
$extraBackupRepos = @()
if ($manifest.PSObject.Properties.Name -contains 'extraBackupRepos') {
  $extraBackupRepos = @($manifest.extraBackupRepos | ForEach-Object { Resolve-McpToken ([string]$_) })
}
$lastBackupTick = 0

Write-McpLog "supervisor starting (pid $PID, poll ${poll}s, $($manifest.servers.Count) servers, backup every ${backupMins}m -> $backupRepo$(if ($extraBackupRepos) { ' + ' + ($extraBackupRepos -join ', ') }))"

try {
  while ($true) {
    $tick++
    $allHealthy = $true
    foreach ($server in $manifest.servers) {
      $name = $server.name
      try {
        $h = Repair-McpServer -Server $server -MissesBeforeRestart $httpMisses
        if (-not $lastState.ContainsKey($name)) { $lastState[$name] = '' }
        if ($h.Health -ne $lastState[$name]) {
          Write-McpLog "$name -> $($h.Health)"
          $lastState[$name] = $h.Health
        }
        if ($h.Health -eq 'Healthy') {
          $fails[$name] = 0
        } elseif ($h.Health -eq 'Slow') {
          # NOT a failed repair - no repair was attempted. Counting it would trip the
          # 3-strike backoff below and stall the loop for every server.
          $allHealthy = $false
        } else {
          $allHealthy = $false
          if (-not $fails.ContainsKey($name)) { $fails[$name] = 0 }
          $fails[$name]++
          if ($fails[$name] -ge 3) {
            $backoff = [Math]::Min(300, 30 * $fails[$name])
            Write-McpLog -Level 'WARN' -Message "${name}: $($fails[$name]) consecutive failed repairs - backing off ${backoff}s."
            Start-Sleep -Seconds $backoff
          }
        }
      } catch {
        $allHealthy = $false
        Write-McpLog -Level 'ERROR' -Message "${name}: loop error - $($_.Exception.Message)"
      }
    }
    if ($allHealthy -and ($tick % $heartbeatEvery -eq 0)) {
      Write-McpLog "heartbeat: all $($manifest.servers.Count) servers healthy"
    }

    # Side jobs (verdictLedger's JSON mirror): their own processes, outside every server's
    # write path. Invoke-McpSideJobs never throws, for the same reason the backup must not.
    Invoke-McpSideJobs -Manifest $manifest -Tick $tick

    # ⚠ Backup LAST, and never inside the per-server try: a git failure must not be
    # mistaken for a server fault. Invoke-McpBackup is written never to throw, so the
    # poll loop -- the reason this process exists -- cannot be killed by a backup.
    if (($tick - $lastBackupTick) -ge $backupEvery) {
      $lastBackupTick = $tick
      $null = Invoke-McpBackup -RepoPath $backupRepo -Reason "supervisor tick $tick" -Manifest $manifest
      foreach ($extra in $extraBackupRepos) {
        $null = Invoke-McpBackup -RepoPath $extra -Reason "supervisor tick $tick" -NoStreams
      }
    }
    Start-Sleep -Seconds $poll
  }
} finally {
  if (Test-Path $LockFile) {
    $owner = (Get-Content -Raw -Path $LockFile -ErrorAction SilentlyContinue).Trim()
    if ($owner -eq "$PID") { Remove-Item -Path $LockFile -ErrorAction SilentlyContinue }
  }
  Write-McpLog "supervisor exiting (pid $PID)"
}
