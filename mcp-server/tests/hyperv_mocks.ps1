function Check-Name($n) { if ($n -ne "Dev 'Box' `$x") { throw "wrong VM name: $n" } }
function Get-VM($Name) { Check-Name $Name; $s = 'Off'; if (Test-Path $env:FAKE_STATE) { $s = 'Running' }; [pscustomobject]@{ State = $s } }
function Start-VM($Name) { Check-Name $Name; New-Item $env:FAKE_STATE | Out-Null }
function Stop-VM($Name, [switch]$Force) { Check-Name $Name; Remove-Item $env:FAKE_STATE }
function New-PSSession($VMName, $Credential) {
  Check-Name $VMName
  if ($Credential.GetNetworkCredential().Password -ne 'guest-pw') { throw 'bad credential' }
  Add-Content -LiteralPath $env:FAKE_LOG -Value 'new-session'
  'session'
}
function Remove-PSSession($s) { }
function Copy-Item($ToSession, $FromSession, $LiteralPath, $Destination) {
  if (-not ($ToSession -or $FromSession)) { throw 'no session' }
  if ($FromSession) { Add-Content -LiteralPath $env:FAKE_LOG -Value 'copy-from-guest' }
  Microsoft.PowerShell.Management\Copy-Item -LiteralPath $LiteralPath -Destination $Destination
}
# As an array: one string alone would be handed over a character at a time.
function Invoke-Command($Session, $ArgumentList, $ScriptBlock) { $list = @($ArgumentList); & $ScriptBlock @list }
