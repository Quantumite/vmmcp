<#
.SYNOPSIS
  Tests install.ps1 on a real install, in a Windows TEST guest. Do not run it on a machine you care
  about: it stops the agent, moves its config folder aside, installs again, and puts everything back.
.DESCRIPTION
  Run elevated (or as SYSTEM, for example through the QEMU guest agent), in a folder that also holds
  install.ps1, install_test.ps1 and vm-agent-windows-ARCH.exe. The agent must already be installed
  with a service. It makes a local user named vmmcp-probe with a random password and removes it again,
  and stops at once if a user of that name is already there. The installer runs in the PowerShell that
  runs this test, so run it once in Windows PowerShell and once in PowerShell 7.

  What it shows:
    1. An upgrade of the existing install works, and takes out of the folder's access list what
       someone added to it.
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
$shell = (Get-Process -Id $PID).Path
$etc = Join-Path $env:ProgramData 'vm-agent'
$exe = Join-Path $env:ProgramFiles 'vm-agent\vm-agent.exe'
$user = 'vmmcp-probe'
$computer = [ADSI]"WinNT://$env:COMPUTERNAME,computer"
$admins = '*S-1-5-32-544'
$failures = @()

function Install([string[]]$More) {
  $ErrorActionPreference = 'Continue' # a refusal arrives on stderr, and is what some steps want to see
  $out = & $shell -NoProfile -ExecutionPolicy Bypass -File "$here\install.ps1" @More 2>&1 | ForEach-Object { "$_" } | Out-String
  [pscustomobject]@{ Code = $LASTEXITCODE; Text = $out }
}
function Check([string]$Label, [bool]$Ok, [string]$Detail) {
  "[$(if ($Ok) { 'PASS' } else { 'FAIL' })] $Label ($Detail)"
  if (-not $Ok) { $script:failures += $Label }
}
function Owner($Path) { (Get-Acl -LiteralPath $Path).GetOwner([Security.Principal.SecurityIdentifier]).Value }
function Running { (Get-Service vm-agent).Status -eq 'Running' }
function First-Line([string]$Text) { ($Text.Trim() -split "`r?`n" | Where-Object { $_ -match '\S' } | Select-Object -First 1) -replace '\s+', ' ' }
function Test-User { try { [void]$computer.Children.Find($user, 'user'); $true } catch { $false } } # not found is an error here
# Who the folder's access list names, as SIDs, and whether the list takes nothing from the folder above.
function Access($Path) {
  $acl = Get-Acl -LiteralPath $Path
  [pscustomobject]@{
    Protected = $acl.AreAccessRulesProtected
    Sids = ($acl.Access | ForEach-Object { $_.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value } | Sort-Object -Unique) -join ','
  }
}
# A step of putting things back must not keep the next one from running.
function Attempt([scriptblock]$Step) { try { & $Step } catch { "restore: $_" } }

if (-not (Test-Path "$etc\config.json") -or -not (Get-Service vm-agent -ErrorAction SilentlyContinue)) {
  throw 'The agent is not installed with a service here. This test needs an install to work on.'
}
if (Test-User) { throw "A user named $user is already here. This test makes and removes one of that name: remove it, or run the test elsewhere." }
if (Test-Path "$etc.real") { throw "$etc.real is left from an earlier run that did not finish. Look at it, and put it back as $etc." }

$out = & $shell -NoProfile -ExecutionPolicy Bypass -File "$here\install_test.ps1" 2>&1 | Out-String
Check 'install_test.ps1' ($LASTEXITCODE -eq 0) (First-Line $out)

$service = (New-Object Security.Principal.NTAccount 'NT SERVICE\vm-agent').Translate([Security.Principal.SecurityIdentifier]).Value
$wanted = (@('S-1-5-18', 'S-1-5-32-544', $service) | Sort-Object) -join ','

try {
  $probe = $computer.Create('User', $user)
  $probe.SetPassword([guid]::NewGuid().ToString('N') + 'aA1!')
  $probe.SetInfo()

  # What someone added to the folder's list is gone after an upgrade, and the folder is the Administrators'.
  icacls.exe $etc /grant "${user}:(OI)(CI)F" /q | Out-Null
  $r = Install @()
  Check 'an upgrade works' ($r.Code -eq 0 -and (Running)) "exit $($r.Code), $((& $exe version) -join ' ')"
  $a = Access $etc
  Check 'and leaves SYSTEM, Administrators and the service in the access list, nobody else' ($a.Protected -and $a.Sids -eq $wanted -and (Owner $etc) -eq 'S-1-5-32-544') "protected=$($a.Protected); owner $(Owner $etc)"

  icacls.exe $etc /setowner $user /q | Out-Null
  $r = Install @()
  Check 'a folder that belongs to an ordinary user is refused' ($r.Code -ne 0 -and $r.Text -match 'not to an administrator') (First-Line $r.Text)
  Check 'and the service is left running' (Running) "service $((Get-Service vm-agent).Status)"
  icacls.exe $etc /setowner $admins /q | Out-Null

  icacls.exe "$etc\config.json" /setowner $user /q | Out-Null
  $r = Install @()
  Check 'a config file that belongs to an ordinary user is refused' ($r.Code -ne 0 -and $r.Text -match 'config\.json belongs to') (First-Line $r.Text)
  Check 'and the service is left running' (Running) "service $((Get-Service vm-agent).Status)"
  icacls.exe "$etc\config.json" /setowner $admins /q | Out-Null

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
  $a = Access $etc
  Check 'its folder lets in SYSTEM, Administrators and the service only' ($a.Protected -and $a.Sids -eq $wanted) "protected=$($a.Protected)"
  $strangers = Get-ChildItem -LiteralPath $etc -Force | Where-Object { (Owner $_.FullName) -notin 'S-1-5-18', 'S-1-5-32-544' }
  Check 'everything in it belongs to an administrator' (-not $strangers -and (Owner $etc) -eq 'S-1-5-32-544') "owner of the folder: $(Owner $etc)"
} catch {
  Check 'the test ran to its end' $false "$_"
} finally {
  if (Test-Path "$etc.real") {
    Attempt { Stop-Service vm-agent -Force }
    Attempt {
      $item = Get-Item -LiteralPath $etc -Force -ErrorAction SilentlyContinue
      if ($item -and ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { cmd.exe /c rmdir "$etc" }
      elseif ($item) { Remove-Item -LiteralPath $etc -Recurse -Force }
    }
    Attempt { Rename-Item "$etc.real" $etc }
  }
  Attempt { icacls.exe $etc /setowner $admins /q | Out-Null }
  Attempt { icacls.exe "$etc\config.json" /setowner $admins /q | Out-Null }
  Attempt { if (Test-User) { $computer.Delete('User', $user) } }
  $r = Install @()
  Check 'the original install is back' ($r.Code -eq 0 -and (Running) -and -not (Test-User) -and -not (Test-Path "$etc.real")) "exit $($r.Code), service $((Get-Service vm-agent).Status)"
}
if ($failures) { "FAILED: $($failures -join '; ')"; exit 1 }
'ALL PASSED'
