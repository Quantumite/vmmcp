# What is tested, and what is not

Every statement about vmmcp here is one of three kinds:

- **Tested**: it ran on that system and passed. The link leads to the evidence.
- **Expected**: nobody has run it. The code is written for it, and something very close to it passed.
- **Not tested**: nobody has run it, and nothing close enough has passed to say how it would go.

If you run something from the last two lists, please
[say how it went](https://github.com/Quantumite/vmmcp/issues/new?template=platform_report.yml), whether
it worked or not.

## Tested

| What | How | Evidence |
|---|---|---|
| Hyper-V, VirtualBox 7.2, VMware Workstation 17.5, Proxmox VE 9.3 | By hand: an Ubuntu 24.04 and a Windows Server 2025 guest on each, every channel, start and shutdown, both installers | [Hyper-V](hyperv.md), [VirtualBox](virtualbox.md), [VMware](vmware.md), [Proxmox](proxmox.md) |
| KVM/QEMU through libvirt | Automated suite: Ubuntu 24.04 on x86-64, every channel, a 9p shared folder, start, shutdown, restarts and crashes; an emulated ARM64 guest over its channels | `mcp-server/tests/e2e/test_guest.py` |
| vsock | Linux guests: under Proxmox, and by the suite with the kernel's own host side | [Proxmox](proxmox.md#security-checks), `test_vsock.py` |
| The limits that protect the token and the host | By hand, on Proxmox with both guests; in part on the other three | [Proxmox](proxmox.md#security-checks) |
| The Windows desktop helper | By hand, on one Windows Server 2025 guest under Hyper-V | [desktop-helper.md](desktop-helper.md) |
| The server on Windows 11 and on Linux, Python 3.11 and 3.14 | CI, with imitated platform tools; by hand on Windows 11 and Debian 13 | `.github/workflows/ci.yml` |
| The agent on x86-64 Linux and Windows | CI, natively | the same |
| The agent on x86, ARMv5, ARMv7, ARM64, MIPS (all four kinds), RISC-V, ppc64le and s390x | CI, its own tests under QEMU user emulation | `vm-agent/test-arch.sh` |
| OpenWrt 25.12 on MIPS (all four kinds), without a floating point unit | By script, **in emulation**: install, upgrade, uninstall, every tool over network and serial | [embedded.md](embedded.md#testing) |
| Serial lines from 9600 to 115200 baud | By script, **with a simulated line** and a real agent: commands, and 100 KB each way | [embedded.md](embedded.md#slow-lines) |

## Expected to work

| What | Why we think so | What could still go wrong |
|---|---|---|
| Other Linux distributions with systemd, such as Debian, Fedora and RHEL | The agent is one static program; `install.sh` uses only systemd and common tools | SELinux could refuse the service |
| Windows 10 and 11, and Windows Server 2019 and 2022, as guests | The agent's tests pass on Windows 11, and the whole set on Server 2025 | The installer and the service were not run there |
| Windows guests on KVM through libvirt | The same guest agent and calls passed with Windows under Proxmox | `virsh` quoting of Windows paths |
| Proxmox VE 8 | The API calls are the same | The API role has another name for one privilege, as [the guide](proxmox.md) says |
| VMware Workstation on a Linux host | `vmrun` takes the same arguments; finding it there is tested with imitations | |
| VMware and VirtualBox on a Windows host without Hyper-V | The same programs, and faster guests | |
| Shared folders of VMware, VirtualBox and Hyper-V (SMB) | A 9p folder passed, and the rest of the code does not know the kind | File times, sharing locks, and folders that show new files late |
| `platform = "unmanaged"` for cloud machines and physical computers | It is only the network or pipe channel, which passed everywhere | |
| OpenWrt on ARM or x86, and older OpenWrt versions | The installer step is the same on every processor, and each binary passed its own tests | An older system may lack a tool that `install.sh` calls |
| ARMv6, such as the first Raspberry Pi and the Zero | It runs ARMv5 programs, and that build passed on an ARMv5 processor in emulation | |
| A device with 64 MB of memory | The agent used 15 MB at most | Other programs on it may need the rest |
| MCP clients other than Claude Code and the Python SDK's, which ran the tests | The server speaks plain MCP over stdio | A client's own time limit for long calls |
| A USB serial adapter behind `ser2net` or `socat` | They offer the TCP port that the simulated line also offers | Lost bytes: see below |

## Not tested at all

- **Any real device.** Everything about embedded systems comes from emulation.
- **A real serial line**, which can lose or change bytes. The checksum finds that and the request fails,
  but how often it happens, nobody has measured.
- **Vendors' kernels and systems** on routers, cameras and boards. Go needs Linux 3.2 (4.8 on
  little-endian MIPS64); the oldest kernel that the agent ran on here is 5.15.
- **Flash storage**: how slow an install is there, and a power cut in the middle of one.
- **Keeping the agent through an OpenWrt firmware update.**
- **Linux without systemd or OpenWrt**, such as Alpine. `install.sh` installs the agent there and then
  says that you must start it yourself.
- **Windows on ARM64**, as guest or host: the agent is only built for it.
- **macOS as the server's computer, and VMware Fusion.** The code knows where Fusion keeps `vmrun`.
- **Hyper-V sockets**: not written. **A Hyper-V COM port without an elevated server**: not tried.
- **A Proxmox cluster** of more than one node, and `pipe` there as a user other than root.
- **Microcontrollers and real-time systems** cannot run the agent, so they are not a gap to fill.

## Which version each result is from

A result belongs to the version it ran with, which the guides name, and most were not repeated after every
change. Run again with what is under "Unreleased" in the [changelog](../CHANGELOG.md):

| What | Result |
|---|---|
| Serial port, all tools, 1 MiB each way: both guests on Proxmox, both on VirtualBox, Linux on VMware | pass, at the [same speed](README.md#speed) as before. VirtualBox's Windows guest kept its older agent |
| Upgrade with `install.sh` on the Linux guests of Proxmox, VirtualBox and VMware, and with `install.ps1` on the Windows guest of Proxmox | pass, accounts and settings kept |
| OpenWrt on all four kinds of MIPS, the agent's tests on eleven processors, simulated serial lines | pass |
| Hyper-V, both guests: all tools and `security.py` over the network, COM2 and, on Windows, PowerShell Direct | pass, except that **about a third of the 1 MiB puts over COM2 failed**. The 0.2.1 server fails in the same way: [what is known](hyperv.md#what-was-found) |
| Hyper-V's start and shutdown, the libvirt suite and its vsock test, VMware's Windows guest, `security.py` elsewhere | **not run again** |
