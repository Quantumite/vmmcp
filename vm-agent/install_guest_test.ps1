<#
.SYNOPSIS
  Tests install.ps1 on a real install, in a Windows TEST guest. Do not run it on a machine you care
  about: it stops the agent, moves its config folder aside, installs again, and puts everything back.
.DESCRIPTION
  Run elevated (or as SYSTEM, for example through the QEMU guest agent), in a folder that also holds
  install.ps1, install_test.ps1 and vm-agent-windows-ARCH.exe. The agent must already be installed
  with a service. It makes a local user named vmmcp-probe with a random password and removes it again.

  What it shows:
    1. An upgrade of the existing install works.
    2. A config folder that belongs to an ordinary user is refused, and the service keeps running.
    3. The same when only config.json belongs to that user.
    4. A config folder that is a link is refused.
    5. A first install makes the folder with a protected access list: SYSTEM, Administrators and the
       service, and nothing inherited.
  The last line is "ALL PASSED" or "FAILED: ...", and the exit code says the same.
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File install_guest_test.ps1
#>
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
$etc = Join-Path $env:ProgramData 'vm-agent'
$exe = Join-Path $env:ProgramFiles 'vm-agent\vm-agent.exe'
$user = 'vmmcp-probe'
$failures = @()

function Install([string[]]$More) {
  $ErrorActionPreference = 'Continue' # a refusal arrives on stderr, and is what some steps want to see
  $out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$here\install.ps1" @More 2>&1 | ForEach-Object { "$_" } | Out-String
  [pscustomobject]@{ Code = $LASTEXITCODE; Text = $out }
}
function Check([string]$Label, [bool]$Ok, [string]$Detail) {
  "[$(if ($Ok) { 'PASS' } else { 'FAIL' })] $Label ($Detail)"
  if (-not $Ok) { $script:failures += $Label }
}
function Owner($Path) { (Get-Acl -LiteralPath $Path).GetOwner([Security.Principal.SecurityIdentifier]).Translate([Security.Principal.NTAccount]).Value }
function Running { (Get-Service vm-agent).Status -eq 'Running' }
function First-Line([string]$Text) { ($Text.Trim() -split "`r?`n" | Where-Object { $_ -match '\S' } | Select-Object -First 1) -replace '\s+', ' ' }

if (-not (Test-Path "$etc\config.json") -or -not (Get-Service vm-agent -ErrorAction SilentlyContinue)) {
  throw 'The agent is not installed with a service here. This test needs an install to work on.'
}
$out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$here\install_test.ps1" 2>&1 | Out-String
Check 'install_test.ps1' ($LASTEXITCODE -eq 0) (First-Line $out)

$r = Install @()
Check 'an upgrade works' ($r.Code -eq 0 -and (Running)) "exit $($r.Code), $((& $exe version) -join ' ')"

$pw = ConvertTo-SecureString ([guid]::NewGuid().ToString('N') + 'aA1!') -AsPlainText -Force
if (-not (Get-LocalUser $user -ErrorAction SilentlyContinue)) { New-LocalUser $user -Password $pw | Out-Null }
try {
  icacls.exe $etc /setowner $user /q | Out-Null
  $r = Install @()
  Check 'a folder that belongs to an ordinary user is refused' ($r.Code -ne 0 -and $r.Text -match 'not to an administrator') (First-Line $r.Text)
  Check 'and the service is left running' (Running) "service $((Get-Service vm-agent).Status)"
  icacls.exe $etc /setowner '*S-1-5-32-544' /q | Out-Null

  icacls.exe "$etc\config.json" /setowner $user /q | Out-Null
  $r = Install @()
  Check 'a config file that belongs to an ordinary user is refused' ($r.Code -ne 0 -and $r.Text -match 'config\.json belongs to') (First-Line $r.Text)
  Check 'and the service is left running' (Running) "service $((Get-Service vm-agent).Status)"
  icacls.exe "$etc\config.json" /setowner '*S-1-5-32-544' /q | Out-Null

  Stop-Service vm-agent -Force
  Rename-Item $etc "$etc.real"
  cmd.exe /c mklink /J "$etc" "$etc.real" | Out-Null
  $r = Install @()
  Check 'a folder that is a link is refused' ($r.Code -ne 0 -and $r.Text -match 'is a link to another place') (First-Line $r.Text)
  cmd.exe /c rmdir "$etc"

  $conf = Get-Content "$etc.real\config.json" -Raw | ConvertFrom-Json
  $more = @()
  if ($conf.listen) { $more += '-Listen', $conf.listen }
  if ($conf.serial) { $more += '-Serial', (@($conf.serial) -join ',') }
  $r = Install $more
  Check 'a first install works' ($r.Code -eq 0 -and (Running)) "exit $($r.Code)"
  $acl = Get-Acl -LiteralPath $etc
  $who = ($acl.Access | ForEach-Object { "$($_.IdentityReference)$(if ($_.IsInherited) { ' (inherited)' })" } | Sort-Object) -join ', '
  $wanted = 'BUILTIN\Administrators, NT AUTHORITY\SYSTEM, NT SERVICE\vm-agent'
  $translated = ($acl.Access | ForEach-Object { $_.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value } | Sort-Object) -join ','
  $service = (New-Object Security.Principal.NTAccount 'NT SERVICE\vm-agent').Translate([Security.Principal.SecurityIdentifier]).Value
  $sids = (@('S-1-5-18', 'S-1-5-32-544', $service) | Sort-Object) -join ','
  Check 'its folder lets in SYSTEM, Administrators and the service only' ($acl.AreAccessRulesProtected -and $translated -eq $sids) "protected=$($acl.AreAccessRulesProtected); $who; wanted $wanted"
  $strangers = Get-ChildItem -LiteralPath $etc -Force | Where-Object { (Get-Acl -LiteralPath $_.FullName).GetOwner([Security.Principal.SecurityIdentifier]).Value -notin 'S-1-5-18', 'S-1-5-32-544' }
  Check 'everything in it belongs to an administrator' (-not $strangers) "owner of the folder: $(Owner $etc)"
} finally {
  if (Test-Path "$etc.real") {
    Stop-Service vm-agent -Force -ErrorAction SilentlyContinue
    $item = Get-Item -LiteralPath $etc -Force -ErrorAction SilentlyContinue
    if ($item -and ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { cmd.exe /c rmdir "$etc" }
    elseif ($item) { Remove-Item -LiteralPath $etc -Recurse -Force }
    Rename-Item "$etc.real" $etc
  }
  icacls.exe $etc /setowner '*S-1-5-32-544' /q | Out-Null
  icacls.exe "$etc\config.json" /setowner '*S-1-5-32-544' /q | Out-Null
  Remove-LocalUser $user -ErrorAction SilentlyContinue
  $r = Install @()
  Check 'the original install is back' ($r.Code -eq 0 -and (Running) -and -not (Get-LocalUser $user -ErrorAction SilentlyContinue)) "exit $($r.Code), service $((Get-Service vm-agent).Status)"
}
if ($failures) { "FAILED: $($failures -join '; ')"; exit 1 }
'ALL PASSED'
