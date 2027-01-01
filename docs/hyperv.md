# vmmcp on Hyper-V

How vmmcp was set up and tested on Hyper-V, with a Linux and a Windows guest. Every step below was run
on 2026-12-31. Paths such as `C:\vmmcp` are examples: use your own.

| | Tested with |
|---|---|
| Host | Windows 11 Pro, Hyper-V, Python 3.14 |
| Linux guest | Ubuntu 24.04 cloud image, generation 2, Secure Boot |
| Windows guest | Windows Server 2025 Standard evaluation (Server Core), generation 2 |
| vmmcp | server 0.1.0 from PyPI, and the fixes listed under [What was found](#what-was-found) |

## Results

| | Linux guest | Windows guest |
|---|---|---|
| `network` channel (HTTPS) | pass | pass |
| `pipe` channel (COM2) | pass, server elevated | pass, server elevated, with the agent fix |
| `guest_tools` (PowerShell Direct) | not possible: Windows guests only | pass, with the server fix |
| `start_on_open`, `on_close` | pass, with the server fix | pass, with the server fix |

Each pass is the whole tool set: `open_vm`, `run_command` (exit code, stdout, stderr), `run_code`,
`put_file` and `pull_file` of 1 MiB with the hash checked in the guest, a 3-second timeout, `close_vm`.

| Speed, 1 MiB | put | pull |
|---|---|---|
| network | under 0.1 s | under 0.1 s |
| COM2, Linux | 19 s | 17 s |
| COM2, Windows | 19 s | 8 s |
| PowerShell Direct | 3 s | 3 s |

With `start_on_open`, `open_vm` found the VM off, started it and reached the agent in 6 s (Linux) and
9 s (Windows); `close_vm` shut it down.

## 1. The host

**Hyper-V rights.** The server runs Hyper-V cmdlets for `start_on_open`, `on_close` and PowerShell
Direct. Your account needs to be in the Hyper-V Administrators group: run this once in an
administrator PowerShell, then sign out of Windows and back in.

```powershell
Add-LocalGroupMember -SID S-1-5-32-578 -Member "$env:USERDOMAIN\$env:USERNAME"   # Hyper-V Administrators
```

**COM ports need more.** Hyper-V lets only administrators open a VM's COM-port pipe. For the `pipe`
channel, start the MCP client as administrator. (Whether Hyper-V Administrators alone is enough was not
tested.)

**A network with fixed addresses.** The agent's TLS certificate names one IP address, and Hyper-V's
Default Switch hands out different addresses after each reboot. An internal switch with a fixed host
address avoids that (administrator PowerShell; pick a subnet nothing else on the host uses):

```powershell
New-VMSwitch -Name vmmcp -SwitchType Internal
New-NetIPAddress -InterfaceAlias 'vEthernet (vmmcp)' -IPAddress 192.168.77.1 -PrefixLength 24
```

The guests below are `192.168.77.10` (Linux) and `192.168.77.20` (Windows). They have no internet
access on this switch; the agent does not need it.

**Folders.** Hyper-V refuses a virtual disk in an NTFS-compressed folder ("Virtual hard disk files must
be uncompressed and unencrypted and must not be sparse"). Check with `compact` and uncompress the VM's
folder with `compact /u /s:FOLDER` if needed.

## 2. Linux guest

**Disk.** Ubuntu's cloud image is qcow2. `qemu-img` (from QEMU for Windows) converts it. It cannot resize
a VHDX, so resize first, and it leaves the file sparse, which Hyper-V refuses:

```powershell
qemu-img resize noble-server-cloudimg-amd64.img 20G
qemu-img convert -O vhdx -o subformat=dynamic noble-server-cloudimg-amd64.img C:\vmmcp\linux\linux.vhdx
fsutil sparse setflag C:\vmmcp\linux\linux.vhdx 0
```

**First boot.** cloud-init reads a "NoCloud" seed from a CD labelled `cidata`, holding three files:

```yaml
# user-data
#cloud-config
users:
  - name: vmmcp
    groups: [sudo]
    shell: /bin/bash
    sudo: "ALL=(ALL) NOPASSWD:ALL"
    lock_passwd: true
    ssh_authorized_keys:
      - ssh-ed25519 AAAA... your key
ssh_pwauth: false
```

```yaml
# meta-data
instance-id: vmmcp-linux-1
local-hostname: vmmcp-linux
```

```yaml
# network-config
version: 2
ethernets:
  eth0:
    match:
      driver: hv_netvsc
    set-name: eth0
    addresses: [192.168.77.10/24]
```

Any tool that writes an ISO 9660 image with that label works. Windows has one built in, IMAPI2: create
`IMAPI2FS.MsftFileSystemImage`, call `ChooseImageDefaultsForMediaType(13)`, *then* set
`FileSystemsToCreate = 3` (ISO 9660 and Joliet; the defaults pick UDF, which cloud-init ignores) and
`VolumeName = 'cidata'`, add the folder with `Root.AddTree`, and save `CreateResultImage().ImageStream`.

**The VM.** Generation 2 needs the Microsoft UEFI CA template to boot Linux. COM2 becomes `/dev/ttyS1`:

```powershell
$vm = New-VM -Name vmmcp-linux -Generation 2 -MemoryStartupBytes 2GB -VHDPath C:\vmmcp\linux\linux.vhdx -SwitchName vmmcp
$vm | Set-VMFirmware -SecureBootTemplate MicrosoftUEFICertificateAuthority
$vm | Add-VMDvdDrive -Path C:\vmmcp\linux\seed.iso
$vm | Set-VMComPort -Number 2 -Path \\.\pipe\vmmcp-linux
$vm | Start-VM
```

**The agent.** From the [release](https://github.com/Quantumite/vmmcp/releases), copy
`vm-agent-linux-amd64` and `install.sh` in over SSH and install with both channels, then copy the
token and certificate back. `/etc/vm-agent` is readable only by root, hence `sudo cat`:

```sh
scp vm-agent-linux-amd64 install.sh vmmcp@192.168.77.10:
ssh vmmcp@192.168.77.10 'sudo sh install.sh --listen 192.168.77.10:8765 --serial /dev/ttyS1'
ssh vmmcp@192.168.77.10 'sudo cat /etc/vm-agent/token' > C:\vmmcp\linux\token
ssh vmmcp@192.168.77.10 'sudo cat /etc/vm-agent/cert.pem' > C:\vmmcp\linux\cert.pem
```

## 3. Windows guest

**Unattended Setup.** Windows Setup reads `autounattend.xml` from the root of any CD, so the answer file
goes on a second ISO beside the installation ISO. The one used here partitions disk 0 for UEFI (EFI,
MSR, Windows), installs image index 1 of `install.wim` (Standard, Server Core; list the indexes with
`dism /Get-WimInfo` or 7-Zip), accepts the licence, and sets the Administrator password.

```powershell
$vm = New-VM -Name vmmcp-windows -Generation 2 -MemoryStartupBytes 4GB -NewVHDPath C:\vmmcp\windows\windows.vhdx -NewVHDSizeBytes 40GB -SwitchName vmmcp
$dvd = $vm | Add-VMDvdDrive -Path C:\isos\WindowsServer2025_Eval.iso -Passthru
$vm | Add-VMDvdDrive -Path C:\vmmcp\windows\unattend.iso
$vm | Set-VMFirmware -FirstBootDevice $dvd
$vm | Set-VMComPort -Number 2 -Path \\.\pipe\vmmcp-windows
$vm | Start-VM
```

A generation 2 VM waits for "Press any key to boot from CD or DVD". To press Enter without the console:

```powershell
$kb = Get-CimInstance -Namespace root\virtualization\v2 -ClassName Msvm_Keyboard | Where-Object SystemName -eq $vm.Id.ToString().ToUpper()
1..15 | ForEach-Object { Start-Sleep -Milliseconds 700; Invoke-CimMethod -InputObject $kb -MethodName TypeKey -Arguments @{ keyCode = 13 } | Out-Null }
```

Setup and first boot took about 12 minutes.

**The agent, through PowerShell Direct.** No network or SSH is needed: the host reaches the guest
through Hyper-V. This sets the fixed address, installs the agent with both channels, and copies the
token and certificate back:

```powershell
$cred = Get-Credential Administrator
$s = New-PSSession -VMName vmmcp-windows -Credential $cred
Invoke-Command -Session $s -ScriptBlock {
  $nic = Get-NetAdapter | Where-Object Status -eq Up | Select-Object -First 1
  New-NetIPAddress -InterfaceIndex $nic.ifIndex -IPAddress 192.168.77.20 -PrefixLength 24
  New-Item -ItemType Directory C:\vm-agent-setup
}
Copy-Item -ToSession $s vm-agent-windows-amd64.exe, install.ps1 -Destination C:\vm-agent-setup\
Invoke-Command -Session $s -ScriptBlock {
  Set-Location C:\vm-agent-setup
  .\install.ps1 -Listen 192.168.77.20:8765 -Serial COM2 -AllowFrom 192.168.77.1
}
Copy-Item -FromSession $s C:\ProgramData\vm-agent\token, C:\ProgramData\vm-agent\cert.pem -Destination C:\vmmcp\windows\
Remove-PSSession $s
```

The service may log "cannot listen" at boot until the address is up; it restarts itself and then listens.
To upgrade the agent later, copy the new binary in and run `install.ps1` again: it keeps the config and
token.

## 4. The server

**Install with pip**, in its own virtual environment:

```powershell
python -m venv C:\vmmcp\venv
C:\vmmcp\venv\Scripts\python.exe -m pip install vmmcp
C:\vmmcp\venv\Scripts\vmmcp.exe --version
```

To try a change from a checkout instead: `C:\vmmcp\venv\Scripts\python.exe -m pip install -e mcp-server`.

**Config.** One entry per way of reaching a VM; several entries may name the same VM.

```toml
[server]
transfer_dir = 'C:\vmmcp\transfer'   # the one host folder that put_file and pull_file may use

[vms.hv-linux]
platform = "hyperv"
guest_os = "linux"
ref = "vmmcp-linux"                   # the name in Hyper-V Manager
token_file = 'C:\vmmcp\linux\token'
[vms.hv-linux.channel]
type = "network"
url = "https://192.168.77.10:8765"
ca_file = 'C:\vmmcp\linux\cert.pem'

[vms.hv-linux-serial]
platform = "hyperv"
guest_os = "linux"
ref = "vmmcp-linux"
token_file = 'C:\vmmcp\linux\token'
[vms.hv-linux-serial.channel]
type = "pipe"
endpoint = '\\.\pipe\vmmcp-linux'

[vms.hv-windows-tools]
platform = "hyperv"
guest_os = "windows"
ref = "vmmcp-windows"
token_file = 'C:\vmmcp\windows\token'
start_on_open = true                  # start the VM if it is off
on_close = "shutdown"                 # and shut it down again, if open_vm started it
[vms.hv-windows-tools.channel]
type = "guest_tools"
username = "Administrator"
password_file = 'C:\vmmcp\windows\admin-password.txt'
```

`vmmcp --config C:\vmmcp\vms.toml --check` reads it, tokens included, and reports what is wrong.

**Connect it to Claude Code** (local scope: private to you, not written into the repository):

```powershell
claude mcp add vmmcp --scope local -- C:\vmmcp\venv\Scripts\vmmcp.exe --config C:\vmmcp\vms.toml
```

A session loads its MCP servers when it starts, so start a new one. For the `pipe` channel, start
Claude Code itself as administrator.

## 5. Testing

`mcp-server/tests/e2e/hyperv/` has two MCP clients that drive the installed server over stdio, as
Claude does. Run them with the Python of the environment vmmcp is installed in:

```powershell
C:\vmmcp\venv\Scripts\python.exe mcp-server\tests\e2e\hyperv\smoke.py C:\vmmcp\vms.toml hv-linux hv-linux-serial hv-windows-tools
C:\vmmcp\venv\Scripts\python.exe mcp-server\tests\e2e\hyperv\lifecycle.py C:\vmmcp\vms.toml hv-windows-tools vmmcp-windows
```

`lifecycle.py` shuts the VM down, checks that `open_vm` starts it and `close_vm` stops it, and starts it
again at the end.

## What was found

Fixed:

- **Every Hyper-V cmdlet failed when an MCP client started the server.** MCP clients may pass only a
  short list of environment variables, without `COMPUTERNAME`, and Hyper-V's cmdlets then fail with
  "Value cannot be null. Parameter name: name". That broke `start_on_open`, `on_close` and PowerShell
  Direct. The server now supplies `COMPUTERNAME` when it is missing.
- **Uploads over a Windows guest's COM port failed.** With no flow control, the Windows serial driver's
  default input buffer overflowed and dropped bytes (its `BufferOverrunErrorCount`, in WMI class
  `MSSerial_PerformanceInformation`, reached 57,738 in one test), so frames failed their CRC and were
  never acked. The agent now asks for a 1 MiB input buffer. With that, the counter stayed at 0 and four
  1 MiB puts in a row passed.
- The agent now logs a warning when it drops a damaged or incomplete frame, instead of nothing.
- Clearer errors: a refused COM-port pipe now says it needs administrator rights (it said "Is the VM
  running?" and retried for 3 seconds), and a Hyper-V permission error says how to get the rights.
- **A command that opened a dialog timed out with nothing to say why.** The agent is a service, so
  its desktop is invisible: `start "" calc.exe` on Server Core (which has no Calculator) shows a
  "cannot find" box that nobody can answer, and the command ran until its timeout with empty output.
  A timeout now returns `open_windows` with each window's program, title, text and buttons, here
  `cmd.exe: no-such-program-xyz.exe [OK]`. That box is a task dialog, whose message only UI Automation
  can read, so its text is missing; a classic message box includes it. `IsWindowVisible` is always
  false on a service's desktop, so the agent reads each window's `WS_VISIBLE` style instead.

Not a bug, but worth knowing: GUI programs never appear on anyone's screen. The agent runs as
LocalService in session 0, and the test guest is Server Core, without a desktop or Calculator.

**Toward GUI programs: a helper in the user's session.** A LocalService service cannot start a
process in another session, but it can start a scheduled task that does. Tested on the Server Core
guest with Administrator signed in through Virtual Machine Connection (enhanced session, session 2):

1. As Administrator, register a task with principal group `BUILTIN\Users`, no elevation, and the
   security descriptor `D:(A;;FA;;;BA)(A;;FA;;;SY)(A;;GRGX;;;LS)`, so LocalService may read and run
   it and nothing more. `RegisterTaskDefinition` with logon type 4 (group) takes the descriptor.
2. From the agent, as LocalService: `schtasks /run /tn \vmmcp-desktop-test` succeeded.
3. The task ran as `VMMCP-WIN\Administrator` in session 2 and its Notepad appeared on that screen.
4. LocalService could not end that Notepad directly (`taskkill`: access denied), so the task now
   runs a wrapper in the session. The wrapper starts the program inside a job object with
   `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, so the program dies with the wrapper however the wrapper
   ends. The wrapper sits where only administrators can change it; LocalService may write only a
   `stop` file in a control folder, and read the wrapper's status file there.
5. Polite close: the agent wrote `stop`; the wrapper sent the program `WM_CLOSE` (`CloseMainWindow`,
   killing the job if it is still there after 5 s), and Notepad closed within a second.
6. Hard close: the agent ran `schtasks /end /tn \vmmcp-desktop-test`, which the same descriptor
   allows. Task Scheduler killed the wrapper and the job took Notepad with it.

The design built on this, with a pipe in place of the stop and status files, is "Desktop helper" in
`protocol/PROTOCOL.md`, now built as `vm-agent desktop-helper` and `install.ps1 -Desktop`. Its open
points were first tested with a probe
task (same principal and descriptor) that logs its user and session and connects to a test pipe that
the agent created as LocalService, allowing only LocalService and INTERACTIVE:

7. LocalService lists sessions and their users: `query session`, `WTSEnumerateSessions` and
   `WTSQuerySessionInformation` all worked. `WTSGetActiveConsoleSessionId` returned 1, the empty
   console, while the user was in session 2 over the enhanced session.
8. Pipe, with Administrator and then a standard user `vmmcp-std` as the client: both read the pipe's
   owner (S-1-5-19), the server's session (0) and process id. The service read the client's session
   and impersonated it as that user, but only after reading data from the pipe; before, Windows
   refuses. The probe confirmed that the built-in Administrator's token is elevated.
9. Two users (vmmcp-std active on the console, Administrator disconnected): one `schtasks /run` of a
   parallel task started an instance in both sessions. With "ignore new", one start ran in one session
   only, and a start for the other was ignored while it ran: the policy is per task.
   `RunEx(..., TASK_RUN_USE_SESSION_ID, N)` from LocalService started exactly one instance in session
   N. A session without a user gave `E_INVALIDARG`; a session that does not exist,
   `ERROR_FILE_NOT_FOUND`.
10. Nobody signed in: `schtasks /run` and `RunEx` without a session reported success and did
    nothing; the task stayed ready with no queued instance. `logoff 2` as LocalService: access denied.

The built helper was then tried through the MCP server's own code, with Administrator signed in over
the enhanced session (session 3), first with the agent as LocalService and then as LocalSystem:

11. The first desktop command started the helper and answered in about a second, as that user, in
    their profile folder. A hidden `ping` that a command left running without `detach` was gone once
    the command returned. A detached `ping` with no window got a handle at its 3-second timeout and
    kept running; a detached Notepad got a handle in 0.2 s with its window named. `close` with a
    grace period closed Notepad (exited, code 0); with none, it killed the ping. An unknown handle
    gave 404. Close-all ended the helper, and the next request started it again.
12. The first LocalSystem try failed with 409: a pipe that LocalSystem creates belongs to
    Administrators (`O:BA`), not SYSTEM, so the helper refused it. The agent now names its own
    account as the pipe's owner, and with that, step 11 passed the same way as LocalSystem.

A review before pushing found that the helper and the token trusted the LocalService account, which
many Windows services share, and a few close and restart bugs. After the fixes (dev8), on the same
guest:

13. The service runs with its own SID (`SERVICE_SID_TYPE: UNRESTRICTED`); the token and logs belong
    to `NT SERVICE\vm-agent`, and the task grants run rights only to that SID. A scheduled task running
    as LocalService could read neither the token (`TOKEN-DENIED`) nor start the helper
    (`TASK-DENIED`). Before, it could do both. Updating a task kept its old descriptor until
    `install.ps1` set it explicitly.
14. Step 11 again, as LocalSystem and as LocalService. The helper's console window was gone (its
    window title `N/A`). `start "" powershell` with `detach` showed its window and closed politely. A
    request right after close-all started a new helper in under a second, and the first helper's
    handle `3-<tag>-1` was 404 although the new helper also had a program 1.

**More on the Linux guest**, with the agent from this branch installed over 0.1.0 by `install.sh`
(which kept the account, token and channels), first as the `vm-agent` user and then with
`--full-control`:

- An open session kept working across the agent's upgrade and restart, without reopening.
- A command's stdin is `/dev/null`, so nothing can wait for input. `read`, `cat`, Python's `input()`,
  `sudo` and `sudo -S`, `su`, `ssh-keygen`'s overwrite prompt and `less` all ended at once; `apt-get
  remove` without `-y` printed its `[Y/n]` prompt, then `Abort.`, exited 1 and removed nothing.
- `apt-get update` with no internet took 7 seconds and exited 0: its failures are only `W:` lines.
- `session: "desktop"`, `list_desktop`, `close_program` and `detach` without a session are refused
  with a message saying that the desktop helper needs a Windows guest.
- The COM-port channel from a server that is not elevated fails at once with "The hypervisor lets
  only administrators open this pipe".
- `systemctl reboot` through `run_command` answered normally, with the reboot queued. The kernel
  started 2 seconds later and the agent listened on both channels 4 seconds after that; the next
  command went through the same open session. The journal shows one new boot, so it ran once.

Still open:

- A put over COM2 to a Windows file that the agent's account cannot replace sometimes ended as an
  aborted transfer after 10 to 20 seconds instead of a 403. A put to a writable path never did.
- Whether Hyper-V Administrators membership, without elevation, is enough to open a COM-port pipe.
- Hyper-V sockets (`AF_HYPERV`) are not written yet.
