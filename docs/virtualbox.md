# vmmcp on VirtualBox

How vmmcp was set up and tested on VirtualBox, with a Linux and a Windows guest. Every step below was run on
2026-12-31. Paths such as `C:\vmmcp` and `D:\vms` are examples: use your own.

| | Tested with |
|---|---|
| Host | Windows 11 Pro with Hyper-V turned on, VirtualBox 7.2.10, Python 3.14 |
| Linux guest | Ubuntu 24.04 cloud image, BIOS, SATA disk, two virtio network cards |
| Windows guest | Windows Server 2025 Standard evaluation, Server Core, UEFI, one CPU, two Intel network cards |
| vmmcp | this repository after 0.1.0, with the fixes listed under [What was found](#what-was-found) |

With Hyper-V on, VirtualBox cannot use VT-x itself and runs guests through the Windows Hypervisor
Platform instead (its log says "Attempting fall back to NEM"). Guests are slower that way, and the serial
port shows it most.

## Results

| | Linux guest | Windows guest |
|---|---|---|
| `network` channel (HTTPS, host-only network) | pass | pass |
| `pipe` channel (COM2 as a named pipe) | pass, with the stream fix; no elevation needed | pass |
| `guest_tools` (`VBoxManage guestcontrol`) | pass, with the server fix | pass |
| `start_on_open`, `on_close` | pass | pass, with the shutdown fix |

Each pass is the [whole tool set](README.md#what-a-pass-means); the timings are in [one table for
every platform](README.md#speed).

Guest control is much slower with the Windows guest: every call takes about 12 seconds there, against
under a second on Linux, so `open_vm` alone takes 23 s.

With `start_on_open`, `open_vm` found the VM off, started it headless and reached the agent in 90 s
(Linux) and 36 s (Windows); `close_vm` shut either down in 3 s. Give a slow host a larger
`ready_timeout_s` than the default 120.

## 1. The guest

**The disk.** Convert the [Ubuntu cloud image](https://cloud-images.ubuntu.com/noble/current/) and make
room in it:

```powershell
qemu-img convert -O vdi noble-server-cloudimg-amd64.img D:\vms\vmmcp-vbox-linux\vmmcp-vbox-linux.vdi
VBoxManage modifymedium disk D:\vms\vmmcp-vbox-linux\vmmcp-vbox-linux.vdi --resize 16384
```

**First boot.** The same NoCloud seed as in [the Hyper-V setup](hyperv.md#2-linux-guest), with its own
`instance-id` and this `network-config`. The guest gets NAT for the internet on its first card and a
fixed address on VirtualBox's host-only network (`192.168.56.1` on the host) on its second, matched by
MAC address:

```yaml
version: 2
ethernets:
  nat:
    match:
      macaddress: "08:00:27:aa:00:01"
    set-name: eth0
    dhcp4: true
  hostonly:
    match:
      macaddress: "08:00:27:aa:00:02"
    set-name: eth1
    addresses: [192.168.56.10/24]
```

**The VM.** COM2 is a named pipe that VirtualBox creates; COM1 logs the console to a file, because the
cloud image shows only the kernel on the screen and everything after it on `ttyS0`:

```powershell
$n = 'vmmcp-vbox-linux'
VBoxManage createvm --name $n --ostype Ubuntu_64 --basefolder D:\vms --register
VBoxManage modifyvm $n --memory 2048 --cpus 2 --boot1 disk --audio-enabled off --graphicscontroller vmsvga `
  --nic1 nat --nictype1 virtio --macaddress1 080027AA0001 `
  --nic2 hostonly --hostonlyadapter2 'VirtualBox Host-Only Ethernet Adapter' --nictype2 virtio --macaddress2 080027AA0002 `
  --uart1 0x3F8 4 --uart-mode1 file D:\vms\$n\console.log `
  --uart2 0x2F8 3 --uart-mode2 server "\\.\pipe\$n"
VBoxManage storagectl $n --name SATA --add sata --portcount 2
VBoxManage storageattach $n --storagectl SATA --port 0 --device 0 --type hdd --medium D:\vms\$n\$n.vdi
VBoxManage storageattach $n --storagectl SATA --port 1 --device 0 --type dvddrive --medium D:\vms\$n\seed.iso
VBoxManage startvm $n --type headless
```

The first boot hung after 6 seconds and stayed so for 8 minutes; after a power off, every later boot
reached a login prompt in about 25 seconds.

**The agent.** As on Hyper-V, over SSH, with both channels, then copy the token and certificate back:

```sh
ssh vmmcp@192.168.56.10 'sudo sh install.sh --listen 192.168.56.10:8765 --serial /dev/ttyS1'
```

**Guest Additions, for `guest_tools`.** Ubuntu's kernel already has the `vboxguest` module, so only the
userland (`VBoxService`) is needed, and the Additions' own kernel modules need not build. The installer
on VirtualBox's `VBoxGuestAdditions.iso` stops if `bzip2` is missing, as it is in the cloud image:
install it, or put a stand-in for `bzip2 -d -c FILE` first on the installer's `PATH`. Then make a guest
account for guest control with a home folder (`useradd -m`), in group `vm-agent` so that `vm-agent
oneshot` can read the token, and give it a password. Requests go into `.vmmcp` in that home folder. VirtualBox needs one; keep it in a file beside the token.

## 2. Windows guest

**Installing.** VirtualBox's own `VBoxManage unattended install` did not work with this image, for two
reasons: its answer file makes a partition that Windows Server 2025 Setup refuses ("There is an error
selecting this partition for install"), and it prints every password it was given in its output, even
one read from `--user-password-file`. Use your own `autounattend.xml` instead, on a small ISO of its
own, as for [Hyper-V](hyperv.md#3-windows-guest). What this guest's answer file has:

- `windowsPE`: wipe disk 0 and make EFI, MSR and Windows partitions; image index 1 (Server Core);
  accept the licence, no product key.
- `oobeSystem`: the Administrator password, one automatic logon, and a first-logon command that runs
  `setup.ps1` from the same ISO.

`setup.ps1` trusts Oracle's certificates with `cert\VBoxCertUtil.exe add-trusted-publisher` from the
Guest Additions CD, runs `VBoxWindowsAdditions.exe /S`, gives the host-only card its address, runs the
agent's `install.ps1`, and restarts. Keep the password out of files you commit: put it into the answer
file when the ISO is built, and delete that copy afterwards.

**The VM.** UEFI, with three DVD drives: Windows, the answer ISO and `VBoxGuestAdditions.iso`:

```powershell
$n = 'vmmcp-vbox-windows'
VBoxManage createvm --name $n --ostype Windows2022_64 --basefolder D:\vms --register
VBoxManage createmedium disk --filename D:\vms\$n\$n.vdi --size 40960
VBoxManage modifyvm $n --firmware efi --memory 4096 --cpus 1 --audio-enabled off --graphicscontroller vboxsvga `
  --nic1 nat --nictype1 82540EM --macaddress1 080027AB0001 `
  --nic2 hostonly --hostonlyadapter2 'VirtualBox Host-Only Ethernet Adapter' --nictype2 82540EM --macaddress2 080027AB0002 `
  --uart2 0x2F8 3 --uart-mode2 server "\\.\pipe\$n"
VBoxManage storagectl $n --name SATA --add sata --portcount 4
VBoxManage storageattach $n --storagectl SATA --port 0 --device 0 --type hdd --medium D:\vms\$n\$n.vdi
VBoxManage storageattach $n --storagectl SATA --port 1 --device 0 --type dvddrive --medium WindowsServer2025_Eval_x64_en-us.iso
VBoxManage storageattach $n --storagectl SATA --port 2 --device 0 --type dvddrive --medium D:\vms\$n\setup.iso
VBoxManage storageattach $n --storagectl SATA --port 3 --device 0 --type dvddrive --medium 'C:\Program Files\Oracle\VirtualBox\VBoxGuestAdditions.iso'
VBoxManage startvm $n --type headless
```

Press a key in the first seconds for the DVD to boot (`VBoxManage controlvm $n keyboardputscancode 1c 9c`
a few times does it). With two CPUs the UEFI firmware stopped, every time, at "debug point DXE_AP", where
it starts the second one; with one it went on. The agent answered 11 minutes after the start.

In `install.ps1`, `-Listen 192.168.56.20:8765 -Serial COM2 -AllowFrom 192.168.56.1`, then copy
`C:\ProgramData\vm-agent\token` and `cert.pem` back with `VBoxManage guestcontrol ... copyfrom`.
`guest_tools` used the Administrator account; an account of its own needs read access to the token.

## 3. The server

The server finds `VBoxManage` by itself; `vmmcp --check` shows where.

```toml
[vms.vb-linux]
platform = "virtualbox"
guest_os = "linux"
ref = "vmmcp-vbox-linux"                # the name in VirtualBox Manager
token_file = 'C:\vmmcp\vbox-linux\token'
[vms.vb-linux.channel]
type = "network"
url = "https://192.168.56.10:8765"
ca_file = 'C:\vmmcp\vbox-linux\cert.pem'

[vms.vb-linux-serial]                   # the same guest over COM2
platform = "virtualbox"
guest_os = "linux"
ref = "vmmcp-vbox-linux"
token_file = 'C:\vmmcp\vbox-linux\token'
[vms.vb-linux-serial.channel]
type = "pipe"
endpoint = '\\.\pipe\vmmcp-vbox-linux'

[vms.vb-linux-tools]                    # the same guest through guest control
platform = "virtualbox"
guest_os = "linux"
ref = "vmmcp-vbox-linux"
token_file = 'C:\vmmcp\vbox-linux\token'
[vms.vb-linux-tools.channel]
type = "guest_tools"
username = "vmmcp-tools"
password_file = 'C:\vmmcp\vbox-linux\tools-password'
```

For `start_on_open` and `on_close`, a fourth entry like the first adds `start_on_open = true` and
`on_close = "shutdown"`. The Windows guest's entries are the same with `guest_os = "windows"`, its own
address, pipe and token.

## 4. Testing

The [test clients](README.md#the-test-clients). VirtualBox's `lifecycle.py` takes the VM's name in
VirtualBox Manager as well, and starts it headless:

```powershell
C:\vmmcp\venv\Scripts\python.exe mcp-server\tests\e2e\smoke.py C:\vmmcp\vms.toml vb-linux vb-linux-serial vb-linux-tools
C:\vmmcp\venv\Scripts\python.exe mcp-server\tests\e2e\virtualbox\lifecycle.py C:\vmmcp\vms.toml vb-linux-life vmmcp-vbox-linux
C:\vmmcp\venv\Scripts\python.exe mcp-server\tests\e2e\smoke.py C:\vmmcp\vms.toml vb-windows vb-windows-serial vb-windows-tools
C:\vmmcp\venv\Scripts\python.exe mcp-server\tests\e2e\virtualbox\lifecycle.py C:\vmmcp\vms.toml vb-windows-life vmmcp-vbox-windows
```

## What was found

Fixed:

- **Uploads over COM2 failed past about 256 KiB.** VirtualBox delivered every byte to the guest (2 MiB
  sent raw through the pipe arrived with the same hash) but in bursts, with silences of up to 7.5
  seconds in the middle of a frame. The agent took 2 seconds of silence for a lost byte and dropped the
  frame, and the host's 10-second wait for the ack ran out. Both limits are now longer: 15 seconds of
  silence inside a frame, and 30 seconds for an ack (`protocol/PROTOCOL.md`, stream rules 6 and 7).
  Downloads never paused.
- **`guest_tools` failed at the first call.** `guestcontrol copyfrom --target-directory FOLDER` refuses
  a folder that exists ("already exists and is a directory"), and `guestcontrol rm --force` is refused
  as "Invalid option -f" although the help lists it, which left every answer file in the guest. Copies
  now name the destination file, and `rm` goes without `--force`.
- **`close_vm` left the Windows guest running.** `on_close = "shutdown"` pressed the ACPI power button,
  which Windows Server ignores while nobody is signed in (its policy `shutdownwithoutlogon` is 0). It
  now asks Guest Additions first (`VBoxManage controlvm NAME shutdown`), which shut Windows down in 10
  seconds and Linux in 7. Without Additions that command fails at once ("Could not open guest session"),
  and the power button is pressed as before.

- **A copy from the guest went on after `VBoxManage` was killed** (found with the security fixes that
  follow 0.2.0). The server stops a copy whose file grows past `max_file_bytes`, but the VM's own
  process writes that file: all 900 MiB of a test answer arrived, the guest session stayed open, and
  the file could not be deleted meanwhile. The server now also closes the session (`guestcontrol NAME
  closesession --session-name "*- copyfrom"`, which needs no guest login). With that,
  [`security.py`](README.md#the-test-clients) passed on the Linux guest: the copy ended when 3.9 MB had
  arrived, and no file or session was left. Requests went into `/home/NAME/.vmmcp`, mode 700. Not run
  again on the Windows guest.

Answered:

- `guestcontrol run` without `--exe` passes the arguments as given, and exits with 32 plus the
  program's exit code.
- A COM-port pipe that VirtualBox creates can be opened without elevation, unlike Hyper-V's.
- The agent reports the hypervisor as `KVMKVMKVM`: VirtualBox's default paravirtualization for Linux
  guests presents itself as KVM. With the Windows guest it reports `VBoxVBoxVBox`.
- With a Windows guest, guest control needed no changes: `C:\Windows\Temp` paths through `copyto`
  and `copyfrom`, and `vm-agent.exe oneshot` started by `guestcontrol run`, worked as written. It left
  no files behind.
- The Windows agent's COM2 took 1 MiB in 61 s, as on Linux, and sent it back in 11 s.

Still open:

- The Linux guest's boot sometimes stops about 7 seconds in, in the kernel's driver setup. It happened
  on the first boot, and again later with four VMware VMs running beside it, where a power cycle did
  not help. Possibly VirtualBox starved on the Windows Hypervisor Platform; not investigated.
- VirtualBox on a host without Hyper-V, where it uses VT-x itself, has not been tried.
