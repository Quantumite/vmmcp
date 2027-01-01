# vm-agent

A single program that runs inside a virtual machine. An authenticated host can use it to run
commands or code and to put and pull files. It needs nothing else installed. The VM may have a
different CPU architecture than the host: pick the binary for the VM, and `health` tells the host
which operating system, architecture and hypervisor it reached.

It answers on four kinds of channel, all with the same operations and the same token:

| Channel | Use it when | Agent side |
|---|---|---|
| Network (HTTPS) | The host can reach the VM's address | `--listen IP:PORT` |
| Serial port or virtio-serial | The VM has no network | `--serial PORT` |
| vsock | The VM runs on KVM/QEMU. Direct to the host, with no VM network | `--vsock PORT` |
| Guest tools | The platform can already run programs in the VM | nothing running; the host calls `vm-agent oneshot` |

The message format is in [`../protocol/PROTOCOL.md`](../protocol/PROTOCOL.md).

> This program runs any command its caller sends. Anyone who has the token controls the VM as the
> account that the agent runs under.

## Install

Copy the installer and the matching binary into the VM, in one folder. Each
[release](https://github.com/Quantumite/vmmcp/releases) has both installers, a binary for every
platform below, and `SHA256SUMS` to check them with (`sha256sum -c --ignore-missing SHA256SUMS`). To
build them yourself, `./build.sh` puts them in `dist/`, or `go install
github.com/Quantumite/vmmcp/vm-agent@latest` builds one for the machine it runs on.

| Guest | File |
|---|---|
| Linux on x86-64, ARM64, 32-bit ARM, x86, RISC-V | `vm-agent-linux-amd64`, `-arm64`, `-arm`, `-386`, `-riscv64` |
| Windows on x86-64, ARM64 | `vm-agent-windows-amd64.exe`, `vm-agent-windows-arm64.exe` |

**Linux** (as root, needs systemd):

```sh
sh install.sh --listen 192.168.56.10:8765    # or --serial /dev/ttyS1, or both, or neither
```

**Windows** 10, Server 2016 or later (elevated PowerShell):

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Listen 192.168.56.10:8765 -AllowFrom 192.168.56.1
# or -Serial COM2, or both, or neither
```

With no channel option, only `oneshot` is set up and no service runs.

The agent starts as a limited account (`vm-agent` on Linux, LocalService on Windows). Add
`--full-control` or `-FullControl` to run it as root or LocalSystem, which the LLM needs in order to
install software or change system settings. Either way the service has its own SID,
`NT SERVICE\vm-agent`, and only that, SYSTEM and administrators may read the token: other services that
run as LocalService may not.

On Windows, the service's desktop is invisible: nothing it starts is ever seen. `-Desktop` adds a
helper that the service starts in a signed-in user's session, as that user, so the LLM can open a
program on their screen and close it again (`session` and `detach` on exec, `close_program`). It lets
whoever holds the token act as anyone who signs in, so it is off unless asked for. See
`../protocol/PROTOCOL.md`, "Desktop helper".

Then give the host two files, over a channel you trust:

| | Linux | Windows |
|---|---|---|
| Token | `/etc/vm-agent/token` | `C:\ProgramData\vm-agent\token` |
| Certificate to trust (network only) | `/etc/vm-agent/cert.pem` | `C:\ProgramData\vm-agent\cert.pem` |

Upgrade by running the installer again; the config, token and account are kept. To change a channel,
edit `config.json` and restart the service. Remove with `--uninstall` or `-Uninstall`.

## Upload a program and run it

A put creates an ordinary file. Add `executable=true` (HTTP query), or `"executable": true` (stream
header, or the JSON of a copy), to let a Linux guest run it, then send its path to exec. If the file
cannot be made executable, the call fails with 403. Windows ignores the flag. Build the program for
the `os` and `arch` that `health` reports.

## Connect a serial port

Give the agent a port of its own. A port with a Linux login console cannot be shared, so the second
port is the usual choice (`/dev/ttyS1`, `COM2`).

| Platform | On the host | Host end |
|---|---|---|
| Hyper-V | `Set-VMComPort -VMName NAME 2 \\.\pipe\NAME-agent`, then a full stop and start | `\\.\pipe\NAME-agent` |
| VMware Workstation | VM powered off: Add > Serial Port > Output to named pipe. "This end is the server", "The other end is an application" | `\\.\pipe\...`, or a Unix socket on a Linux host |
| VirtualBox | Serial port 2, Host Pipe, "Connect to existing pipe/socket" off | `\\.\pipe\...`, or a Unix socket on a Linux host |
| Proxmox | `qm set VMID -serial1 socket`, then a full stop and start | `/var/run/qemu-server/VMID.serial1`, on the node, root's only |

These come from the vendors' documentation, and have since been used on each real product except
ESXi:
[Hyper-V](https://learn.microsoft.com/en-us/powershell/module/hyper-v/set-vmcomport),
[Hyper-V generation 2](https://learn.microsoft.com/en-gb/windows-hardware/drivers/debugger/attaching-to-a-virtual-machine--kernel-mode-),
[VMware](https://docs.vmware.com/en/VMware-Workstation-Pro/17/com.vmware.ws.using.doc/GUID-70C25BED-6791-4AF2-B530-8030E39ED749.html),
[VirtualBox](https://docs.oracle.com/en/virtualization/virtualbox/6.0/user/serialports.html),
[Proxmox](https://pve.proxmox.com/wiki/Serial_Terminal).
Only VMware Workstation was looked up; ESXi is different.

A virtio-serial port is much faster than an emulated serial port. In a test VM, putting 1 MiB took
0.14 seconds instead of 9. Under Proxmox it needs a custom `args` line. Name the port `vm-agent`
and pass `--serial /dev/virtio-ports/vm-agent`.

## Connect over vsock

For Linux guests on KVM/QEMU. Install with `--vsock 8765`. Give the VM a vsock device with a number
(CID) of 3 or more that no other VM on the host uses:

- libvirt: `<vsock model='virtio'><cid auto='no' address='42'/></vsock>` in the domain XML
- QEMU: `-device vhost-vsock-pci,guest-cid=42`

The host needs the `vhost_vsock` module (`/dev/vhost-vsock`). It then connects to CID 42, port 8765.
The agent accepts only the host, not programs in the VM or other VMs, and still asks for the token.
Several connections can be open at once. Windows guests and Hyper-V sockets are not supported yet:
`ListenVsock` in `vsock_windows.go` is the place to add them.

## Settings

`config.json` sits beside the token. Unknown settings are refused.

| Setting | Default | Meaning |
|---|---|---|
| `listen` | off | One IP address and port |
| `tls_cert`, `tls_key` | made by `init` | PEM files |
| `allow_plaintext` | false | Permit HTTP beyond loopback |
| `serial`, `serial_baud` | off, 115200 | List of ports |
| `vsock` | off | vsock port, Linux guests only |
| `token_file` | `token` | At least 32 characters; `VM_AGENT_TOKEN` also works |
| `default_timeout_s`, `max_timeout_s` | 60, 3600 | Command time limits |
| `max_output_bytes` | 1 MiB | Kept from each of stdout and stderr; the rest is dropped and `truncated` is true |
| `max_file_bytes` | 1 GiB | Largest put, pull or copy |
| `max_concurrent_execs` | 8 | Over this, 429 |
| `default_cwd` | home folder | Where commands start |
| `log_file` | stderr; a file on Windows | Set aside at start once over 10 MiB, otherwise not rotated |

## Architectures and extending it

| Guest | Ready-made binary |
|---|---|
| Linux | x86-64, x86, ARM64, ARMv7, RISC-V 64 |
| Windows | x86-64, ARM64 |

Others, such as ppc64le and s390x, build with `GOOS=linux GOARCH=... go build`. No change is needed.

The core (`ops.go`, `http.go`, `stream.go`, `oneshot.go`) is portable and reaches the machine only
through two interfaces in `platform.go`:

- **`Platform`**, one for each operating system: the shell, process trees, exit codes, file owners and
  serial ports and vsock. To add one, write `platform_GOOS.go`, `serial_GOOS.go` and `vsock_GOOS.go` that define `hostPlatform`,
  and `service_GOOS.go` with `runService`.
- **`Arch`**, for work that needs assembly. Every method has a portable default in `portableArch`, so
  a new architecture runs with no assembly at all. To do better on one, embed `portableArch` in
  `arch_GOARCH.go`, override the method, put the instructions in `arch_GOARCH.s`, and exclude that
  architecture in the build tag of `arch_other.go`.

The only assembly today is the x86-64 `CPUID` instruction, which reads the hypervisor's name.
Elsewhere `hypervisor` is empty.

## Safety

- It does not start without a token, or with a token file that every local user can read.
- It binds only to the address you name, and refuses plain HTTP beyond loopback unless told otherwise.
- A timeout kills the command and everything it started. So does a host that disconnects.
- The log has one line for each request, with a command's length and hash but never its text or the
  token. File paths are logged.
- A put or copy that was reported as done is flushed to disk, so it survives a power cut. A shared
  folder that cannot flush is the exception.
- Source code sent with `interpreter` is deleted after the run, and so is an interrupted put.

Limits to know about:

- On Linux, a process that both detaches and clears its environment can outlive a timeout.
- A background process started by a command that finishes normally keeps running. Redirect its output.
- Through guest tools, `oneshot` runs as the account that the guest tool uses, which is root for the QEMU
  guest agent. The limited account does not apply there.
- A shared folder may refuse file modes. The put or copy still succeeds, and the log has a warning.
- Commands run as the agent's own account, so they can read the token file.
- On a serial port, one request runs at a time.

## Defaults

- The default Windows shell is `cmd.exe`. For PowerShell, send `"interpreter": "powershell"`.
- A put into a missing folder fails; folders are not created.
- The limited account is the default.

## What was tested

| Where | What | Result |
|---|---|---|
| Ubuntu 24.04 | All tests, over HTTP, HTTPS, the stream encoding, a pseudo-terminal and `oneshot` | pass |
| Linux 6.8 in a QEMU VM | Commands, timeout, 1 MiB round trip and bad token, over an emulated serial port, virtio-serial and vsock (*) | pass |
| Wine 9 (not real Windows) | All tests that apply, and commands, 300 kB round trip and bad token over a COM port | pass |
| Linux 6.8 on ARM64, in a QEMU VM on an x86-64 computer | The same as the row above | pass |
| x86, ARMv7, ARM64, RISC-V 64, ppc64le and s390x, under QEMU user emulation | All tests that need no VM | pass |
| Windows on ARM64 | nothing: it only builds | **not tested** |
| Ubuntu 24.04 guest under libvirt, by the MCP server's tests | `install.sh`, commands and files over network, serial and virtio-serial, and a 9p shared folder | pass |
| The kernel's own vsock host side (`/dev/vhost-vsock`), by the MCP server's tests, in a VM inside a VM | A program put and run, and 2 MB put and pulled, with a 6.8.0-31 guest kernel | pass |
| Windows 11 on x86-64 | `go test ./...`: `cmd.exe`, the job object that kills a process tree, files, HTTPS and `oneshot` | pass |
| Windows Server 2025 guest under Hyper-V, by the MCP server's clients | `install.ps1` (install and upgrade), the service, `cmd.exe` and PowerShell, 1 MiB round trips over HTTPS, a COM port and `oneshot` through PowerShell Direct | pass |
| Ubuntu 24.04 guest under Hyper-V | `install.sh`, commands and 1 MiB round trips over HTTPS and a COM port (`/dev/ttyS1`) | pass |
| Ubuntu 24.04 guest under VirtualBox 7.2 | `install.sh`, commands and 1 MiB round trips over HTTPS, a COM port and `oneshot` through guest control | pass |
| Windows Server 2025 guest under VirtualBox 7.2 | `install.ps1`, `cmd.exe` and PowerShell, 1 MiB round trips over HTTPS, a COM port and `oneshot` through guest control | pass |
| Ubuntu 24.04 guest under VMware Workstation 17.5 | `install.sh`, commands and 1 MiB round trips over HTTPS, a COM port and `oneshot` through `vmrun` | pass |
| Windows Server 2025 guest under VMware Workstation 17.5 | `install.ps1`, `cmd.exe` and PowerShell, 1 MiB round trips over HTTPS, a COM port and `oneshot` through `vmrun` | pass |
| Ubuntu 24.04 guest under Proxmox VE 9.3 | `install.sh`, commands and 1 MiB round trips over HTTPS, a serial socket and `oneshot` through the QEMU guest agent | pass |
| Windows Server 2025 guest under Proxmox VE 9.3 | `install.ps1`, `cmd.exe` and PowerShell, 1 MiB round trips over HTTPS, COM1 and `oneshot` through the QEMU guest agent | pass |

(*) The vsock host side was the user-space program `vhost-device-vsock`, because the build machine has
no `/dev/vhost-vsock`. The guest side is the real kernel driver.

## Build and test

Go 1.27 or later. The one dependency, `golang.org/x/sys`, is downloaded by the first build:

```sh
CGO_ENABLED=0 go build -trimpath -ldflags='-s -w' -o vm-agent .
./build.sh                                   # every ready-made binary, into dist/
go test -race ./...
go install github.com/golangci/golangci-lint/v2/cmd/golangci-lint@v2.16.0  # once; the version CI uses
GOOS=linux golangci-lint run                 # and GOOS=windows; settings in .golangci.yml
go run golang.org/x/vuln/cmd/govulncheck@latest ./...
./test-arch.sh                               # the same tests on other architectures, emulated
./test-vm.sh amd64 VMLINUZ                   # inside a throwaway QEMU VM, over its serial ports
./test-vm.sh arm64 VMLINUZ ARM64-BUSYBOX
```

End-to-end tests with the MCP server are in `../mcp-server/tests`.

## Picking this up on Windows

The Windows code passes under Wine, and `go test ./...` passes on Windows 11. The rest has never run
on Windows. Check these first, in this order:

1. `go test ./...` in this folder, which CI also runs on Windows. It covers `cmd.exe`, the job object
   that kills a process tree, files, HTTPS and `oneshot`.
2. `install.ps1 -Listen ...` in a VM: the service starts as LocalService, stops cleanly, and starts
   after a reboot. Then `-FullControl`, an upgrade and `-Uninstall`.
3. `"interpreter": "powershell"`: accented output, `exit 3`, and a failing native command.
   See `scriptCommand` in `ops.go`.
4. A COM port in the VM. The timeouts in `serial_windows.go` are a 5 ms gap or half a second. The
   setting usually advised, all ones, never returned a read under Wine, so it is not used.

The linter runs on Windows too, for both systems. `go install` puts it in `%USERPROFILE%\go\bin`, which
must be on `PATH`:

```powershell
$env:GOOS = 'linux'; golangci-lint run; $env:GOOS = 'windows'; golangci-lint run; Remove-Item Env:GOOS
```

For Wine, map a COM port with `reg add "HKLM\Software\Wine\Ports" /v COM5 /d /tmp/ptylink`, then run
`TestExternalSerial` with `VM_AGENT_PTY_LINK=/tmp/ptylink` and `VM_AGENT_PTY_CMD` set to the command
that runs `vm-agent.exe` with `"serial": ["COM5"]` and the test token.
