# Changelog

What changed in each release, for people who use vmmcp. The server and the agent share one version
number. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/): before 1.0, a minor version may change the protocol or the
config file.

## [Unreleased]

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

[Unreleased]: https://github.com/Quantumite/vmmcp/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/Quantumite/vmmcp/releases/tag/v0.1.0
