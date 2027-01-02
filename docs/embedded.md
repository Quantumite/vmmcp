# Embedded Linux devices

The agent runs on small Linux devices such as routers and boards, MIPS included, and the server reaches
them like a VM, over the network or a serial port. **Experimental: tested in emulation only, never on a
real device.** [testing.md](testing.md) sorts what was tested, what should work and what nobody has tried.
If you try a device, please
[say how it went](https://github.com/Quantumite/vmmcp/issues/new?template=platform_report.yml), with the
device, its kernel (`uname -a`) and its memory.

## What a device needs

| | |
|---|---|
| System | Linux with an MMU, kernel 3.2 or later (4.8 on little-endian MIPS64), `/bin/sh` and `/proc`. Microcontrollers and real-time systems cannot run it |
| Storage | 7 to 9 MB for the agent, and as much again for a moment during an upgrade |
| Memory | The agent used 15 MB at most in the test below, which moves files of 1 MiB |
| Installer | systemd, or OpenWrt. Elsewhere `install.sh` installs the agent and says what your system must start at boot |

| Processor | File |
|---|---|
| MIPS, 32 bit | `vm-agent-linux-mips` (big-endian), `vm-agent-linux-mipsle` (little-endian) |
| MIPS, 64 bit | `vm-agent-linux-mips64`, `vm-agent-linux-mips64le` |
| ARMv5 and ARMv6 | `vm-agent-linux-armv5` |
| ARMv7 | `vm-agent-linux-arm`. Without a VFPv3 floating point unit: the `armv5` file, renamed to `vm-agent` |
| ARM64, RISC-V, x86 | the same files as for a VM |

`uname -m` does not tell the two MIPS byte orders apart. To see which one a device has:

```sh
dd if=/bin/sh bs=1 skip=5 count=1 2>/dev/null | hexdump -C   # 01 is little-endian, 02 is big-endian
```

Or copy both files: `install.sh` takes the right one. The MIPS and ARMv5 builds need no floating point
unit. Build programs for such a device the same way, for example with `GOMIPS=softfloat`.

## Install on OpenWrt

Copy `install.sh` and the binary into one folder on the device, `/tmp` for example, and run as root:

```sh
sh install.sh --full-control --listen 192.168.1.1:8765
```

- **`--full-control` is required.** OpenWrt has no tool to make the limited account that the agent uses
  elsewhere, and its service runs as root. Whoever holds the token then controls the device.
- **Addresses.** The certificate is valid for the `--listen` address alone. If the host reaches the
  device by another address or a name, such as a forwarded port, add `--tls-names 203.0.113.7,router.lan`.
- **The clock.** A device without a battery may think it is 1970. The certificate is made so that the
  host accepts it all the same.
- **The token.** Each device needs its own: never put an installed agent into an image that goes onto
  several. On a kernel older than 3.17, a token made right after the first boot may be guessable,
  because the kernel has gathered little randomness by then. On another Linux computer, run
  `vm-agent init -dir router -listen 192.168.1.1:8765` instead, and copy that folder to `/etc/vm-agent` on
  the device before you run `install.sh`.
- **Firmware updates** remove the agent. To keep it, add `/etc/vm-agent/`, `/usr/local/bin/vm-agent`,
  `/etc/init.d/vm-agent` and `/etc/rc.d/S95vm-agent` to `/etc/sysupgrade.conf`, if the device has the
  memory to hold them during the update. This was not tested.

Upgrade by running `sh install.sh` again, and remove with `--uninstall`. The log is `logread -e vm-agent`.

## The server's side

```toml
[vms.router]
platform = "unmanaged"           # no hypervisor that this server can ask
guest_os = "linux"
token_file = "~/.config/vmmcp/router.token"     # /etc/vm-agent/token on the device

[vms.router.channel]
type = "network"
url = "https://192.168.1.1:8765"
ca_file = "~/.config/vmmcp/router.pem"          # /etc/vm-agent/cert.pem on the device
```

`unmanaged` also fits a cloud machine or a physical server. It has no `start_on_open`, no
`on_close = "shutdown"` and no `guest_tools`.

## Over a serial port

The agent needs a port that nothing else uses. Most devices have one port, and it is the console: use
the network there. With a second port:

- Delete its line from `/etc/inittab` and restart. OpenWrt puts a login on every port of some boards.
  `install.sh` refuses a port that still has one, and the port with the kernel's messages.
- The server cannot open `/dev/ttyUSB0` or `COM3` itself. Let a program such as `ser2net` or `socat`
  turn the port into a TCP port, raw, 8 data bits, no flow control, and use
  `endpoint = "tcp:127.0.0.1:PORT"`. Keep it on `127.0.0.1`: whoever connects can also read what passes,
  the token included.
- Set the speed with `serial_baud` in the agent's `config.json` (115200 unless you change it; 9600 is the
  least) and give the bridge the same one.

A real serial line can lose bytes. The request then fails, and is not repeated by itself.

### Slow lines

Files of any size work from 9600 baud up. Both sides send small parts on a slow line and large ones on a
fast line, and find out which by timing them, so there is nothing to set.

| Speed | Command | 20 KB, either way | 100 KB put | 100 KB pull |
|---|---|---|---|---|
| 115200 | under 0.1 s | 1.8 s | 9 s | 9 s |
| 38400 | 0.1 s | 5 s | 27 s | 27 s |
| 19200 | 0.2 s | 11 s | 54 s | 54 s |
| 9600 | 0.4 s | 22 s | 110 s | 110 s |

Measured with `mcp-server/tests/e2e/slow_serial.py`, which puts a simulated line in front of a real agent.
A large file takes minutes, and your MCP client may have a time limit of its own for a tool call.

Versions up to 0.2.1 always send parts of 64 KiB, which fail below about 38400 baud. Whoever sends
decides: with an old agent, pulls and large command output fail on a slow line; with an old server, puts
and long commands do. So upgrade both.

## Testing

| What | Result |
|---|---|
| The agent's own tests, emulated: `mips`, `mipsle`, `mips64`, `mips64le`, `armv5`, `arm`, `arm64`, `riscv64`, `386`, `ppc64le`, `s390x` | pass; CI runs them for every pull request |
| Serial lines from 9600 to 115200 baud, simulated | pass: [Slow lines](#slow-lines) |
| OpenWrt 25.12.7 on QEMU's MIPS board, 128 MB, processors without a floating point unit | see below |

| | `be` (`mips`) | `le` (`mipsle`) | `be64` (`mips64`) | `le64` (`mips64le`) |
|---|---|---|---|---|
| Installer, 13 checks | pass | pass | pass | pass |
| Smoke test, network and serial, 17 checks | pass | pass | pass | pass |
| Agent's memory, at most | 13.5 MB | 13.5 MB | 14.5 MB | 14.2 MB |
| 1 MiB put and pull, network | 1.7 s, 0.3 s | 1.5 s, 0.2 s | 0.2 s, 0.2 s | 1.7 s, 0.2 s |
| 1 MiB put and pull, serial | 6.5 s, 0.9 s | 6.6 s, 0.8 s | 7.0 s, 0.8 s | 6.8 s, 0.8 s |

The times are those of an emulator on a fast computer, whose serial port has no real speed.

To run the OpenWrt test, on Linux, with `curl`, `cpio` and `qemu-system-mips` installed:

```sh
(cd vm-agent && ./build.sh)
(cd mcp-server && uv sync)
mcp-server/tests/e2e/openwrt/run.sh ~/vmmcp-openwrt vm-agent be    # or le, be64, le64
```

It downloads OpenWrt's image (24 MB, checked against OpenWrt's checksums), boots it, and lets the device
install the agent with `install.sh`: what must be refused is refused, the first install happens with the
clock in 1970, then an upgrade, an upgrade without room, and an uninstall. Then the
[smoke test](README.md#the-test-clients) runs over the network and a serial port.

With 64 MB this test runs out of memory, since it keeps the whole system and several copies of the agent
in memory. That says nothing about a device that has them in flash. What emulation cannot show at all is
listed in [testing.md](testing.md#not-tested-at-all).

## Where help is wanted

- A report from a real device.
- Opening a serial port of the host without a bridge, in `frames.connect`.
- Other init systems in `install.sh`, each with an emulated system that tests it.
