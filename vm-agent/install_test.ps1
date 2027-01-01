<#
.SYNOPSIS
  Tests the part of install.ps1 that decides whether the config folder can be trusted. It runs the
  script's own functions in a temporary folder. It installs nothing and needs no elevation.
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File install_test.ps1
#>
$ErrorActionPreference = 'Stop'

$tokens = $null; $problems = $null
$ast = [Management.Automation.Language.Parser]::ParseFile((Join-Path $PSScriptRoot 'install.ps1'), [ref]$tokens, [ref]$problems)
if ($problems) { throw "install.ps1 does not parse: $problems" }
$ast.FindAll({ $args[0] -is [Management.Automation.Language.FunctionDefinitionAst] }, $false) |
  Where-Object { $_.Name -in 'New-LockedFolder', 'Set-LockedAccess', 'Assert-Owner' } | ForEach-Object { Invoke-Expression $_.Extent.Text }

function Assert-Throws([scriptblock]$Code, [string]$Like) {
  try { & $Code } catch { if ("$_" -like $Like) { return }; throw "wrong error: $_" }
  throw "no error, wanted one like: $Like"
}

$work = Join-Path ([IO.Path]::GetTempPath()) "vm-agent-install-test-$PID"
New-Item $work -ItemType Directory | Out-Null
$dir = Join-Path $work 'locked'
$link = Join-Path $work 'link'
try {
  # A new folder lets in SYSTEM and Administrators only, and takes nothing from the folder above.
  New-LockedFolder $dir
  $acl = Get-Acl -LiteralPath $dir
  $access = $acl.GetSecurityDescriptorSddlForm('Access')
  if (-not $acl.AreAccessRulesProtected -or $access -ne 'D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)') { throw "wrong access list: $access" }

  # Locking a folder again removes what someone added to its list meanwhile. Everyone is S-1-1-0.
  icacls.exe $dir /grant '*S-1-1-0:(OI)(CI)F' /q | Out-Null
  if ((Get-Acl -LiteralPath $dir).GetSecurityDescriptorSddlForm('Access') -notlike '*;WD)*') { throw 'the test could not add to the list' }
  Set-LockedAccess $dir
  $acl = Get-Acl -LiteralPath $dir
  $access = $acl.GetSecurityDescriptorSddlForm('Access') -replace '^D:PAI', 'D:P'
  if (-not $acl.AreAccessRulesProtected -or $access -ne 'D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)') { throw "wrong access list after locking again: $access" }

  # Its owner is accepted when listed, and refused when not.
  $owner = $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
  Assert-Owner $dir @('S-1-5-18', $owner)
  Assert-Throws { Assert-Owner $dir @('S-1-5-18', 'S-1-5-7') } '*not to an administrator*'

  # A link is refused whoever owns what it leads to.
  cmd.exe /c mklink /J "$link" "$dir" | Out-Null
  if ($LASTEXITCODE -ne 0) { throw 'could not make a junction' }
  Assert-Throws { Assert-Owner $link @('S-1-5-18', $owner) } '*is a link to another place*'
  "ok: PowerShell $($PSVersionTable.PSVersion) ($($PSVersionTable.PSEdition))"
} finally {
  if (Test-Path -LiteralPath $link) { cmd.exe /c rmdir "$link" }
  if (Test-Path -LiteralPath $dir) { icacls.exe $dir /reset /q | Out-Null } # the owner may always do this
  Remove-Item -LiteralPath $work -Recurse -Force
}
