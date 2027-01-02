# vmmcp: an MCP server for virtual machines

<!-- mcp-name: io.github.Quantumite/vmmcp -->

Lets an LLM open a VM by name, run commands or code on it, and move files in and out. It talks
to the small VM agent in each guest, on KVM/QEMU, Proxmox, Hyper-V, VMware Workstation or VirtualBox,
over the network, a serial port or pipe, vsock, or the platform's guest tools. A machine without a
hypervisor, such as a router or a cloud server, is `platform = "unmanaged"`: network or pipe only.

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
With a session, `run_command` also takes `detach`, for a program that stays open.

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
them with `put_file` and `executable = true`, then start it with `run_command`. A program of up to
100 MiB (`max_file_bytes`) goes through `transfer_dir` with `local_file`, so that the LLM does not have
to write it out as base64.

## Which channel?

| Channel | Good for | Limits | The server must run on |
|---|---|---|---|
| `network` | Everything; the fastest | Needs a network path to the VM | Anywhere |
| `pipe` | Isolated VMs: serial port, named pipe, Unix socket or vsock | One call at a time; large files are slow on a serial port | The VM host (or anywhere, with `tcp:`) |
| `guest_tools` | No network and no serial port | About a second or more per call | The VM host; for Proxmox and libvirt, anywhere |

- **KVM/QEMU** means guests that libvirt manages. `libvirt_uri` can name another host, such as
  `qemu+ssh://me@host/system`. A virtio-serial port is much faster than an emulated serial port. Some
  distributions switch off the guest agent's exec and file calls, which guest tools need.
- A guest tools request is a file in the guest for a moment, and it holds the token. On Linux guests
  it goes into a folder that the server makes for the guest login alone (mode 700): `/root/.vmmcp`
  through the QEMU guest agent (KVM, Proxmox), which makes every file readable by all users, and
  `.vmmcp` in the login's home folder (`/home/NAME`, or `/root`) on **VMware and VirtualBox**. It is
  on the disk, not in `/run`, because a large answer passes through it. Where that folder cannot be
  made, the request fails and says to set `guest_temp_dir`: name a folder that only the guest login
  can read. The answer comes back as a file too, and the copy is stopped if it
  grows past `max_file_bytes`.
- **Hyper-V** guest tools (PowerShell Direct) reach Windows guests only, and need a Hyper-V
  administrator. For Linux guests use a pipe or the network. A COM-port pipe needs the server to run
  elevated: start the MCP client as administrator.
- **VMware** means Workstation (tested) or Fusion (not tried). `vmrun` takes the guest password on its
  command line, so other users of the host can see it while a call runs.
- **Proxmox** guest tools need the guest agent enabled and an API token with the role in
  [docs/proxmox.md](https://github.com/Quantumite/vmmcp/blob/main/docs/proxmox.md#1-the-node) (tested
  on VE 9). An answer can be at most 16 MiB, so about 12 MB of file. The serial sockets are on the
  node and root's only, so the `pipe` channel needs the server there.
- **Guest tools on Hyper-V, VMware and VirtualBox** log in to the guest: `username` and a password
  (`password_env` or `password_file`). `oneshot` reads the agent's token, so that account must be root
  or in group `vm-agent` on Linux, and an administrator on Windows.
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
4. In `[server]`: results over `max_output_chars` (100,000) are cut in the middle; pulled files over
   `max_inline_bytes` (256 KiB) must go to `transfer_dir`; files over `max_file_bytes` (100 MiB) are
   refused.
5. `open_vm` with `start_on_open` waits `ready_timeout_s` (120) for the agent: raise it for a slow VM.
6. The config file is `--config`, else `$VMMCP_CONFIG`, else `vms.toml` in the current folder.

## What has been tested

Proxmox, Hyper-V, VMware Workstation and VirtualBox, each with a real Linux and a real Windows guest over
every channel it has, and KVM/QEMU with Linux guests. Embedded devices are tested in emulation only.
[docs/testing.md](https://github.com/Quantumite/vmmcp/blob/main/docs/testing.md) lists what is tested,
what should work and what nobody has tried, and
[docs/](https://github.com/Quantumite/vmmcp/blob/main/docs/README.md) has the setup and results for each
platform. The test commands are in
[CONTRIBUTING.md](https://github.com/Quantumite/vmmcp/blob/main/CONTRIBUTING.md).

## Extending

`providers.py` starts and stops VMs and `channels.py` carries requests. Each has a small interface and a
table at the bottom to add to. The protocol with the agent is in
[`protocol/PROTOCOL.md`](https://github.com/Quantumite/vmmcp/blob/main/protocol/PROTOCOL.md).
