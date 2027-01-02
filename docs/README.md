# Platform guides

Each guide shows how vmmcp was set up on one platform with a real Linux guest and a real Windows guest,
what passed, and what was found on the way. Follow the one for your platform; the summary of every
platform is the [Platforms table](../README.md#platforms) in the main README.

| Guide | Server runs on | Channels |
|---|---|---|
| [Hyper-V](hyperv.md) | the Windows host | network, COM-port pipe, PowerShell Direct (Windows guests only) |
| [VirtualBox](virtualbox.md) | the host | network, COM-port pipe, `VBoxManage guestcontrol` |
| [VMware Workstation](vmware.md) | the host | network, COM-port pipe, `vmrun` |
| [Proxmox VE](proxmox.md) | another computer, or the node (serial sockets) | network, serial socket, QEMU guest agent through the API |

[testing.md](testing.md) says what is tested, what should work and what nobody has tried.
[embedded.md](embedded.md) is for devices without a hypervisor, such as routers. It is experimental: tested
in emulation only.

KVM/QEMU through libvirt is tested by the automated suite in `mcp-server/tests/e2e` instead: see
`mcp-server/CLAUDE.md`, "Tests". [desktop-helper.md](desktop-helper.md) has the step-by-step evidence
behind the Windows desktop helper.

## What a pass means

Each "pass" in a guide is the whole tool set on one VM entry: `list_vms`, `open_vm`, `run_command` (exit
code, stdout and stderr), `run_code`, `put_file` and `pull_file` of 1 MiB with its hash checked in the
guest, a command stopped by a 3-second timeout, and `close_vm`. For `start_on_open` and `on_close`, a pass
is: the VM is off, `open_vm` starts it and reaches the agent, a command runs, `close_vm` shuts it down.

## The test clients

They drive an installed vmmcp over stdio, as an MCP client does. Run them with the Python of the
environment vmmcp is installed in, from a checkout of this repository.

| Client | What it does |
|---|---|
| `mcp-server/tests/e2e/smoke.py CONFIG VM [VM ...]` | The whole tool set on each entry. An entry whose name contains `windows` gets Windows commands. `CONFIG` must set `[server] transfer_dir` |
| `mcp-server/tests/e2e/PLATFORM/lifecycle.py CONFIG VM ...` | Stops the VM, checks that `open_vm` starts it and `close_vm` stops it, and starts it again at the end. One per platform, because each stops a VM its own way; the first lines of each say what it takes |
| `mcp-server/tests/e2e/proxmox/over_ssh.py USER@NODE REMOTE-CONFIG VM` | Starts vmmcp on a Proxmox node over SSH, as an MCP client elsewhere would, and runs a few tools |
| `mcp-server/tests/e2e/security.py CONFIG VM [VM ...]` | The limits that protect the token and the host: an answer over `max_file_bytes` is refused on the entry's channel; a Linux guest tools request is in a folder nobody else can enter; a caller without the token gets 401 and is cut off. Test guests only |
| `mcp-server/tests/e2e/stream_rules.py ENDPOINT TOKEN_FILE` | No server: sends frames by hand to a serial socket, pipe or vsock port. A frame with a bad token must not end the command that is running; on vsock, silent connections are closed after 10 seconds |
| `mcp-server/tests/e2e/openwrt/run.sh DIR AGENT_DIR [KIND]` | Boots OpenWrt for MIPS in QEMU, has it install the agent with `install.sh`, and runs `smoke.py` against it. Linux, no root. See [embedded.md](embedded.md#testing) |
| `mcp-server/tests/e2e/slow_serial.py ENDPOINT TOKEN_FILE [BAUD ...]` | Puts a simulated serial line of each speed in front of a Linux agent, and runs commands and files of 20 and 100 KB through it |
| `vm-agent/install_guest_test.ps1` | Run elevated inside a Windows test guest, beside `install.ps1`: the installer refuses a config folder that an ordinary user owns or that is a link, and a first install makes it for SYSTEM, Administrators and the service only |

`security.py`, `stream_rules.py` and `install_guest_test.ps1` are recorded in [the Proxmox guide](proxmox.md#security-checks); `security.py` also ran
on the VMware and VirtualBox Linux guests.

## Speed

Time for a 1 MiB `put_file` and `pull_file`, from each guide. The network is always the fastest; the
others are for VMs without one.

| Platform and channel | Linux put | Linux pull | Windows put | Windows pull |
|---|---|---|---|---|
| Any platform, network | under 0.2 s | under 0.2 s | under 0.3 s | under 0.2 s |
| Hyper-V, COM2 ([a put can fail](hyperv.md#what-was-found)) | 19 s | 17 s | 19 s | 8 s |
| Hyper-V, PowerShell Direct | | | 3 s | 3 s |
| VirtualBox, COM2 | 55 to 64 s | 37 to 40 s | 61 s | 11 s |
| VirtualBox, guest control | 1 s | 1 s | 25 s | 18 s |
| VMware Workstation, COM2 | 91 s | 23 s | 92 s | 7 s |
| VMware Workstation, `vmrun` | 6 s | 5 s | 6 s | 5 s |
| Proxmox VE, serial socket | 53 s | 9 s | 63 s | 14 s |
| Proxmox VE, QEMU guest agent | 23 s | 3 s | 13 s | 2 s |

VirtualBox and VMware ran on a Windows host with Hyper-V turned on, through the Windows Hypervisor
Platform, and Proxmox's guests ran nested inside a Hyper-V VM: on bare metal all of them should be
faster. A virtio-serial port, where the platform has one, is much faster than an emulated serial port
(see the [agent's README](../vm-agent/README.md#connect-a-serial-port)).
