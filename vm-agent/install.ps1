<#
.SYNOPSIS
  Installs vm-agent on a Windows VM. Run in an elevated PowerShell, beside the binary.
.EXAMPLE
  .\install.ps1 -Listen 192.168.56.10:8765 -AllowFrom 192.168.56.1
.EXAMPLE
  .\install.ps1 -Serial COM2
.EXAMPLE
  .\install.ps1 -Uninstall
#>
[CmdletBinding()]
param(
  [string]$Listen,       # network channel, IP:port
  [string]$Serial,       # serial channel, for example COM2
  [string]$AllowFrom,    # host address to let through Windows Firewall
  [switch]$FullControl,  # run as LocalSystem; a new install defaults to the limited LocalService
  [switch]$NoTls,        # plain HTTP: the token crosses the network in the clear
  [switch]$Uninstall
)
$ErrorActionPreference = 'Stop'

$me = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'Run this in an elevated PowerShell.' }

$name = 'vm-agent'
$dir = Join-Path $env:ProgramFiles $name
$exe = Join-Path $dir 'vm-agent.exe'
$etc = Join-Path $env:ProgramData $name
$cfg = Join-Path $etc 'config.json'

function Invoke-Checked([string]$File, [string[]]$Arguments) {
  & $File @Arguments
  if ($LASTEXITCODE -ne 0) { throw "$File failed with exit code $LASTEXITCODE" }
}

# A power cut soon after the install must not leave empty files.
function Sync-Install {
  foreach ($letter in ($dir, $etc | ForEach-Object { $_.Substring(0, 1) } | Select-Object -Unique)) {
    try { Write-VolumeCache -DriveLetter $letter } catch { Write-Warning "Could not flush drive ${letter}: $_" }
  }
}

$svc = Get-Service $name -ErrorAction SilentlyContinue
if ($svc -and $svc.Status -ne 'Stopped') { Stop-Service $name -Force }

if ($Uninstall) {
  if ($svc) { Invoke-Checked sc.exe @('delete', $name) }
  Get-NetFirewallRule -Name $name -ErrorAction SilentlyContinue | Remove-NetFirewallRule
  if (Test-Path $dir) { Remove-Item $dir -Recurse -Force }
  Write-Host "Removed the program and its service. The config and token are still in $etc."
  return
}

$arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'arm64' } else { 'amd64' }
$src = "vm-agent-windows-$arch.exe", "dist\vm-agent-windows-$arch.exe", 'vm-agent.exe' |
  ForEach-Object { Join-Path $PSScriptRoot $_ } | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $src) { throw "vm-agent-windows-$arch.exe is not beside this script." }
New-Item $dir -ItemType Directory -Force | Out-Null
Copy-Item $src $exe -Force

# Lock the folder before the token is written into it. S-1-5-18 is SYSTEM,
# S-1-5-32-544 Administrators and S-1-5-19 LocalService, in every language.
New-Item $etc -ItemType Directory -Force | Out-Null
Invoke-Checked icacls.exe @($etc, '/inheritance:r', '/grant:r', '*S-1-5-18:(OI)(CI)F', '*S-1-5-32-544:(OI)(CI)F', '*S-1-5-19:(OI)(CI)RX', '/q')

if (Test-Path $cfg) {
  Write-Host "Keeping the existing $cfg; the channel options were ignored."
} else {
  $a = @('init', '-dir', $etc)
  if ($Listen) { $a += '-listen', $Listen }
  if ($Serial) { $a += '-serial', $Serial }
  if ($NoTls) { $a += '-no-tls' }
  Invoke-Checked $exe $a
}
$logs = Join-Path $etc 'logs'
New-Item $logs -ItemType Directory -Force | Out-Null
Invoke-Checked icacls.exe @($logs, '/grant', '*S-1-5-19:(OI)(CI)M', '/q')
Invoke-Checked $exe @('check', '-config', $cfg)

$conf = Get-Content $cfg -Raw | ConvertFrom-Json
if (-not $conf.listen -and -not $conf.serial) {
  Sync-Install
  Write-Host "Installed for guest tools only: $exe oneshot. No service is running."
  return
}

if (-not $svc) {
  New-Service -Name $name -DisplayName 'VM agent' -StartupType Automatic -BinaryPathName "`"$exe`" run" `
    -Description 'Runs commands and moves files for an authenticated host.' | Out-Null
}
$cim = Get-CimInstance Win32_Service -Filter "Name='$name'"
if ($FullControl) { $account = 'LocalSystem' }
elseif ($svc) { $account = $cim.StartName } # an upgrade keeps the account in use
else { $account = 'NT AUTHORITY\LocalService' }
if ($cim.StartName -ne $account) {
  $r = $cim | Invoke-CimMethod -MethodName Change -Arguments @{ StartName = $account; StartPassword = '' }
  if ($r.ReturnValue -ne 0) { throw "Could not set the service account: error $($r.ReturnValue)" }
}
Invoke-Checked sc.exe @('failure', $name, 'reset=', '86400', 'actions=', 'restart/2000/restart/2000/restart/10000')
Invoke-Checked sc.exe @('failureflag', $name, '1') # also restart after an error exit, such as an address not up yet

if ($conf.listen -and $AllowFrom) {
  Get-NetFirewallRule -Name $name -ErrorAction SilentlyContinue | Remove-NetFirewallRule
  New-NetFirewallRule -Name $name -DisplayName 'VM agent' -Direction Inbound -Action Allow -Protocol TCP `
    -LocalPort ($conf.listen -split ':')[-1] -RemoteAddress $AllowFrom -Program $exe | Out-Null
} elseif ($conf.listen) {
  Write-Host 'Windows Firewall was not changed. Use -AllowFrom HOST-IP to let the host in.'
}
Start-Service $name
Sync-Install
Write-Host "Installed and started as $account. Log: $logs\vm-agent.log"
