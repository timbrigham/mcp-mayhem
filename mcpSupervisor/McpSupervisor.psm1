<#
  McpSupervisor.psm1 - shared logic for the unified local MCP-server supervisor.

  Consumed by Supervise-Mcp.ps1 (the watchdog loop) and mcp.ps1 (the CLI).
  Layered health check (port -> required child process -> HTTP), detached hidden
  launch with per-server logs, adopt-if-already-healthy.

  Windows PowerShell 5.1 compatible (no ternary / ?? / ?. operators).
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$script:McpRoot     = $PSScriptRoot
$script:ManifestPath = Join-Path $PSScriptRoot 'mcp-servers.json'
$script:LogDir      = Join-Path $PSScriptRoot 'logs'
# MCP_SUPERVISOR_LOGDIR: tests only. Measured 2026-12-04: the backup tests' deliberate failures
# ("export before backup failed - NOTHING committed") landed in the REAL supervisor.log as ERROR
# lines indistinguishable from production failures. tests/conftest.py sets this for every test.
if ($env:MCP_SUPERVISOR_LOGDIR) { $script:LogDir = $env:MCP_SUPERVISOR_LOGDIR }
$script:SupervisorLog = Join-Path $script:LogDir 'supervisor.log'

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
function Write-McpLog {
  param(
    [Parameter(Mandatory)][string]$Message,
    [string]$Level = 'INFO'
  )
  if (-not (Test-Path $script:LogDir)) {
    New-Item -ItemType Directory -Path $script:LogDir -Force | Out-Null
  }
  $line = '{0}  {1,-5}  {2}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Level, $Message
  # The maintenance process and mcp.ps1 write this file too, and Add-Content throws while another
  # writer holds it. A log line must never stop the poll loop, so retry, then settle for the host.
  for ($i = 0; $i -lt 20; $i++) {
    try { Add-Content -Path $script:SupervisorLog -Value $line -ErrorAction Stop; break }
    catch { Start-Sleep -Milliseconds 25 }
  }
  Write-Host $line
}

# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------
function Get-McpManifest {
  if (-not (Test-Path $script:ManifestPath)) {
    # The manifest is machine-specific and deliberately untracked, so a fresh
    # clone always lands here first. Name the fix rather than just the problem.
    $sample = Join-Path $script:McpRoot 'mcp-servers.sample.json'
    if (Test-Path $sample) {
      throw ("Manifest not found: {0}`n`n" -f $script:ManifestPath) +
            ("It is machine-specific and deliberately untracked. Create it with:`n" ) +
            ("  Copy-Item '{0}' '{1}'`n`n" -f $sample, $script:ManifestPath) +
            ("then edit it for this machine (exe paths, working dirs, ports, which servers to run).")
    }
    throw "Manifest not found: $script:ManifestPath"
  }
  return Get-Content -Raw -Path $script:ManifestPath | ConvertFrom-Json
}

# Expand the ${McpRoot} token (this folder) in a manifest string value and
# normalize the result. This is what lets a manifest point at sibling projects
# relatively, so the shipped sample works from a fresh clone no matter where the
# repo lives. Values without the token pass through untouched.
function Resolve-McpToken {
  param([string]$Value)
  if ([string]::IsNullOrEmpty($Value)) { return $Value }
  if ($Value -notlike '*${McpRoot}*') { return $Value }
  $expanded = $Value.Replace('${McpRoot}', $script:McpRoot)
  # Collapse '..' segments so Start-Process and PYTHONPATH get a clean path.
  try { return [System.IO.Path]::GetFullPath($expanded) } catch { return $expanded }
}

function Get-McpServer {
  param([Parameter(Mandatory)][string]$Name)
  $m = Get-McpManifest
  $s = $m.servers | Where-Object { $_.name -eq $Name }
  if (-not $s) { throw "No server named '$Name' in manifest." }
  return $s
}

# ---------------------------------------------------------------------------
# Process discovery
# ---------------------------------------------------------------------------

# The PID that owns the listening socket on $Port (or $null).
function Get-McpListenerPid {
  param([Parameter(Mandatory)][int]$Port)
  $conn = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue |
          Select-Object -First 1
  if ($conn) { return [int]$conn.OwningProcess }
  return $null
}

# Live node.exe (or other) children of a given parent PID.
function Get-McpChildProcess {
  param(
    [Parameter(Mandatory)][int]$ParentPid,
    [Parameter(Mandatory)][string]$ChildName
  )
  return Get-CimInstance Win32_Process `
    -Filter "Name='$ChildName' AND ParentProcessId=$ParentPid" -ErrorAction SilentlyContinue
}

# Processes matching a server's identity by command-line (fallback to port owner).
function Get-McpServerProcess {
  param([Parameter(Mandatory)]$Server)
  $id = $Server.identity
  $procs = Get-CimInstance Win32_Process -Filter "Name LIKE '$($id.processName -replace '\*','%')'" `
             -ErrorAction SilentlyContinue |
           Where-Object { $_.CommandLine -and $_.CommandLine -like "*$($id.cmdlineMatch)*" }
  return $procs
}

# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

# Probe the HTTP endpoint. Any HTTP status (incl. 4xx/406) => responding=$true.
# Only a connection-level failure / timeout => $false.
function Test-McpHttp {
  param([Parameter(Mandatory)]$Server)
  $url = "http://$($Server.host):$($Server.port)$($Server.healthPath)"
  try {
    Invoke-WebRequest -Uri $url -Method Get -TimeoutSec 5 -UseBasicParsing -ErrorAction Stop | Out-Null
    return $true
  } catch {
    # A returned HTTP status (4xx/5xx) still proves the app is alive and responding.
    if ($_.Exception.Response) { return $true }
    return $false
  }
}

# Returns a status object: Health = Healthy | ChildDead | Down, plus diagnostics.
function Get-McpHealth {
  param([Parameter(Mandatory)]$Server)

  $listenerPid = Get-McpListenerPid -Port $Server.port
  $result = [PSCustomObject]@{
    Name       = $Server.name
    Port       = $Server.port
    Listening  = [bool]$listenerPid
    Pid        = $listenerPid
    ChildOk    = $true
    HttpOk     = $false
    Health     = 'Down'
  }

  if (-not $listenerPid) { return $result }

  # proxyWithChild: the wrapper can hold the port while its stdio backend is dead.
  if ($Server.kind -eq 'proxyWithChild') {
    $childName = $Server.identity.requireChildProcess
    $child = Get-McpChildProcess -ParentPid $listenerPid -ChildName $childName
    if (-not $child) {
      $result.ChildOk = $false
      $result.Health  = 'ChildDead'
      return $result
    }
  }

  $sw = [Diagnostics.Stopwatch]::StartNew()
  $result.HttpOk = Test-McpHttp -Server $Server
  $sw.Stop()
  $result | Add-Member -NotePropertyName HttpMs -NotePropertyValue ([int]$sw.ElapsedMilliseconds)
  if ($result.HttpOk) { $result.Health = 'Healthy' } else { $result.Health = 'Down' }
  return $result
}

# ---------------------------------------------------------------------------
# The restart decision, kept PURE so it can be tested without starting or
# killing anything. Returns 'ok' | 'grace' | 'restart'.
#
# !! BUSY IS NOT DEAD. Measured 2026-10-04: verdictLedger was restarted TEN
# times in one day (1-4 on any earlier day), three inside one consumer run,
# never because it crashed - its stderr held no traceback. Each was ONE missed
# GET (5 s timeout) while ~17 parallel clients kept it busy, and each restart
# killed every in-flight call and threw away its in-memory cache, making the
# next cold start slower still. Tim, same day: require 3 misses.
#
# !! ONLY A SLOW ANSWER GETS GRACE. A server with NOTHING LISTENING (process
# gone) or a dead proxy child is dead, and restarts at once as before.
# ---------------------------------------------------------------------------
function Get-McpRepairAction {
  param(
    [Parameter(Mandatory)]$Health,
    [int]$Misses = 0,
    [int]$Threshold = 1
  )
  if ($Health.Health -eq 'Healthy') { return 'ok' }
  $slowNotDead = ($Health.Health -eq 'Down') -and $Health.Listening -and (-not $Health.HttpOk)
  if ($slowNotDead -and (($Misses + 1) -lt $Threshold)) { return 'grace' }
  return 'restart'
}

$script:McpHttpMisses = @{}

# ---------------------------------------------------------------------------
# Stop / Start
# ---------------------------------------------------------------------------

function Stop-McpServer {
  param([Parameter(Mandatory)]$Server)

  $listenerPid = Get-McpListenerPid -Port $Server.port

  # For proxyWithChild, kill the backend children first so the wrapper can't
  # linger holding the port.
  if ($Server.kind -eq 'proxyWithChild' -and $listenerPid) {
    Get-McpChildProcess -ParentPid $listenerPid -ChildName $Server.identity.requireChildProcess |
      ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
      }
  }

  # Kill the listener itself, plus any identity-matching stragglers not bound to
  # the port (stale launches that never finished binding).
  $targets = @()
  if ($listenerPid) { $targets += $listenerPid }
  $targets += (Get-McpServerProcess -Server $Server | ForEach-Object { $_.ProcessId })
  $targets | Sort-Object -Unique | ForEach-Object {
    Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue
  }
}

# Ensure the env vars this server needs are present in the supervisor's own
# environment (which, run as the logged-on user, inherits user-scope creds).
function Test-McpRequiredEnv {
  param([Parameter(Mandatory)]$Server)
  $missing = @()
  foreach ($name in @($Server.requiredEnv)) {
    if ([string]::IsNullOrEmpty([Environment]::GetEnvironmentVariable($name))) {
      $missing += $name
    }
  }
  return $missing
}

function Resolve-McpExe {
  param([Parameter(Mandatory)]$Server)
  $exe = Resolve-McpToken ([string]$Server.start.exe)
  if (Test-Path $exe) { return $exe }
  # A bare command name (python/node) is resolved via PATH by Start-Process.
  if ($exe -notmatch '[\\/]') { return $exe }
  if ($Server.start.PSObject.Properties.Name -contains 'exeFallback') {
    return (Resolve-McpToken ([string]$Server.start.exeFallback))
  }
  throw "Executable not found for '$($Server.name)': $exe"
}

function Start-McpServer {
  param([Parameter(Mandatory)]$Server)

  $missing = @(Test-McpRequiredEnv -Server $Server)
  if ($missing.Count -gt 0) {
    Write-McpLog -Level 'ERROR' -Message "$($Server.name): missing required env [$($missing -join ', ')] - refusing to start (run as the logged-on user with user-scope vars set)."
    return $false
  }

  if (-not (Test-Path $script:LogDir)) {
    New-Item -ItemType Directory -Path $script:LogDir -Force | Out-Null
  }
  $out = Join-Path $script:LogDir "$($Server.name).out.log"
  $err = Join-Path $script:LogDir "$($Server.name).err.log"
  $exe = Resolve-McpExe -Server $Server

  # Apply per-server env just for this launch, then restore, so server-specific
  # vars (TRANSPORT, SJV_PORT, ...) never leak between servers in the long-lived
  # supervisor process.
  $saved = @{}
  $envObj = $Server.start.env
  if ($envObj) {
    foreach ($p in $envObj.PSObject.Properties) {
      $saved[$p.Name] = [Environment]::GetEnvironmentVariable($p.Name)  # may be $null
      Set-Item -Path "Env:$($p.Name)" -Value (Resolve-McpToken ([string]$p.Value))
    }
  }

  try {
    $args = @($Server.start.args | ForEach-Object { Resolve-McpToken ([string]$_) })
    $startArgs = @{
      FilePath               = $exe
      WorkingDirectory       = (Resolve-McpToken ([string]$Server.start.workingDir))
      WindowStyle            = 'Hidden'
      RedirectStandardOutput = $out
      RedirectStandardError  = $err
      PassThru               = $true
    }
    if ($args.Count -gt 0) { $startArgs['ArgumentList'] = $args }
    $proc = Start-Process @startArgs
    Write-McpLog "$($Server.name): launched pid $($proc.Id) ($exe $($args -join ' '))"
  } finally {
    foreach ($k in $saved.Keys) {
      if ($null -eq $saved[$k]) {
        Remove-Item -Path "Env:$k" -ErrorAction SilentlyContinue
      } else {
        Set-Item -Path "Env:$k" -Value $saved[$k]
      }
    }
  }
  return $true
}

# ---------------------------------------------------------------------------
# Repair - the unit of work the loop and the CLI both call.
# Adopts an already-healthy server; otherwise stop -> start -> re-probe.
# Returns the post-action health object.
# ---------------------------------------------------------------------------
function Repair-McpServer {
  param(
    [Parameter(Mandatory)]$Server,
    [int]$SettleSeconds = 6,
    # 1 = restart on the first miss (the CLI and the startup sweep: a human or a cold
    # start means it). The poll loop passes the manifest's httpMissesBeforeRestart.
    [int]$MissesBeforeRestart = 1
  )
  $name = $Server.name
  $h = Get-McpHealth -Server $Server
  $misses = 0
  if ($script:McpHttpMisses.ContainsKey($name)) { $misses = $script:McpHttpMisses[$name] }
  $action = Get-McpRepairAction -Health $h -Misses $misses -Threshold $MissesBeforeRestart
  if ($action -eq 'ok') {
    if ($misses -gt 0) {
      Write-McpLog "${name}: answered again after $misses slow probe(s) - no restart was needed."
    }
    $script:McpHttpMisses[$name] = 0
    return $h
  }
  if ($action -eq 'grace') {
    $script:McpHttpMisses[$name] = $misses + 1
    Write-McpLog -Level 'WARN' -Message ("${name}: HTTP probe miss $($misses + 1)/$MissesBeforeRestart " +
      "after $($h.HttpMs) ms, pid $($h.Pid) still listening - NOT restarting yet: busy is not dead.")
    $h.Health = 'Slow'
    return $h
  }
  $script:McpHttpMisses[$name] = 0

  Write-McpLog -Level 'WARN' -Message "$($Server.name): $($h.Health) - restarting."
  Stop-McpServer -Server $Server
  Start-Sleep -Seconds 2
  $started = Start-McpServer -Server $Server
  if (-not $started) { return (Get-McpHealth -Server $Server) }

  Start-Sleep -Seconds $SettleSeconds
  $h2 = Get-McpHealth -Server $Server
  if ($h2.Health -eq 'Healthy') {
    Write-McpLog "$($Server.name): recovered (pid $($h2.Pid))."
  } else {
    Write-McpLog -Level 'ERROR' -Message "$($Server.name): still $($h2.Health) after restart."
  }
  return $h2
}

function Test-McpStreamIntact {
  <#
    .SYNOPSIS
      Does every .jsonl in the backup repo end in a COMPLETE record?

    ⚠⚠ THE SUPERVISOR CANNOT TAKE THE LEDGER'S WRITE LOCK, so it may look at
    records.jsonl in the middle of an append. A record can exceed 46 KB (452 subjects)
    and a write that large is not atomic on Windows, so a commit taken at the wrong
    instant would capture a TORN LINE.

    That is worse than skipping a round: the backup would look successful, and the
    corruption would only surface on the restore, which is the one moment nobody can
    afford a surprise. Appends only ever land at the end, so the last line is the only
    place a tear can be — check it, and if it does not parse, do nothing and try again
    in 30 minutes. The stream is append-only, so a skipped round loses nothing.
  #>
  param([Parameter(Mandatory)][string]$RepoPath)
  foreach ($f in Get-ChildItem -Path $RepoPath -Filter '*.jsonl' -Recurse -File) {
    $last = Get-Content -Path $f.FullName -Tail 1 -ErrorAction SilentlyContinue
    if ([string]::IsNullOrWhiteSpace($last)) { continue }
    try { $null = $last | ConvertFrom-Json -ErrorAction Stop }
    catch { return [pscustomobject]@{ Ok = $false; File = $f.Name } }
  }
  return [pscustomobject]@{ Ok = $true; File = $null }
}

function Split-McpLargeStream {
  <#
    .SYNOPSIS
      Write every oversized .jsonl in the backup repo as ordered PARTS, and untrack the original.

    ⛔⛔ WHY THIS EXISTS. Measured 2026-09-15: the offsite backup stopped reaching GitHub at 13:39Z
    and could never recover by retrying. `verdictLedger/records.jsonl` crossed GitHub's hard
    100 MB per-file limit between two ticks:

        c0c7417  13:08Z  104,544,197 bytes   pushed
        31e04a7  13:39Z  105,528,594 bytes   REFUSED, and every tick after it (limit 104,857,600)

    A dry-run push kept succeeding, because a dry run never sends the file.

    ⭐ PARTS, NOT LFS (Tim, 2026-09-15). LFS stores a whole new copy on every change, about 105 MB
    per tick, roughly 5 GB a day. The stream is APPEND-ONLY, so a part that is full never changes
    again: git stores it once, and only the last part moves per tick. The LIVE file the ledger
    writes is never touched; only the backup's representation of it changes.

    Parts are cut at LINE boundaries, so each is valid JSONL on its own, and only COMPLETE lines are
    taken: a tail still being written is left for the next tick, as Test-McpStreamIntact already
    does. Cut points are deterministic over growth, because the bytes before any cut never change.

    RESTORE: concatenate the parts in order (Join-McpStreamParts) and check the SHA-256 against
    `manifest.json`. A restore that is not checked is not a restore.

    ⚠ A single record larger than the GitHub limit cannot be backed up by any split. That THROWS,
    so Invoke-McpBackup records a loud error rather than committing a backup that cannot push.
  #>
  param(
    [Parameter(Mandatory)][string]$RepoPath,
    [long]$ThresholdBytes = 50MB,
    [long]$PartBytes = 50MB
  )
  $limit = 100MB
  $sha = [System.Security.Cryptography.SHA256]::Create()
  $hex = { param($b, $o, $n) ([BitConverter]::ToString($sha.ComputeHash($b, $o, $n))).Replace('-', '').ToLower() }
  $root = (Resolve-Path $RepoPath).Path.TrimEnd('\')
  $split = @()
  $candidates = Get-ChildItem -Path $root -Filter '*.jsonl' -Recurse -File |
    Where-Object { $_.FullName -notmatch '\.parts\\' -and $_.Length -ge $ThresholdBytes }
  foreach ($f in $candidates) {
    $rel = $f.FullName.Substring($root.Length + 1).Replace('\', '/')
    # FileShare.ReadWrite: the ledger may hold the file open for append.
    $fs = [System.IO.File]::Open($f.FullName, 'Open', 'Read', 'ReadWrite')
    try {
      $bytes = New-Object byte[] $fs.Length
      $read = 0
      while ($read -lt $bytes.Length) {
        $n = $fs.Read($bytes, $read, $bytes.Length - $read)
        if ($n -le 0) { break }
        $read += $n
      }
    } finally { $fs.Dispose() }
    if ($read -le 0) { continue }
    $end = [Array]::LastIndexOf($bytes, [byte]10, $read - 1) + 1   # complete lines only
    if ($end -le 0) { continue }

    $parts = @()
    $start = 0
    while ($start -lt $end) {
      $cut = $start
      while ($cut -lt $end) {
        $nl = [Array]::IndexOf($bytes, [byte]10, $cut, $end - $cut)
        # ⚠ Cannot happen while $end sits just past a newline, but a -1 here would reset $cut
        # to 0 and loop for ever inside the supervisor. Measured: a test that broke $end did hang.
        if ($nl -lt 0) { throw "internal: no newline between offsets $cut and $end in $rel" }
        $next = $nl + 1
        if (($next - $start) -gt $PartBytes -and $cut -gt $start) { break }
        $cut = $next
      }
      $len = $cut - $start
      if ($len -ge $limit) {
        throw "$rel has a single record of $len bytes at offset $start, over GitHub's per-file limit; no split can back it up"
      }
      $parts += [pscustomobject]@{ start = $start; bytes = $len; sha256 = (& $hex $bytes $start $len) }
      $start = $cut
    }

    $dir = Join-Path $f.DirectoryName ($f.Name + '.parts')
    $null = New-Item -ItemType Directory -Force -Path $dir
    $entries = @()
    for ($k = 0; $k -lt $parts.Count; $k++) {
      $name = 'part-{0:D4}.jsonl' -f ($k + 1)
      $path = Join-Path $dir $name
      $pt = $parts[$k]
      $same = $false
      if ((Test-Path $path) -and (Get-Item $path).Length -eq $pt.bytes) {
        $existing = [System.IO.File]::ReadAllBytes($path)
        $same = ((& $hex $existing 0 $existing.Length) -eq $pt.sha256)
      }
      if (-not $same) {
        $out = [System.IO.File]::Open($path, 'Create', 'Write', 'None')
        try { $out.Write($bytes, $pt.start, $pt.bytes) } finally { $out.Dispose() }
      }
      $entries += [pscustomobject]@{ name = $name; bytes = $pt.bytes; sha256 = $pt.sha256 }
    }
    # A part beyond the current count can only mean the source SHRANK, which an append-only
    # stream never does. Remove it so the manifest and the directory cannot disagree, and log it.
    $names = @($entries | ForEach-Object { $_.name })
    Get-ChildItem -Path $dir -Filter 'part-*.jsonl' -File |
      Where-Object { $names -notcontains $_.Name } |
      ForEach-Object {
        Write-McpLog -Level 'WARN' -Message "backup: $rel shrank; removing stale $($_.Name)"
        Remove-Item -LiteralPath $_.FullName -Force
      }

    # ⚠ DETERMINISTIC: no timestamp, or every tick would change the manifest and commit.
    $manifest = [ordered]@{
      source = $rel; bytes = $end; sha256 = (& $hex $bytes 0 $end)
      part_bytes = $PartBytes; parts = $entries
      restore = 'concatenate parts in order; the SHA-256 of the result must equal sha256'
    }
    $mjson = ($manifest | ConvertTo-Json -Depth 5)
    [System.IO.File]::WriteAllText((Join-Path $dir 'manifest.json'), $mjson + "`n", (New-Object System.Text.UTF8Encoding $false))

    # The original must never be committed again: ignore it, and untrack it if it was tracked.
    $ignore = Join-Path $root '.gitignore'
    $line = "/$rel"
    $have = if (Test-Path $ignore) { @(Get-Content -Path $ignore) } else { @() }
    if ($have -notcontains $line) {
      $add = "# over GitHub's 100 MB file limit; backed up as $rel.parts/ (Split-McpLargeStream)`n$line`n"
      # ⚠ If the file does not end in a newline, the comment would be glued onto its last pattern
      # and silently change what that line ignores.
      if ((Test-Path $ignore) -and (Get-Item $ignore).Length -gt 0) {
        $tail = [System.IO.File]::ReadAllBytes($ignore)
        if ($tail[$tail.Length - 1] -ne 10) { $add = "`n" + $add }
      }
      [System.IO.File]::AppendAllText($ignore, $add, (New-Object System.Text.UTF8Encoding $false))
    }
    if (Test-Path (Join-Path $root '.git')) {
      $null = git -C $root rm --cached -q --ignore-unmatch -- $rel
    }
    $split += [pscustomobject]@{ Source = $rel; Bytes = $end; Parts = $entries.Count }
  }
  $sha.Dispose()
  return $split
}

function Join-McpStreamParts {
  <#
    .SYNOPSIS
      Rebuild a split stream from its parts, VERIFIED against the manifest. Throws on any mismatch.
  #>
  param(
    [Parameter(Mandatory)][string]$PartsDir,
    [Parameter(Mandatory)][string]$Destination
  )
  $m = Get-Content -Raw -Path (Join-Path $PartsDir 'manifest.json') | ConvertFrom-Json
  $out = [System.IO.File]::Open($Destination, 'Create', 'Write', 'None')
  $sha = [System.Security.Cryptography.SHA256]::Create()
  try {
    foreach ($pt in $m.parts) {
      $b = [System.IO.File]::ReadAllBytes((Join-Path $PartsDir $pt.name))
      if ($b.Length -ne $pt.bytes) { throw "$($pt.name): $($b.Length) bytes, manifest says $($pt.bytes)" }
      $out.Write($b, 0, $b.Length)
      $null = $sha.TransformBlock($b, 0, $b.Length, $null, 0)
    }
    $null = $sha.TransformFinalBlock((New-Object byte[] 0), 0, 0)
    $got = ([BitConverter]::ToString($sha.Hash)).Replace('-', '').ToLower()
  } finally { $out.Dispose(); $sha.Dispose() }
  if ($got -ne $m.sha256) { throw "rebuilt $($m.source) hashes $got, manifest says $($m.sha256)" }
  return [pscustomobject]@{ Source = $m.source; Bytes = $m.bytes; Sha256 = $got }
}

function Invoke-McpServerJob {
  <#
    .SYNOPSIS
      Run one of a server's declared jobs (`backupExport`, `sideJob`) as its own process.

    ⭐ 2026-12-04: verdictLedger's truth moved into a SQLite database, and what the backup carries
    is its JSONL EXPORT. The export must run before every backup, with the SERVER'S OWN exe,
    working directory and env (so it reads the same ZPLEDGER_DATA the server writes), and it
    prints JSON with `sha256` and `dest`. The export itself refuses unless every line rebuilds to
    its stored hash (core/sqlstore.py export_jsonl), so a successful export is a verified one.

    ⭐ `sideJob` (same day, Tim): the JSON mirror is "spun into a separate process" that drops
    the files to the side. The supervisor runs it every `everyTicks` polls; it is never part of
    any server's write path.

    `backupExport` must print `sha256` and `dest`; `sideJob` need not (-NoHashRequired).
    Returns [pscustomobject]@{ Ok; Name; Dest; Sha256; Records; Error }. Never throws.
  #>
  param([Parameter(Mandatory)]$Server, [string]$Spec = 'backupExport', [switch]$NoHashRequired)
  $name = $Server.name
  $res = [pscustomobject]@{ Ok = $false; Name = $name; Dest = $null; Sha256 = $null
                            Records = $null; Error = $null }
  $saved = @{}
  $tmpOut = [IO.Path]::GetTempFileName()
  $tmpErr = [IO.Path]::GetTempFileName()
  try {
    $exe = Resolve-McpExe -Server $Server
    $envObj = $null      # `env` is optional, and strict mode throws on a missing property
    if ($Server.start.PSObject.Properties.Name -contains 'env') { $envObj = $Server.start.env }
    if ($envObj) {
      foreach ($p in $envObj.PSObject.Properties) {
        $saved[$p.Name] = [Environment]::GetEnvironmentVariable($p.Name)
        Set-Item -Path "Env:$($p.Name)" -Value (Resolve-McpToken ([string]$p.Value))
      }
    }
    # ⚠ PS 5.1 Start-Process joins these with spaces and does NOT quote them: an argument
    # containing a space would split. The declared args are module flags, not paths.
    $exportArgs = @($Server.$Spec.args | ForEach-Object { Resolve-McpToken ([string]$_) })
    $proc = Start-Process -FilePath $exe -ArgumentList $exportArgs -NoNewWindow -Wait -PassThru `
      -WorkingDirectory (Resolve-McpToken ([string]$Server.start.workingDir)) `
      -RedirectStandardOutput $tmpOut -RedirectStandardError $tmpErr
    $out = Get-Content -Raw -Path $tmpOut -ErrorAction SilentlyContinue
    $err = Get-Content -Raw -Path $tmpErr -ErrorAction SilentlyContinue
    if ($proc.ExitCode -ne 0) {
      $tail = ("$err $out").Trim()
      if ($tail.Length -gt 400) { $tail = $tail.Substring($tail.Length - 400) }
      $res.Error = "$name $Spec exited $($proc.ExitCode): $tail"
      return $res
    }
    $j = $out.Substring($out.IndexOf('{')) | ConvertFrom-Json
    if ($NoHashRequired) { $res.Ok = $true; $res.Records = $j.records; return $res }
    if (-not $j.sha256 -or -not $j.dest) {
      $res.Error = "$name export printed no sha256/dest"
      return $res
    }
    $res.Dest = [string]$j.dest; $res.Sha256 = [string]$j.sha256; $res.Records = $j.records
    $res.Ok = $true
  } catch {
    $res.Error = "$name export failed: $($_.Exception.Message)"
  } finally {
    foreach ($k in $saved.Keys) {
      if ($null -eq $saved[$k]) { Remove-Item -Path "Env:$k" -ErrorAction SilentlyContinue }
      else { Set-Item -Path "Env:$k" -Value $saved[$k] }
    }
    Remove-Item -Path $tmpOut, $tmpErr -ErrorAction SilentlyContinue
  }
  return $res
}

function Invoke-McpSideJobs {
  <#
    .SYNOPSIS
      Run every server's `sideJob` that is due on this tick. Never throws; failures are logged
      at ERROR every time they happen, because a mirror that has stopped agreeing with its
      database is the exact event it exists to report.
  #>
  param([Parameter(Mandatory)]$Manifest, [Parameter(Mandatory)][int]$Tick)
  foreach ($s in $Manifest.servers) {
    if ($s.PSObject.Properties.Name -notcontains 'sideJob') { continue }
    $every = 1
    if ($s.sideJob.PSObject.Properties.Name -contains 'everyTicks') { $every = [Math]::Max(1, [int]$s.sideJob.everyTicks) }
    if ($Tick % $every -ne 0) { continue }
    $r = Invoke-McpServerJob -Server $s -Spec 'sideJob' -NoHashRequired
    if (-not $r.Ok) { Write-McpLog -Level 'ERROR' -Message "sideJob: $($r.Error)" }
  }
}

function Test-McpSideJobDue {
  # Is any server's `sideJob` due on this tick? The same rule Invoke-McpSideJobs applies.
  param([Parameter(Mandatory)]$Manifest, [Parameter(Mandatory)][int]$Tick)
  foreach ($s in $Manifest.servers) {
    if ($s.PSObject.Properties.Name -notcontains 'sideJob') { continue }
    $every = 1
    if ($s.sideJob.PSObject.Properties.Name -contains 'everyTicks') { $every = [Math]::Max(1, [int]$s.sideJob.everyTicks) }
    if ($Tick % $every -eq 0) { return $true }
  }
  return $false
}

function Invoke-McpMaintenance {
  <#
    .SYNOPSIS
      The side jobs, then the backup. Runs in Maintain-Mcp.ps1's own process, never in the loop.

    One at a time, held by a named mutex that Windows releases if the holder dies. The supervisor
    already starts only one; the mutex covers a supervisor that restarted while its last one was
    still working, where two passes would `git add` in the same repository at once.
    Returns $false if another pass holds it.
  #>
  param([Parameter(Mandatory)]$Manifest, [Parameter(Mandatory)][int]$Tick,
        [switch]$SideJobs, [switch]$Backup)
  $key = ($script:LogDir.ToLower() -replace '[^a-z0-9]', '_')
  $mutex = New-Object System.Threading.Mutex($false, "Local\mcpMaintenance_$key")
  $held = $false
  try {
    try { $held = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $held = $true }
    if (-not $held) {
      Write-McpLog -Level 'WARN' -Message "maintenance: another pass is still running - tick $Tick skipped."
      return $false
    }
    if ($SideJobs) { Invoke-McpSideJobs -Manifest $Manifest -Tick $Tick }
    if ($Backup) {
      $repo = if ($Manifest.PSObject.Properties.Name -contains 'backupRepo') { Resolve-McpToken $Manifest.backupRepo } else { Join-Path $script:McpRoot '..\.mcp-local' }
      $null = Invoke-McpBackup -RepoPath $repo -Reason "supervisor tick $Tick" -Manifest $Manifest
      if ($Manifest.PSObject.Properties.Name -contains 'extraBackupRepos') {
        foreach ($extra in $Manifest.extraBackupRepos) {
          $null = Invoke-McpBackup -RepoPath (Resolve-McpToken ([string]$extra)) -Reason "supervisor tick $Tick" -NoStreams
        }
      }
    }
    return $true
  } finally {
    if ($held) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
  }
}

function New-McpMaintenanceState {
  return @{ Process = $null; Started = $null; Warned = 0; SideJobs = $false; Backup = $false }
}

function Step-McpMaintenance {
  <#
    .SYNOPSIS
      Called once per poll: start due maintenance in its own process, and return AT ONCE.

    MEASURED 2026-12-23: side jobs and the backup ran inside the poll loop with -Wait. On a
    saturated disk one pass took 27 minutes (20:01:37 to 20:29:16 UTC), and for all of it no server
    was health-checked: a crash would have gone unnoticed. Neither may hold up the loop again.

    Work that falls due while a pass is running is remembered and started when it ends. A pass that
    runs long is logged every 10 minutes and never killed: it may be mid-commit or mid-export.
    Never throws.
  #>
  param([Parameter(Mandatory)][hashtable]$State, [Parameter(Mandatory)]$Manifest,
        [Parameter(Mandatory)][int]$Tick, [switch]$BackupDue)
  try {
    if ($BackupDue) { $State.Backup = $true }
    if (Test-McpSideJobDue -Manifest $Manifest -Tick $Tick) { $State.SideJobs = $true }
    if ($State.Process) {
      if (-not $State.Process.HasExited) {
        $mins = [int][Math]::Floor(((Get-Date) - $State.Started).TotalMinutes)
        if ($mins -ge ($State.Warned + 10)) {
          $State.Warned = $mins
          Write-McpLog -Level 'WARN' -Message "maintenance: pid $($State.Process.Id) has been running for $mins minutes; the next pass waits for it."
        }
        return
      }
      if ($State.Process.ExitCode -ne 0) {
        Write-McpLog -Level 'ERROR' -Message "maintenance: pid $($State.Process.Id) exited $($State.Process.ExitCode)."
      }
      $State.Process.Dispose()
      $State.Process = $null
    }
    if (-not ($State.SideJobs -or $State.Backup)) { return }
    $script = Join-Path $script:McpRoot 'Maintain-Mcp.ps1'
    $jobArgs = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$script`" -Tick $Tick"
    if ($State.SideJobs) { $jobArgs += ' -SideJobs' }
    if ($State.Backup) { $jobArgs += ' -Backup' }
    $p = Start-Process -FilePath 'powershell.exe' -ArgumentList $jobArgs -WindowStyle Hidden -PassThru
    $null = $p.Handle      # PS 5.1 only reports ExitCode if the handle was opened while it ran
    $State.Process = $p; $State.Started = Get-Date; $State.Warned = 0
    $State.SideJobs = $false; $State.Backup = $false
  } catch {
    Write-McpLog -Level 'ERROR' -Message "maintenance: could not start - $($_.Exception.Message)"
  }
}

function Test-McpExportCarried {
  <#
    .SYNOPSIS
      Does what is about to be committed carry exactly the bytes the export wrote?

    A large stream reaches git as parts (Split-McpLargeStream), whose manifest records the
    SHA-256 of the whole source; a small one goes whole. Either way the hash must equal the
    export's, or the backup would push something other than what was verified.
  #>
  param([Parameter(Mandatory)][string]$Dest, [Parameter(Mandatory)][string]$Sha256)
  $manifest = Join-Path ($Dest + '.parts') 'manifest.json'
  if (Test-Path $manifest) {
    $m = Get-Content -Raw -Path $manifest | ConvertFrom-Json
    $have = [string]$m.sha256
  } else {
    $have = (Get-FileHash -Algorithm SHA256 -Path $Dest).Hash.ToLower()
  }
  return ($have -eq $Sha256.ToLower())
}

function Invoke-McpBackup {
  <#
    .SYNOPSIS
      Commit and push the run-data repo. NEVER throws.

    ⚠⚠ IT MUST NOT BE ABLE TO KILL THE SUPERVISOR. The supervisor's job is keeping
    servers up; a backup is strictly secondary. A network blip, an expired credential
    or a locked file must log and move on, never break the poll loop that is the
    reason this process exists.

    ⚠⚠ AND A FAILING BACKUP MUST BE LOUD. Every outcome is written to
    `last-backup.json`, including failures, so `mcp.ps1 status` can report the AGE of
    the last SUCCESS rather than the age of the last attempt. A backup that has been
    quietly failing for a week is indistinguishable from one that is working right up
    until you need it — which is the exact defect class the servers this supervisor
    watches exist to eliminate. Silence is never success.

    ⚠ A local commit still counts as progress even when the push fails: history is
    kept, it is simply not offsite yet. The two are reported separately for that
    reason -- conflating them would hide an auth failure behind a green commit.
  #>
  param(
    [Parameter(Mandatory)][string]$RepoPath,
    [string]$Reason = 'scheduled',
    # the manifest, so servers that declare `backupExport` are exported first. ⚠ Omitting it
    # skips the exports, which is only right for a repo with no exported streams.
    [object]$Manifest = $null,
    # SET FOR ANY REPO THAT IS NOT THE RUN-DATA REPO. The two stream steps below scan EVERY
    # *.jsonl under -RepoPath, and the split step WRITES: it cuts files over 50 MB into .parts\
    # folders and appends to .gitignore. Measured 2026-12-15: pointed at ~\.claude, whose
    # projects\ hold gigabytes of session transcripts, a manual pass sat scanning for over two
    # minutes before it was stopped, and would have split them. Those steps exist for the
    # append-only server streams, which live only in the run-data repo.
    [switch]$NoStreams
  )
  $marker = Join-Path $RepoPath 'last-backup.json'
  $result = [ordered]@{
    at = (Get-Date).ToString('o'); reason = $Reason
    committed = $false; pushed = $false; skipped = $null; error = $null
  }
  try {
    if (-not (Test-Path (Join-Path $RepoPath '.git'))) {
      $result.skipped = "no git repository at $RepoPath"
      Write-McpLog -Level 'WARN' -Message "backup: $($result.skipped)"
      return $result
    }

    # ⛔⛔ EXPORTS FIRST, AND A FAILED EXPORT STOPS THE BACKUP. Carrying on would commit the
    # PREVIOUS export and report `pushed: true` while the newest verdicts were never offsite: a
    # success that is not one. Stopping leaves `pushed` false, so `mcp.ps1 status` goes red.
    $exported = @()
    if ($Manifest) {
      foreach ($s in $Manifest.servers) {
        if ($s.PSObject.Properties.Name -notcontains 'backupExport') { continue }
        $e = Invoke-McpServerJob -Server $s -Spec 'backupExport'
        if (-not $e.Ok) {
          $result.error = "export before backup failed - NOTHING committed: $($e.Error)"
          Write-McpLog -Level 'ERROR' -Message "backup: $($result.error)"
          return $result
        }
        $exported += $e
      }
    }

    $intact = if ($NoStreams) { [pscustomobject]@{ Ok = $true } } else { Test-McpStreamIntact -RepoPath $RepoPath }
    if (-not $intact.Ok) {
      # Not an error. A torn tail means a write was in flight; the next round gets it.
      $result.skipped = "$($intact.File) ends mid-record (a write was in flight) - skipping, the stream is append-only so nothing is lost"
      Write-McpLog -Message "backup: $($result.skipped)"
      return $result
    }

    # ⛔ Before staging: an oversized stream must reach git as parts, never whole. See
    # Split-McpLargeStream. It THROWS on an unsplittable record, which lands in the catch below.
    if (-not $NoStreams) { $null = Split-McpLargeStream -RepoPath $RepoPath }

    foreach ($e in $exported) {
      if (-not (Test-McpExportCarried -Dest $e.Dest -Sha256 $e.Sha256)) {
        $result.error = "$($e.Name): what would be committed is not the verified export " +
                        "(sha256 $($e.Sha256)) - NOTHING committed"
        Write-McpLog -Level 'ERROR' -Message "backup: $($result.error)"
        return $result
      }
    }
    if ($exported.Count -gt 0) {
      $result['exports'] = @($exported | ForEach-Object {
          [ordered]@{ name = $_.Name; records = $_.Records; sha256 = $_.Sha256 } })
    }

    $null = git -C $RepoPath add -A
    $null = git -C $RepoPath diff --cached --quiet
    if ($LASTEXITCODE -eq 0) {
      $result.skipped = 'nothing changed'
      return $result          # ⚠ no empty commits; they make `git log` unreadable
    }

    $stamp = (Get-Date).ToString('yyyy-MM-dd HH:mm')
    $msg = "run data $stamp ($Reason)"
    $null = git -C $RepoPath -c user.name='mcpSupervisor' -c user.email='mcp@localhost' commit -q -m $msg
    if ($LASTEXITCODE -ne 0) {
      $result.error = 'commit failed'
      Write-McpLog -Level 'ERROR' -Message 'backup: commit failed'
      return $result
    }
    $result.committed = $true

    $null = git -C $RepoPath push -q origin HEAD
    if ($LASTEXITCODE -eq 0) {
      $result.pushed = $true
      Write-McpLog -Message "backup: committed and pushed ($Reason)"
    } else {
      # ⚠ Committed but NOT offsite. Reported distinctly, and WARN so it surfaces.
      $result.error = 'push failed - committed locally, NOT offsite'
      Write-McpLog -Level 'WARN' -Message "backup: $($result.error)"
    }
  } catch {
    $result.error = $_.Exception.Message
    Write-McpLog -Level 'ERROR' -Message "backup: $($result.error)"
  } finally {
    try { ($result | ConvertTo-Json -Compress -Depth 6) | Set-Content -Path $marker -Encoding utf8 } catch { }
  }
  return $result
}

function Get-McpBackupAge {
  <#
    .SYNOPSIS
      How long since the last backup that actually reached the remote.

    ⚠ Deliberately keyed on the last PUSH, not the last attempt and not the last
    commit. "It ran" and "it worked" are different facts, and only the second one is
    a backup.
  #>
  param([Parameter(Mandatory)][string]$RepoPath)
  $marker = Join-Path $RepoPath 'last-backup.json'
  if (-not (Test-Path $marker)) {
    return [pscustomobject]@{ Ever = $false; Minutes = $null; Note = 'no backup has ever run' }
  }
  try {
    $m = Get-Content -Raw -Path $marker | ConvertFrom-Json
    if (-not $m.pushed) {
      return [pscustomobject]@{ Ever = $false; Minutes = $null
                                Note = "last attempt $($m.at) did not reach the remote: $($m.error)" }
    }
    $mins = [int]((Get-Date) - [datetime]$m.at).TotalMinutes
    return [pscustomobject]@{ Ever = $true; Minutes = $mins; Note = $null }
  } catch {
    return [pscustomobject]@{ Ever = $false; Minutes = $null; Note = 'last-backup.json unreadable' }
  }
}


Export-ModuleMember -Function `
  Write-McpLog, Get-McpManifest, Resolve-McpToken, Get-McpServer, Get-McpListenerPid, Get-McpChildProcess, `
  Get-McpServerProcess, Test-McpHttp, Get-McpHealth, Get-McpRepairAction, Stop-McpServer, Test-McpRequiredEnv, `
  Resolve-McpExe, Start-McpServer, Repair-McpServer, `
  Test-McpStreamIntact, Split-McpLargeStream, Join-McpStreamParts, Invoke-McpBackup, Get-McpBackupAge, `
  Invoke-McpServerJob, Test-McpExportCarried, Invoke-McpSideJobs, `
  Test-McpSideJobDue, Invoke-McpMaintenance, New-McpMaintenanceState, Step-McpMaintenance
