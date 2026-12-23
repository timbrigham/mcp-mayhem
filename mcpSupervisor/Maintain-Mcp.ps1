<#
  Maintain-Mcp.ps1 - one pass of side jobs and/or the backup, in its own process.

  Started by Supervise-Mcp.ps1 so that neither can hold up health checks. It reads the manifest
  itself, so a change to a job or a backup repository applies from the next pass.
#>
param(
  [int]$Tick = 0,
  [switch]$SideJobs,
  [switch]$Backup
)

$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSScriptRoot 'McpSupervisor.psm1') -Force
try {
  $null = Invoke-McpMaintenance -Manifest (Get-McpManifest) -Tick $Tick -SideJobs:$SideJobs -Backup:$Backup
} catch {
  Write-McpLog -Level 'ERROR' -Message "maintenance: $($_.Exception.Message)"
  exit 1
}
exit 0
