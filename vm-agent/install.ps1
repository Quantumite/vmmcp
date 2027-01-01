<#
.SYNOPSIS
  Installs vm-agent on a Windows VM. Run in an elevated PowerShell, beside the binary.
.EXAMPLE
  .\install.ps1 -Listen 192.168.56.10:8765 -AllowFrom 192.168.56.1
.EXAMPLE
  .\install.ps1 -Serial COM2
.EXAMPLE
  .\install.ps1 -Serial COM2 -Desktop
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
  [switch]$Desktop,      # let the agent run programs on a signed-in user's desktop, as that user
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

# The desktop helper's task. See protocol/PROTOCOL.md, "Desktop helper".
$helperTask = 'vmmcp-desktop-helper'
$tasks = New-Object -ComObject Schedule.Service
$tasks.Connect()
$taskRoot = $tasks.GetFolder('\')
function Test-HelperTask { try { [void]$taskRoot.GetTask($helperTask); $true } catch { $false } }

function Register-HelperTask([string]$ServiceSid) {
  $def = $tasks.NewTask(0)
  $def.RegistrationInfo.Description = 'Runs programs on the signed-in user''s desktop for the vm-agent service, which starts it in one session at a time.'
  # Whoever is signed in, as themselves and without elevation. The name of S-1-5-32-545 depends on the language.
  $def.Principal.GroupId = ([Security.Principal.SecurityIdentifier]'S-1-5-32-545').Translate([Security.Principal.NTAccount]).Value
  $def.Principal.RunLevel = 0
  $def.Settings.MultipleInstances = 0  # parallel: "ignore new" would apply to every session at once
  $def.Settings.ExecutionTimeLimit = 'PT0S'
  $def.Settings.DisallowStartIfOnBatteries = $false
  $def.Settings.StopIfGoingOnBatteries = $false
  $a = $def.Actions.Create(0)
  $a.Path = $exe
  $a.Arguments = 'desktop-helper'
  # Administrators and SYSTEM own it; the agent's service may read, run and end it, nothing more. Not
  # LocalService: other services run as that account too, and could start the helper for themselves.
  $sd = "D:(A;;FA;;;BA)(A;;FA;;;SY)(A;;GRGX;;;$ServiceSid)"
  $task = $taskRoot.RegisterTaskDefinition($helperTask, $def, 6, $null, $null, 4, $sd)
  $task.SetSecurityDescriptor($sd, 0) # updating a task keeps its old descriptor otherwise
}

# Any user may make a folder in %ProgramData%. One made before this install stays its maker's: the owner
# can give themselves access again whatever the access list says, and then read the token or change
# the config. So the folder is made with its access list already set, and anything found there that
# an administrator did not make stops the install. S-1-5-18 is SYSTEM and S-1-5-32-544 Administrators,
# in every language.
$owners = 'S-1-5-18', 'S-1-5-32-544', [Security.Principal.WindowsIdentity]::GetCurrent().User.Value

function New-LockedFolder([string]$Path) {
  $sd = New-Object Security.AccessControl.DirectorySecurity
  $sd.SetSecurityDescriptorSddlForm('D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)')
  if ($PSVersionTable.PSEdition -eq 'Core') { [void][IO.FileSystemAclExtensions]::CreateDirectory($sd, $Path) }
  else { [void][IO.Directory]::CreateDirectory($Path, $sd) }
}

function Assert-Owner([string]$Path, [string[]]$Allowed) {
  $item = Get-Item -LiteralPath $Path -Force
  if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw "$Path is a link to another place. Look at where it leads, remove it, and run this again."
  }
  $owner = (Get-Acl -LiteralPath $Path).GetOwner([Security.Principal.SecurityIdentifier])
  if ($owner.Value -notin $Allowed) {
    $who = try { $owner.Translate([Security.Principal.NTAccount]).Value } catch { $owner.Value }
    throw ("$Path belongs to $who, not to an administrator. Look at what is in it, remove it, and run this again. " +
      "If you trust what is there, give it to the Administrators group first: icacls `"$Path`" /setowner *S-1-5-32-544")
  }
}

# Whoever owns a folder can change its access list whatever the list says, and a list that is only
# added to keeps what others put there before. So the list is written whole.
function Set-LockedAccess([string]$Path) {
  $sd = New-Object Security.AccessControl.DirectorySecurity
  # The access list alone. Set-Acl, or this without naming the section, also writes the owner and
  # the audit list, which needs a privilege that even an elevated session may not hold.
  $sd.SetSecurityDescriptorSddlForm('D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)', [Security.AccessControl.AccessControlSections]::Access)
  if ($PSVersionTable.PSEdition -eq 'Core') { [IO.FileSystemAclExtensions]::SetAccessControl((New-Object IO.DirectoryInfo $Path), $sd) }
  else { [IO.Directory]::SetAccessControl($Path, $sd) }
}

# The config folder and what is in it. An install makes all of it as an administrator: the service
# only ever wrote inside logs.
function Assert-ConfigFolder {
  Assert-Owner $etc $owners
  Get-ChildItem -LiteralPath $etc -Force | ForEach-Object { Assert-Owner $_.FullName $owners }
}

# Before anything is stopped or replaced.
if (-not $Uninstall -and (Test-Path -LiteralPath $etc)) { Assert-ConfigFolder }

$svc = Get-Service $name -ErrorAction SilentlyContinue
if ($svc -and $svc.Status -ne 'Stopped') { Stop-Service $name -Force }

if ($Uninstall) {
  if (Test-HelperTask) { $taskRoot.DeleteTask($helperTask, 0) }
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

# The folder is locked before the token is written into it. The service gets its own access once it
# exists. The check runs again, also on a folder made just now: someone may have got in first, and
# after the lock nobody else can add to it. The Administrators group takes the folder over: it may
# have been made by this account without elevation, and programs that run so must not keep it.
if (-not (Test-Path -LiteralPath $etc)) { New-LockedFolder $etc }
Assert-Owner $etc $owners
Invoke-Checked icacls.exe @($etc, '/setowner', '*S-1-5-32-544', '/q')
Set-LockedAccess $etc
Assert-ConfigFolder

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
Invoke-Checked $exe @('check', '-config', $cfg)

$conf = Get-Content $cfg -Raw | ConvertFrom-Json
if (-not $conf.listen -and -not $conf.serial) {
  if ($Desktop) { Write-Warning '-Desktop was ignored: the desktop helper works through the service, which needs -Listen or -Serial.' }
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
# The service's own SID (NT SERVICE\vm-agent) is what may read the token, write the logs and start the
# desktop helper. LocalService would do for the account it runs as, but every service that runs as
# LocalService could then read the token, and through the agent act as SYSTEM or as any signed-in user.
Invoke-Checked sc.exe @('sidtype', $name, 'unrestricted')
$serviceSid = (New-Object Security.Principal.NTAccount "NT SERVICE\$name").Translate([Security.Principal.SecurityIdentifier]).Value
Invoke-Checked icacls.exe @($etc, '/remove:g', '*S-1-5-19', '/grant', "*${serviceSid}:(OI)(CI)RX", '/q')
Invoke-Checked icacls.exe @($logs, '/remove:g', '*S-1-5-19', '/grant', "*${serviceSid}:(OI)(CI)M", '/q')
Invoke-Checked sc.exe @('failure', $name, 'reset=', '86400', 'actions=', 'restart/2000/restart/2000/restart/10000')
Invoke-Checked sc.exe @('failureflag', $name, '1') # also restart after an error exit, such as an address not up yet

if ($conf.listen -and $AllowFrom) {
  Get-NetFirewallRule -Name $name -ErrorAction SilentlyContinue | Remove-NetFirewallRule
  New-NetFirewallRule -Name $name -DisplayName 'VM agent' -Direction Inbound -Action Allow -Protocol TCP `
    -LocalPort ($conf.listen -split ':')[-1] -RemoteAddress $AllowFrom -Program $exe | Out-Null
} elseif ($conf.listen) {
  Write-Host 'Windows Firewall was not changed. Use -AllowFrom HOST-IP to let the host in.'
}
if ($Desktop -or (Test-HelperTask)) { Register-HelperTask $serviceSid } # an upgrade renews its access list
if ($Desktop) {
  Write-Warning ('Desktop helper on: whoever holds the agent''s token can now run programs as any user who signs in, ' +
    'on their screen. The built-in Administrator has no UAC filtering, so in that account they run with full rights. ' +
    'Remove it with -Uninstall, or delete the task \' + $helperTask + '.')
}
Start-Service $name
Sync-Install
Write-Host "Installed and started as $account. Log: $logs\vm-agent.log"
if (Test-HelperTask) { Write-Host "Desktop helper: task \$helperTask" }
