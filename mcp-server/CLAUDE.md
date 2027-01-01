# vmmcp: notes for Claude Code

An MCP server that lets an LLM work on virtual machines through an agent in each guest. The agent is a
separate Go program in `../vm-agent`. `../protocol/PROTOCOL.md` is the only spec between the two: change
it first, then both sides. Paths and commands below are relative to this folder.

## Map

| File | Job |
|---|---|
| `vmmcp/server.py` | MCP tools. No platform knowledge |
| `vmmcp/sessions.py` | Which VMs are open; the operations; shared folder |
| `vmmcp/channels.py` | How a request reaches the agent: network, pipe, guest tools |
| `vmmcp/frames.py` | Stream frames, and opening pipes, sockets and vsock (`connect`) |
| `vmmcp/providers.py` | Start, stop and state of a VM, per platform |
| `vmmcp/libvirt.py`, `proxmox.py` | The calls those two platforms need |
| `vmmcp/config.py` | The TOML file. Rejects unknown settings |

## Rules

- A command must never run twice. Retry only what was never sent, or `health`.
- Tokens and passwords never go into results, errors, logs or a public process list. Pass values to
  scripts through the environment or stdin, never by building script text.
- Raise `VmError` for failures the LLM should read. Anything else reaches it as a bare "Error executing tool".
- The guest is not trusted: see `_read_plain` for the shared folder.
- Never assume that the guest has the host's OS or processor.
- Temporary files are always deleted, on failure too.

## Tests

uv manages the environment from `uv.lock`; `uv sync` once, then prefix commands with `uv run`.

| Tier | Command | Needs |
|---|---|---|
| Lint and types | `uv run ruff check` and `uv run ty check` | Nothing. Both must pass |
| Unit | `uv run pytest tests/test_vmmcp.py` | Nothing. Stub agent, imitated platform tools |
| Real agent | `VM_AGENT=/path/to/vm-agent uv run pytest tests/test_real_agent.py` | The agent's Linux binary |
| Hyper-V scripts | `PWSH=/path/to/pwsh uv run pytest -k hyperv` | PowerShell 7 on Linux; cmdlets are mocked |
| Real guest | `VMMCP_E2E=DIR AGENT_DIR=DIR uv run pytest tests/e2e` | Root, libvirt, QEMU. See `tests/e2e/conftest.py` |

`uvx prek run --all-files` from the repository root runs the hooks in `../.pre-commit-config.yaml`,
as CI does. A `# noqa` or `# ty: ignore` needs a reason after it.

For the last one, first run `tests/e2e/build_guest.sh DIR` and `tests/e2e/build_arm64.sh DIR AGENT_DIR`.
`AGENT_DIR` is the full path of `../vm-agent`, after its `build.sh` has filled `dist/`.
`test_guest.py` takes about 3 minutes. `test_vsock.py` runs a guest inside a guest and takes about 11
minutes without KVM, so run it only after changing `frames.py` or the agent's stream code.

On Windows the unit tests run a smaller set, plus a named pipe test that runs only there. They pass on
Windows 11 with Python 3.14 (21 passed, 9 skipped). CI runs them on Linux and Windows for every push and
pull request (`../.github/workflows/ci.yml`), along with the hooks, ty, the agent's tests and linters,
the real-agent tier and the Hyper-V scripts.

## Next: VMware Workstation on Windows, and Windows guests on VirtualBox

Hyper-V is tested with real Linux and Windows guests: `../docs/hyperv.md` has the setup, results and what
is still open, and `tests/e2e/hyperv/` the two MCP clients used. Hyper-V's lessons apply to the others:
MCP clients may start the server with a short environment, and a Windows guest's COM port needs the
agent's large input buffer.

VirtualBox is tested with a real Linux guest: `../docs/virtualbox.md`, and `tests/e2e/virtualbox/`. Its
COM port pauses for seconds, which is why the stream limits are long, and 7.2 needed changes to the copy
and `rm` arguments of `guestcontrol`. A Windows guest on VirtualBox is not tried yet.

Code for VMware exists in `providers.py` and `channels.py`, written from documentation and tested only
against imitations. For VMware, and for a Windows guest on VirtualBox, in this order:

1. `network` channel with a guest that has the agent. This should need no changes.
2. `start_on_open` and `on_close`: does `is_running` read the real output correctly?
3. `pipe` channel on a virtual COM port.
   - VirtualBox: `VBoxManage modifyvm NAME --uart2 0x2F8 3 --uart-mode2 server \\.\pipe\NAME`.
   - VMware: a serial port in the .vmx with `fileType = "pipe"` and `pipe.endPoint = "server"`.
4. `guest_tools` channel. Most likely to need fixing:
   - VirtualBox, Windows guest: `C:\Windows\Temp` paths through `copyto`, and `vm-agent.exe oneshot`
     started by `guestcontrol run`. On Linux both work.
   - VMware: `vmrun` paths with spaces, and the guest password on the command line (known weakness).
5. Then copy `tests/e2e` for that platform. `test_guest.py` only depends on the config file, so a new
   fixture that boots a guest and writes `vms.toml` reuses most of it.

## Later: Hyper-V follow-ups (one future ticket)

- Hyper-V sockets are not written. They belong beside `vsock:` in `frames.connect`: Python 3.12 has
  `socket.AF_HYPERV` on Windows. The agent needs the matching listener, on Linux (`hv_sock`) and
  Windows.
- Whether Hyper-V Administrators membership, without elevation, is enough to open a COM-port pipe.
  Today the server must be elevated, and the error says so. Needs a host account in that group.
