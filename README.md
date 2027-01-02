# vmmcp

**Push a program into a virtual machine, test it, and pull the results back, with an LLM on your host
driving the analysis.**

[![CI](https://github.com/Quantumite/vmmcp/actions/workflows/ci.yml/badge.svg)](https://github.com/Quantumite/vmmcp/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/vmmcp)](https://pypi.org/project/vmmcp/)
[![Python](https://img.shields.io/pypi/pyversions/vmmcp)](https://pypi.org/project/vmmcp/)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue)](LICENSE)

<!-- A short recording goes here: an assistant opening a VM, running something and pulling a file. -->

Testing a program from the host inside a guest usually means juggling `vmrun`, guest tools or SSH:
a different tool, login and set of quirks for every platform, and none of it made for an LLM to drive.
vmmcp replaces them with one small set of tools that work the same way on every platform: open a VM by
name, push a program in, run it, and pull the results out. Each VM's entry in one config file decides
how the tools reach it, what they may do and how long they may take, so the LLM stays on your host
and does the analysis there.

vmmcp is an [MCP](https://modelcontextprotocol.io) server. A small agent inside each VM does the work
and sends the results back. Use it to test a build on Windows from a Linux desktop, try an installer on
a clean VM, run a program on ARM, or watch what something does in a VM you can throw away.

```
LLM  <-- MCP -->  vmmcp server  <-- network, serial port, vsock or guest tools -->  vm-agent (in the VM)
```

## What the LLM gets

| Tool | What it does |
|---|---|
| `list_vms` | The VMs it may use, their platforms, and which are open |
| `open_vm`, `close_vm` | Connect and disconnect; can also start and shut down the VM |
| `run_command` | A shell command, with exit code, stdout, stderr and a timeout |
| `run_code` | Source code for an interpreter such as `python3` or `powershell` |
| `put_file`, `pull_file` | Copy files in and out, checked by SHA-256 |
| `list_desktop`, `close_program` | Windows guests: the signed-in users, and the programs opened on their screen |

It reaches the agent over whatever the VM has: HTTPS, a serial port or virtio-serial, a named pipe,
vsock, or the platform's own guest tools when the VM has neither network nor serial port.

## Quick start

**1. Install the agent in the VM.** Download `install.sh` (Linux) or `install.ps1` (Windows) and the
binary for the VM's processor from [Releases](https://github.com/Quantumite/vmmcp/releases) into one
folder in the VM, then:

```sh
sudo sh install.sh --listen 192.168.122.10:8765
```

The agent's token and certificate are then in `/etc/vm-agent/` (`C:\ProgramData\vm-agent\` on
Windows). Copy both to the host over a channel you trust. The
[agent's README](vm-agent/README.md#install) has the Windows command and every other channel.

**2. Install the server on the host,** with Python 3.11 or later:

```sh
pipx install vmmcp        # or: uv tool install vmmcp
```

**3. Describe the VM** in a `vms.toml` file:

```toml
[vms.ubuntu]
platform = "kvm"                 # or proxmox, hyperv, vmware, virtualbox, unmanaged
guest_os = "linux"
ref = "ubuntu"                   # the platform's name for the VM
token_env = "UBUNTU_TOKEN"       # the environment variable that holds the agent's token

[vms.ubuntu.channel]
type = "network"
url = "https://192.168.122.10:8765"
ca_file = "/home/me/vmmcp/ubuntu.pem"
```

Then check it with `vmmcp --config vms.toml --check`. It also shows where it found the tool each
configured platform needs (`vmrun`, `VBoxManage`, PowerShell for Hyper-V, `virsh`), which you need not
configure.
[`vms.example.toml`](mcp-server/vms.example.toml) shows every platform and channel.

**4. Add it to your MCP client.** Most clients take this:

```json
{
  "mcpServers": {
    "vms": {
      "command": "vmmcp",
      "args": ["--config", "/home/me/vmmcp/vms.toml"],
      "env": {"UBUNTU_TOKEN": "..."}
    }
  }
}
```

Now ask your assistant something like *"Open ubuntu, clone the repository there, run the tests and
tell me what fails."*

## Platforms

| Platform | Status |
|---|---|
| KVM/QEMU through libvirt, on Linux | **Tested** with real Linux guests on x86-64 and ARM64, over every channel |
| Proxmox VE | **Tested** with a Linux and a Windows guest, over every channel: [setup and results](docs/proxmox.md) |
| Hyper-V | **Tested** with a Linux and a Windows guest, over every channel: [setup and results](docs/hyperv.md) |
| VMware Workstation | **Tested** with a Linux and a Windows guest, over every channel: [setup and results](docs/vmware.md). Fusion not yet |
| VirtualBox | **Tested** with a Linux and a Windows guest, over every channel: [setup and results](docs/virtualbox.md) |
| Devices and other machines without a hypervisor | **Experimental.** OpenWrt on MIPS, in emulation only: [setup and results](docs/embedded.md) |

Each guide has the setup, what passed and what was found; [docs/README.md](docs/README.md) lists them,
with one table of speeds. The agent runs on Linux (x86-64, ARM64, 32-bit ARM, x86, RISC-V, MIPS) and
Windows (x86-64, ARM64). The server runs on Linux and Windows.

[docs/testing.md](docs/testing.md) sorts everything into tested, expected to work, and never tried. In the
last two groups are VMware Fusion, Proxmox VE 8, Windows guests on KVM, macOS hosts and every real
embedded device. If you try one, please
[say how it went](https://github.com/Quantumite/vmmcp/issues/new?template=platform_report.yml), whether
it worked or not.

## Safety

This gives an LLM a shell on your virtual machines, and anyone who holds a VM's token can run commands
there. Use VMs that you can afford to lose, keep tokens out of git, and read the Safety sections of
[the server's](mcp-server/README.md) and [the agent's](vm-agent/README.md) READMEs. The agent runs as a
limited account unless you install it with `--full-control` (`-FullControl` on Windows).

## The repository

| Folder | What it is |
|---|---|
| [`mcp-server/`](mcp-server/README.md) | The MCP server, in Python. Runs on the VM host or anywhere that can reach the VM |
| [`vm-agent/`](vm-agent/README.md) | The agent, in Go. One program with nothing else to install |
| [`protocol/`](protocol/PROTOCOL.md) | The message format between the two |
| [`docs/`](docs/README.md) | A setup guide and test results for each platform |

## Contributing

Bug reports, platform reports and pull requests are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md).
Report security problems privately, as [SECURITY.md](SECURITY.md) explains. Changes are listed in
[CHANGELOG.md](CHANGELOG.md).

## Licence

[MIT](LICENSE). The agent's binaries also contain Go code under the licence in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
