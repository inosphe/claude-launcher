<#
.SYNOPSIS
  Install or remove the claunch plugin for Ulanzi Studio (claunch-h2fou).

.DESCRIPTION
  Install: backs up Ulanzi Studio's profiles (ProfilesV2) to
  %APPDATA%\Ulanzi\UlanziDeck\bak\claunch-<time>\, then copies
  com.ulanzi.claunch.ulanziPlugin into %APPDATA%\Ulanzi\UlanziDeck\Plugins\.
  Nothing else of Ulanzi Studio is touched.

  Uninstall (-Uninstall): removes that one plugin folder. Keys that used its
  actions stay in the profiles, inactive; delete them in Ulanzi Studio, or
  restore a backup with -Restore <backup folder>.

  Ulanzi Studio must be closed: it loads plugins at start and keeps its
  profiles open while it runs.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File tools\ulanzi\install.ps1
  powershell -ExecutionPolicy Bypass -File tools\ulanzi\install.ps1 -Uninstall
  powershell -ExecutionPolicy Bypass -File tools\ulanzi\install.ps1 -Restore "$env:APPDATA\Ulanzi\UlanziDeck\bak\claunch-20261218-160000"
#>
param(
  [switch]$Uninstall,
  [string]$Restore = ""
)
$ErrorActionPreference = 'Stop'
$name = 'com.ulanzi.claunch.ulanziPlugin'
$root = Join-Path $env:APPDATA 'Ulanzi\UlanziDeck'
$plugins = Join-Path $root 'Plugins'
$dest = Join-Path $plugins $name
$src = Join-Path $PSScriptRoot $name

if (-not (Test-Path $root)) { Write-Error "Ulanzi Studio data folder not found: $root"; exit 2 }
if (Get-Process -Name 'UlanziDeck' -ErrorAction SilentlyContinue) {
  Write-Error 'Ulanzi Studio (UlanziDeck.exe) is running. Quit it from the tray, then run this again.'
  exit 3
}

if ($Restore) {
  $saved = Join-Path $Restore 'ProfilesV2'
  if (-not (Test-Path $saved)) { Write-Error "no ProfilesV2 in $Restore"; exit 2 }
  $live = Join-Path $root 'ProfilesV2'
  Remove-Item -Recurse -Force $live
  Copy-Item -Recurse $saved $live
  Write-Output "restored ProfilesV2 from $Restore"
  exit 0
}

if ($Uninstall) {
  if (Test-Path $dest) { Remove-Item -Recurse -Force $dest; Write-Output "removed $dest" }
  else { Write-Output "not installed: $dest" }
  exit 0
}

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$backup = Join-Path $root "bak\claunch-$stamp"
New-Item -ItemType Directory -Force $backup | Out-Null
Copy-Item -Recurse (Join-Path $root 'ProfilesV2') (Join-Path $backup 'ProfilesV2')
Write-Output "profiles backed up to $backup"

New-Item -ItemType Directory -Force $plugins | Out-Null
if (Test-Path $dest) { Remove-Item -Recurse -Force $dest }
Copy-Item -Recurse $src $dest
Write-Output "installed $dest"
Write-Output 'Start Ulanzi Studio; the actions are under the "claunch" category.'
