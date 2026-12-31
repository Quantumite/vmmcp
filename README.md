# vmmcp

Lets an LLM work on virtual machines. An MCP server opens a VM by name, runs commands or code on it, and
copies files in and out. A small agent inside each VM does the work and sends the results back.

```
LLM  <-- MCP -->  mcp-server  <-- network, serial port, vsock or guest tools -->  vm-agent (in the VM)
```

| Folder | What it is |
|---|---|
| [`mcp-server/`](mcp-server/README.md) | The MCP server, in Python. Runs on the VM host or anywhere that can reach the VM |
| [`vm-agent/`](vm-agent/README.md) | The agent, in Go. One program with nothing else to install, for Linux and Windows guests |
| [`protocol/`](protocol/PROTOCOL.md) | The message format between the two |

## Start

1. Download the agent for your VM, with `install.sh` or `install.ps1`, from
   [Releases](https://github.com/Quantumite/vmmcp/releases). Or build it with `vm-agent/build.sh`, which
   needs Go.
2. [Install the agent](vm-agent/README.md#install) in the VM.
3. [Set up the MCP server](mcp-server/README.md#set-up) and add it to your MCP client.

## Status

Early. KVM/QEMU on Linux is tested with real guests. Proxmox, Hyper-V, VMware Workstation and VirtualBox
have code that was tested only against imitations, and nothing has run on real Windows yet. Each part's
README lists exactly what was tested.

## Safety

This gives an LLM a shell on your virtual machines. Anyone who holds a VM's token can run commands there.
Use VMs that you can afford to lose, keep tokens out of git, and read the Safety section of both READMEs.

## Licence

[MIT](LICENSE). The agent's binaries also contain Go code under the licence in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
