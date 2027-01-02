# Changelog

What changed in each release, for people who use vmmcp. The server and the agent share one version
number. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/): before 1.0, a minor version may change the protocol or the
config file.

## [Unreleased]

### Added

- Embedded Linux devices, experimental and tested in emulation only: [docs/embedded.md](docs/embedded.md).
  - Agent builds for MIPS (32 and 64 bit, both byte orders) and for ARMv5 and ARMv6. None of them
    needs a floating point unit. `vm-agent-linux-arm` is ARMv7, as before.
  - `install.sh` works on OpenWrt, and picks the right MIPS binary by itself.
- Server: `platform = "unmanaged"`, for a machine with no hypervisor that the server can ask, such as a
  device or a cloud server.
- Agent: `init -tls-names`, and `install.sh --tls-names`, make the certificate valid for more addresses
  or names, such as the one in front of a forwarded port.

- [docs/testing.md](docs/testing.md): what is tested, what should work, and what nobody has tried.

### Changed

- Both sides fit the size of each part to the speed of a serial line, without a setting. Files over 64 KiB
  and large command output now work from 9600 baud up; they failed below about 38400. Older versions
  still work on the other side, but what they send themselves still fails on a slow line.

### Fixed

- Agent: a file that got shorter while it was pulled over a pipe or serial port arrived short, as if it
  were complete. The pull now fails.
- Agent: on a machine whose clock is far behind, `init` made a certificate that had already expired.
- Server: on a Linux Python without vsock support, such as some that uv downloads, the error for a vsock
  endpoint said that the server was not on Linux.
- `install.sh`: an upgrade that runs out of room no longer leaves half a binary behind.

## [0.2.1] - 2027-01-01

Security fixes in the server, the agent and the Windows installer, and Proxmox VE is now tested with
real Linux and Windows guests. **Upgrade the server and every agent, and run `install.ps1` again on
Windows guests**: several fixes are in the agent alone. A 0.2.0 server works with 0.2.1 agents and the
other way round, so they need not change at the same moment.

### Added

- [docs/proxmox.md](docs/proxmox.md): setting up Proxmox VE with a Linux and a Windows guest, with the
  server on another computer or on the node (also over SSH), the smallest API role, and what was
  tested. It passed over every channel with no changes. Proxmox moves from experimental to tested.
- [docs/README.md](docs/README.md) indexes the platform guides, says what a pass means, and has one
  table of speeds for every platform. The Windows desktop helper's test history moved to
  [docs/desktop-helper.md](docs/desktop-helper.md). The smoke test client is now
  `mcp-server/tests/e2e/smoke.py`.

### Fixed

- Server: a command's result is no longer refused because `max_file_bytes` is set low. That limit is
  for files; other answers may be 16 MiB at least.
- Agent: an unknown operation is 400 over HTTP too, as over a serial port or vsock (it was 404, which
  means a missing file or handle), and a `close` body over 4 MiB is 413 over a stream too (it was a
  confusing 400). `protocol/PROTOCOL.md` now says so.

### Security

- Server: a guest tools request, which holds the token, was a file that every user of a Linux guest
  could read while it existed, on KVM and Proxmox: the QEMU guest agent makes files with mode 0666.
  On VMware and VirtualBox it was in `/tmp` with whatever mode the login's umask gave. Requests now
  go into a folder that the server makes for the guest login alone: `/root/.vmmcp` through the QEMU
  guest agent, and `.vmmcp` in the login's home folder on VMware and VirtualBox. Where that folder
  cannot be made, the request fails and says to set `guest_temp_dir`; it never falls back to `/tmp`.
  A VMware or VirtualBox guest login therefore needs a home folder, or `guest_temp_dir`.
- Server: an agent's answer is now cut off at `max_file_bytes` on every channel while it arrives. A
  guest could send an answer without end and fill the host's memory, or its disk through guest
  tools: `vmrun` and `VBoxManage` are now stopped while they copy, and PowerShell Direct asks for
  the size first. Stopping `VBoxManage` is not enough, since the VM's own process goes on writing
  the file, so the server closes that copy's guest session as well. An answer that the agent
  compressed is refused, since unpacking it had no limit; so is a stream answer made of empty
  frames, which never reached the limit (`protocol/PROTOCOL.md` now forbids them).
- Server: when the MCP client cancels a call, the request is still deleted in the guest, and a
  VirtualBox copy is still stopped. The cancel used to stop that cleanup too, so a guest tools
  request, which holds the token, could stay in the guest. On Hyper-V the same now happens after a
  timeout.
- Agent: `oneshot` deletes request and answer files that are more than a day old from the folder it
  works in. A host that gave up never fetched its answer, which the agent could still write later.
- Server: what a platform's tool prints is read up to 64 MiB, and the tool is then stopped.
  `VBoxManage guestcontrol run` passes on what a program in the guest prints, without end if the
  guest wants. An answer of the QEMU guest agent that is not what the server expects is now an
  error that says so, and one that arrives in endless small parts is stopped.
- Agent on Linux: `put` sets the new file's owner and mode on the open file, not by name. Someone who
  may write to the destination folder could swap the temporary file for a link, and an agent that runs
  as root then changed the mode and owner of the file the link led to.
- Agent on Windows: `install.ps1` makes `%ProgramData%\vm-agent` with its access list already set,
  and stops if the folder, or anything in it, belongs to someone who is not an administrator. Any
  user could make that folder before the first install and keep the right to read the token. Every
  install also gives the folder to the Administrators group and writes its access list whole, so
  nothing that was added to the list earlier stays.
- Agent: a frame with a bad token no longer ends the request in progress on a serial port, pipe or
  vsock. The token is checked first and nothing else changes (`protocol/PROTOCOL.md`, rule 3).
- Agent: a vsock connection that sends no request with the right token within 10 seconds is closed,
  and when all 32 are open, the one that has waited longest without the token gives way to a new
  one. 32 silent connections, which any user of the host could open, used to keep the real host out.
- Agent: a request without the token gets its 401 at once and the connection is closed, also when it
  announced a body and never sent one.
- Releases: the package check (twine) runs from `uv.lock` in a job of its own, setuptools and uv are
  pinned, and the job that signs the attestations runs nothing but the signing. The signing and
  release jobs take the built files by the ids that the build jobs got, so a later job cannot put
  other files in their place under the same name. A tag is released only if CI passed for its
  commit as the head of `main`: the release's own jobs test less than CI does.

## [0.2.0] - 2027-01-01

Hyper-V, VirtualBox and VMware Workstation are now tested with real Linux and Windows guests, and the
server finds their tools by itself. **Upgrade the server and every agent together**: the stream limits
changed on both sides, and Windows agents need `install.ps1` run again for the token fix below.

### Added

- Windows: the desktop helper, with `install.ps1 -Desktop`. `run_command` with `session: "desktop"`
  runs a command as the signed-in user, on their screen; `detach` keeps a program open and returns a
  handle; `list_desktop` and `close_program` show and close those programs. It is off unless
  installed, because whoever holds the token can then act as any user who signs in.
- The agent logs a warning when it drops a damaged or incomplete frame.
- [docs/vmware.md](docs/vmware.md): setting up VMware Workstation with a Linux and a Windows guest,
  and what was tested. It passed over every channel with no changes. VMware moves from experimental
  to tested.
- [docs/virtualbox.md](docs/virtualbox.md): setting up VirtualBox with a Linux and a Windows guest,
  and what was tested. VirtualBox moves from experimental to tested.
- [docs/hyperv.md](docs/hyperv.md): setting up Hyper-V with a Linux and a Windows guest, and what was
  tested. Hyper-V moves from experimental to tested.

### Changed

- Streams (serial ports, pipes, vsock) wait longer before giving up: 15 seconds of silence inside a
  frame instead of 2, and 30 seconds for an ack instead of 10. VirtualBox's COM port pauses for
  seconds at a time. Server and agent must both be this version for large uploads over VirtualBox.

### Fixed

- The platforms' tools are found without being configured. `vmrun` was not found after a normal
  VMware install, whose installer puts only its `bin` folder on PATH, and neither was `VBoxManage`. The
  server now looks on PATH, in the registry (Windows), and in the usual install folders, also when the
  MCP client starts it without PATH. Hyper-V uses Windows PowerShell by its full path. A setting that
  names a missing program says so, `vmmcp --check` shows every tool it found, and `list_vms` shows a
  problem on each VM whose tool is missing.
- VirtualBox: `guest_tools` failed at the first call on VirtualBox 7.2, which refuses
  `copyfrom --target-directory` into an existing folder and its own `rm --force`.
- VirtualBox: uploads over a COM port larger than about 256 KiB failed; see Changed.
- VirtualBox: `on_close = "shutdown"` left a Windows guest running, because Windows Server ignores
  the ACPI power button at the logon screen. The server now shuts down through Guest Additions
  (`controlvm shutdown`), and presses the power button only if that fails.
- Hyper-V: `start_on_open`, `on_close` and PowerShell Direct failed with "Value cannot be null" when an
  MCP client started the server without `COMPUTERNAME` in its environment. The server now adds it.
- Windows agent: uploads over a COM port lost bytes, because the serial driver's default input buffer
  overflowed. The agent now asks for a 1 MiB buffer.
- A COM-port pipe that only administrators may open now says so, instead of "Is the VM running?", and a
  Hyper-V permission error says how to get the rights.
- Windows agent: every service running as LocalService could read the agent's token, also when the
  agent ran as LocalSystem, and so act as SYSTEM through it. The service now has its own SID
  (`NT SERVICE\vm-agent`), and only that, SYSTEM and administrators may read its folder. Run `install.ps1` again to upgrade.
- Windows agent: a command that timed out because it waited on a dialog nobody could see now says so,
  with `open_windows`: each window's program, title, text and buttons.

## [0.1.0] - 2026-12-31

The first release.

### Added

- MCP server with `list_vms`, `open_vm`, `close_vm`, `run_command`, `run_code`, `put_file` and
  `pull_file`.
- VM agent for Linux (x86-64, ARM64, 32-bit ARM, x86, RISC-V) and Windows (x86-64, ARM64), with an
  installer for each.
- Channels: network (HTTPS), serial port and virtio-serial, named pipe, Unix socket, vsock, and the
  platform's guest tools.
- Platforms: KVM/QEMU through libvirt, tested with real guests. Proxmox VE, Hyper-V, VMware
  Workstation and VirtualBox, tested only against imitations so far.
- `start_on_open` and `on_close` to start and shut down VMs, and a shared folder for faster file
  copies.
- `vmmcp --version`.
- Releases with ready-made agent binaries, checksums and build provenance attestations, and the server
  on PyPI.

[Unreleased]: https://github.com/Quantumite/vmmcp/compare/v0.2.1...HEAD
[0.2.1]: https://github.com/Quantumite/vmmcp/releases/tag/v0.2.1
[0.2.0]: https://github.com/Quantumite/vmmcp/releases/tag/v0.2.0
[0.1.0]: https://github.com/Quantumite/vmmcp/releases/tag/v0.1.0
