# vmmcp: an MCP server for virtual machines

<!-- mcp-name: io.github.Quantumite/vmmcp -->

Lets an LLM open a VM by name, run commands or code on it, and move files in and out. It talks
to the small VM agent in each guest, on KVM/QEMU, Proxmox, Hyper-V, VMware Workstation or VirtualBox, over the network, a serial port or pipe, or the platform's guest tools.

| Tool | What it does |
|---|---|
| `list_vms` | Names, platforms, and which are open |
| `open_vm`, `close_vm` | Connect to and disconnect from a VM by name |
| `run_command` | Shell command: exit code, stdout, stderr, timed_out, truncated |
| `run_code` | Source code for an interpreter such as python3 or powershell |
| `put_file`, `pull_file` | Copy a file in or out, checked by SHA-256. `executable` makes a program ready to run |
| `list_desktop` | Windows guests with the desktop helper: signed-in users, and the programs started with `detach` |
| `close_program` | Close one of those programs, or all: asks its windows first, then kills what is left |

`run_command` and `run_code` take `session`: `"desktop"` (or a session id) runs the command as the
signed-in user, on their screen, where the agent was installed with `install.ps1 -Desktop`.
`run_command` also takes `detach`, for a program that stays open.

## Set up

1. Install the [VM agent](https://github.com/Quantumite/vmmcp/blob/main/vm-agent/README.md) in the guest and note its token.
2. On the machine that will run this server, install it with Python 3.11 or later:
   `pipx install vmmcp` or `uv tool install vmmcp`. Either puts a `vmmcp` command on your PATH.
   From a clone of this repository, `pip install ./mcp-server` does the same.
3. Copy [`vms.example.toml`](https://github.com/Quantumite/vmmcp/blob/main/mcp-server/vms.example.toml)
   to `vms.toml`, keep the entries you need, and check it: `vmmcp --config vms.toml --check`
4. Add the server to your MCP client. For most clients:

```json
{
  "mcpServers": {
    "vms": {
      "command": "vmmcp",
      "args": ["--config", "/path/to/vms.toml"],
      "env": {"WIN_DEV_TOKEN": "..."}
    }
  }
}
```

With [uv](https://docs.astral.sh/uv/) you can skip step 2: use `"command": "uvx"` and
`"args": ["vmmcp", "--config", "/path/to/vms.toml"]`.

## Running a program on a VM

`open_vm` reports the guest's `os` and `arch`, which can differ from the host's. Send a program built for
them with `put_file` and `executable = true`, then start it with `run_command`. A program of any size goes
through `transfer_dir` with `local_file`, so that the LLM does not have to write it out as base64.

## Which channel?

| Channel | Good for | Limits | The server must run on |
|---|---|---|---|
| `network` | Everything; the fastest | Needs a network path to the VM | Anywhere |
| `pipe` | Isolated VMs: serial port, named pipe, Unix socket or vsock | One call at a time; large files are slow on a serial port | The VM host (or anywhere, with `tcp:`) |
| `guest_tools` | No network and no serial port | About a second or more per call | The VM host; for Proxmox and libvirt, anywhere |

- **KVM/QEMU** means guests that libvirt manages. `libvirt_uri` can name another host, such as
  `qemu+ssh://me@host/system`. A virtio-serial port is much faster than an emulated serial port. Some
  distributions switch off the guest agent's exec and file calls, which guest tools need.
- **Hyper-V** guest tools (PowerShell Direct) reach Windows guests only, and need a Hyper-V
  administrator. For Linux guests use a pipe or the network.
- **VMware** means Workstation or Fusion. `vmrun` takes the guest password on its command line, so
  other users of the host can see it while a call runs.
- **Proxmox** guest tools need VE 8 or later, the guest agent enabled, and an API token that may use
  the guest agent: on VE 9, `VM.GuestAgent.Unrestricted`, plus `VM.Audit` and `VM.PowerMgmt` for
  start and stop. An answer can be at most 16 MiB, so about 12 MB of file.
- **Pipes**: no login console may use the same serial port in the guest.
- **Shared folder** is only a faster road for put and pull. Files pass through it under a temporary
  name and are deleted.

## Starting and stopping VMs

By default `open_vm` and `close_vm` only connect and disconnect, and opening a VM that is off fails.
To change that for one VM, add these lines to its `[vms.NAME]` table:

```toml
start_on_open = true     # start the VM if it is off, and wait for its agent
on_close = "shutdown"    # shut it down on close, but only if open_vm started it
```

With `channel.type = "network"` or `"pipe"` on Proxmox, this also needs the `[vms.NAME.proxmox]` table.

## Safety

- The LLM can run anything the agent's user can. Give the agent a limited user where you can. Through
  guest tools, commands run as the guest tool's account instead, which is root for the QEMU guest agent.
- Tokens and passwords are kept out of tool results, errors and logs. If a command prints one, it is
  replaced with `[redacted]`. An encoded or split-up token would not be caught.
- Every tool refuses a VM that is not open. Files on this machine are off limits except `transfer_dir`.

## Defaults

1. Power is opt-in per VM, as described above.
2. If the MCP client goes away without closing, connections drop and VMs keep running.
3. Commands run in `/bin/sh` on Linux and `cmd.exe` on Windows.
4. Results over 100,000 characters are cut in the middle, and pulled files over 256 KB must go to
   `transfer_dir`. Both are settings.

## What has been tested

| | With a real guest | Imitated only |
|---|---|---|
| KVM/QEMU | Network, serial, virtio-serial, guest tools, shared folder, vsock, compiled programs, start and stop, power cut, agent crash, ARM64 guest | |
| Hyper-V | Network, COM-port pipe and start and stop with Linux and Windows guests; PowerShell Direct with Windows | |
| VirtualBox | Network, COM-port pipe, guest control and start and stop with a Linux and a Windows guest | |
| VMware Workstation | Network, COM-port pipe, guest tools and start and stop with a Linux and a Windows guest | |
| Proxmox VE | Network, serial socket (server on the node, also over SSH), guest tools and start and stop with a Linux and a Windows guest | |

The KVM guests ran under QEMU's emulation, without KVM acceleration. On Windows 11 the unit tests
pass, including a named pipe to an imitated hypervisor. The Hyper-V setup and results are in
[docs/hyperv.md](https://github.com/Quantumite/vmmcp/blob/main/docs/hyperv.md), VirtualBox's in
[docs/virtualbox.md](https://github.com/Quantumite/vmmcp/blob/main/docs/virtualbox.md), VMware's in
[docs/vmware.md](https://github.com/Quantumite/vmmcp/blob/main/docs/vmware.md), and Proxmox's in
[docs/proxmox.md](https://github.com/Quantumite/vmmcp/blob/main/docs/proxmox.md).
`CLAUDE.md` lists the test commands and what to do next on Windows.

## Extending

`providers.py` starts and stops VMs and `channels.py` carries requests. Each has a small interface and a
table at the bottom to add to. The protocol with the agent is in
[`protocol/PROTOCOL.md`](https://github.com/Quantumite/vmmcp/blob/main/protocol/PROTOCOL.md).
