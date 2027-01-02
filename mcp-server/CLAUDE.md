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
| `vmmcp/locate.py` | Finds `vmrun`, `VBoxManage`, PowerShell and `virsh` when the config names none |
| `vmmcp/libvirt.py`, `proxmox.py` | The calls those two platforms need |
| `vmmcp/config.py` | The TOML file. Rejects unknown settings |

## Rules

- A command must never run twice. Retry only what was never sent, or `health`.
- Tokens and passwords never go into results, errors, logs or a public process list. Pass values to
  scripts through the environment or stdin, never by building script text.
- Raise `VmError` for failures the LLM should read. Anything else reaches it as a bare "Error executing tool".
- The guest is not trusted: see `_read_plain` for the shared folder, and `MAX_ANSWER` for how much
  of an agent's answer is read, and `_copy_out` for one that guest tools copy. A guest tools request
  holds the token: see `_private_dir`.
- Never assume that the guest has the host's OS or processor.
- Run a platform's tool through `locate.tool`, never by a bare name: MCP clients may drop PATH.
- Temporary files are always deleted, on failure too. Cleanup that awaits goes inside
  `with procs.cleanup(seconds):`. An MCP client that cancels a call cancels every await in it,
  also in a `finally`.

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
Windows 11 with Python 3.14 (36 passed, 16 skipped). CI runs them on Linux and Windows for every push and
pull request (`../.github/workflows/ci.yml`), along with the hooks, ty, the agent's tests and linters,
the real-agent tier and the Hyper-V scripts.

## Tested platforms

Hyper-V is tested with real Linux and Windows guests: `../docs/hyperv.md` has the setup, results and what
is still open. The MCP clients used for every platform are in `tests/e2e/` (see `../docs/README.md`). Hyper-V's lessons apply to the others:
MCP clients may start the server with a short environment, and a Windows guest's COM port needs the
agent's large input buffer. `tests/e2e/security.py` and `stream_rules.py` check the limits that protect
the token and the host on real guests, and `../vm-agent/install_guest_test.ps1` the Windows installer.

VirtualBox is tested with real Linux and Windows guests: `../docs/virtualbox.md`, and
`tests/e2e/virtualbox/`. Its COM port pauses for seconds, which is why the stream limits are long; 7.2
needed changes to the copy and `rm` arguments of `guestcontrol`; and Windows Server ignores the ACPI
power button at the logon screen, so `shutdown` goes through Guest Additions first. A `copyfrom` goes
on in the VM's process after `VBoxManage` is killed: close the guest session (`_end_copy`).

On a Windows host, a folder listing (`os.scandir`) says 0 bytes for a file that a tool still has open:
ask for the file itself (`_folder_size`). And asyncio does not see a program end while one of its
pipes is full and unread: empty the pipes after a kill (`procs._end`).

VMware Workstation is tested with real Linux and Windows guests: `../docs/vmware.md`, and
`tests/e2e/vmware/`. Nothing needed changing; `vmrun stop soft` goes through VMware Tools, so Windows
shuts down from the logon screen.

Proxmox VE is tested with real Linux and Windows guests, with the server on another computer and on
the node (also over SSH): `../docs/proxmox.md`, and `tests/e2e/proxmox/`. Nothing needed changing. The
smallest API role is in that doc. The serial sockets are root's, on the node. A nested Windows guest needs UEFI and the no-prompt boot image.

`../docs/testing.md` sorts everything into tested, expected and never tried. Keep it true: move a line
there when you run something, and say what was not run again after a change.

Slow serial lines: `tests/e2e/slow_serial.py` simulates one in front of a real agent. Give parallel runs
different speeds or agents, and repeat it after a change to `frames.py` or the agent's `stream.go`.

Embedded devices (MIPS, ARMv5, OpenWrt) are tested in QEMU only: `../docs/embedded.md`, and
`tests/e2e/openwrt/run.sh`, which needs no root. `../vm-agent/test-arch.sh` runs the agent's tests on
each processor, with QEMU 8: 6.2 crashes Go programs. Name a processor without a floating point unit,
or a wrong build passes.

## Next: ideas measured on Proxmox, not built

- Proxmox `guest_tools`: send a small request as `exec` stdin (`input-data`, about 60,000 characters at
  most) and read the answer from `exec-status` stdout: one call of about 0.4 s instead of four, about
  1.9 s. Needs `oneshot -in - -out -` in the agent, so `../protocol/PROTOCOL.md` first. Keep the files
  for large answers: an 8 MB answer broke `exec-status`.
- `ProxmoxTools.PART` can be 61,440 (the measured limit of `file-write`), and `ProxmoxApi` can keep one
  HTTPS connection instead of one per call (27 ms to 14 ms).
- Optional gzip for put and pull bodies: binaries shrink to about 42%, text to 30%. Serial links and
  guest tools are limited by bytes, not by round trips.
- Easier agent installs: a `vmmcp install-agent` command that copies and runs the installer through
  each platform's guest tools, with the token made on the host and passed on stdin; `vm-agent install`
  in place of the two scripts; and a `vmmcp seed` that writes cloud-init or first-logon commands.

## Later: Hyper-V follow-ups (one future ticket)

- Hyper-V sockets are not written. They belong beside `vsock:` in `frames.connect`: Python 3.12 has
  `socket.AF_HYPERV` on Windows. The agent needs the matching listener, on Linux (`hv_sock`) and
  Windows.
- Whether Hyper-V Administrators membership, without elevation, is enough to open a COM-port pipe.
  Today the server must be elevated, and the error says so. Needs a host account in that group.
