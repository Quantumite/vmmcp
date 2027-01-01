# vmmcp on VMware Workstation

How vmmcp was set up and tested on VMware Workstation, with a Linux and a Windows guest. Every step below was run on
2026-12-31. Paths such as `C:\vmmcp` and `D:\vms` are examples: use your own.

| | Tested with |
|---|---|
| Host | Windows 11 Pro with Hyper-V turned on, VMware Workstation 17.5.2, Python 3.14 |
| Linux guest | Ubuntu 24.04 cloud image, BIOS, LSI Logic disk, two vmxnet3 network cards, `open-vm-tools` 13 |
| Windows guest | Windows Server 2025 Standard evaluation, Server Core, BIOS, SATA disk, two e1000e network cards, VMware Tools from Workstation |
| vmmcp | this repository after 0.1.0, with the VirtualBox changes (the longer stream limits) |

## Results

| | Linux guest | Windows guest |
|---|---|---|
| `network` channel (HTTPS, host-only VMnet1) | pass | pass |
| `pipe` channel (COM2 as a named pipe) | pass; no elevation needed | pass |
| `guest_tools` (`vmrun` with VMware Tools) | pass | pass |
| `start_on_open`, `on_close` | pass | pass |

Nothing needed fixing: the code written from VMware's documentation worked as it was. Each pass is the
[whole tool set](README.md#what-a-pass-means); the timings are in [one table for every
platform](README.md#speed).

Each `vmrun` call with guest credentials takes about a second, so a `guest_tools` command takes about
4 s. With `start_on_open`, `open_vm` found the VM off, started it without a window and reached the
agent in 86 s (Linux) and 29 s (Windows). `vmrun stop soft` returns only when the guest is off, so the
VM was off as soon as `close_vm` answered. Unlike VirtualBox's ACPI button, it goes through VMware
Tools, and Windows Server shut down from the logon screen with nobody signed in.

## 1. The guest

**The disk.** Convert the [Ubuntu cloud image](https://cloud-images.ubuntu.com/noble/current/) and make
room in it:

```powershell
qemu-img convert -O vmdk -o subformat=monolithicSparse,adapter_type=lsilogic noble-server-cloudimg-amd64.img D:\vms\vmmcp-vmw-linux\vmmcp-vmw-linux.vmdk
vmware-vdiskmanager -x 16GB D:\vms\vmmcp-vmw-linux\vmmcp-vmw-linux.vmdk
```

**First boot.** The same NoCloud seed as in [the Hyper-V setup](hyperv.md#2-linux-guest), with its own
`instance-id`, on an ISO labelled `cidata`. The first card is on VMware's NAT network; the second gets a
fixed address on the host-only network VMnet1 (see its subnet in Virtual Network Editor; here
`192.168.200.0/24`). VMware accepts fixed MAC addresses from `00:50:56:00:00:00` to `00:50:56:3F:FF:FF`:

```yaml
version: 2
ethernets:
  nat:
    match:
      macaddress: "00:50:56:2a:00:01"
    set-name: eth0
    dhcp4: true
  hostonly:
    match:
      macaddress: "00:50:56:2a:00:02"
    set-name: eth1
    addresses: [192.168.200.10/24]
```

**The VM.** A `.vmx` written by hand. COM1 logs the console to a file, because the cloud image shows
only the kernel on the screen; COM2 is the named pipe for vmmcp, with VMware as its server end:

```ini
.encoding = "UTF-8"
config.version = "8"
virtualHW.version = "21"
displayName = "vmmcp-vmw-linux"
guestOS = "ubuntu-64"
memsize = "2048"
numvcpus = "2"
pciBridge0.present = "TRUE"
pciBridge4.present = "TRUE"
pciBridge4.virtualDev = "pcieRootPort"
pciBridge4.functions = "8"
pciBridge5.present = "TRUE"
pciBridge5.virtualDev = "pcieRootPort"
pciBridge5.functions = "8"
pciBridge6.present = "TRUE"
pciBridge6.virtualDev = "pcieRootPort"
pciBridge6.functions = "8"
pciBridge7.present = "TRUE"
pciBridge7.virtualDev = "pcieRootPort"
pciBridge7.functions = "8"
scsi0.present = "TRUE"
scsi0.virtualDev = "lsilogic"
scsi0:0.present = "TRUE"
scsi0:0.fileName = "vmmcp-vmw-linux.vmdk"
sata0.present = "TRUE"
sata0:1.present = "TRUE"
sata0:1.deviceType = "cdrom-image"
sata0:1.fileName = "seed.iso"
ethernet0.present = "TRUE"
ethernet0.connectionType = "nat"
ethernet0.virtualDev = "vmxnet3"
ethernet0.addressType = "static"
ethernet0.address = "00:50:56:2A:00:01"
ethernet1.present = "TRUE"
ethernet1.connectionType = "hostonly"
ethernet1.virtualDev = "vmxnet3"
ethernet1.addressType = "static"
ethernet1.address = "00:50:56:2A:00:02"
serial0.present = "TRUE"
serial0.fileType = "file"
serial0.fileName = "console.log"
serial1.present = "TRUE"
serial1.fileType = "pipe"
serial1.fileName = "\\.\pipe\vmmcp-vmw-linux"
serial1.pipe.endPoint = "server"
serial1.tryNoRxLoss = "TRUE"
```

Without the `pciBridge` lines the VM does not start: vmxnet3 cards need PCIe root ports, and
`vmware.log` says "No PCIe slot available for Ethernet0". A failed start also writes
`pciSlotNumber` lines into the `.vmx` that keep it failing after the bridges are added: delete every
`pciSlotNumber` line, and VMware chooses again. Start it with `vmrun -T ws start FILE.vmx nogui`; with
`nogui`, a start that fails says only "The operation was canceled", and the reason is in `vmware.log`.

**The agent.** As on Hyper-V, over SSH, with both channels, then copy the token and certificate back:

```sh
ssh vmmcp@192.168.200.10 'sudo sh install.sh --listen 192.168.200.10:8765 --serial /dev/ttyS1'
```

**VMware Tools, for `guest_tools`.** The cloud image already has `open-vm-tools`, running. Make a
guest account for `vmrun` with a home folder (`useradd -m`), in group `vm-agent` so that `vm-agent
oneshot` can read the token, and give it a password. Requests go into `.vmmcp` in that home folder. `vmrun` takes that password on its command line, where other programs on the host can
read it while `vmrun` runs: give this account nothing else, and a password used nowhere else.

## 2. Windows guest

**Installing.** The same approach as for [VirtualBox](virtualbox.md#2-windows-guest): your own
`autounattend.xml` and a first-logon `setup.ps1` on a small ISO, with the Administrator password put in
when the ISO is built. Two differences:

- **BIOS, not UEFI.** `vmrun` cannot press a key, and a UEFI boot from the Windows DVD waits for "Press
  any key to boot from CD or DVD". From BIOS, the DVD skips that prompt while the disk is empty. The
  answer file then makes an active 500 MB system partition and a Windows partition, both NTFS.
- **VMware Tools** instead of Guest Additions: Workstation's `windows.iso` (in its install folder) as a
  third DVD. `setup.ps1` finds it by its volume label, `VMware Tools`, and runs
  `setup64.exe /S /v "/qn REBOOT=R"`. Its drivers and certificates need no other step.

The network cards are e1000e, which Windows drives without VMware Tools. In the `.vmx`, apart from the
Linux guest's `pciBridge` and `serial` lines: `firmware = "bios"`, `guestOS = "windows2022srvNext-64"`,
`memsize = "4096"`, `bios.bootOrder = "hdd,cdrom"`, the disk on `sata0:0` (made with
`vmware-vdiskmanager -c -s 40GB -a ide -t 0`) and the three DVDs on `sata0:1` to `sata0:3`. The agent
answered 8.5 minutes after the start.

`setup.ps1` runs `install.ps1 -Listen ADDRESS:8765 -Serial COM2 -AllowFrom HOST-ADDRESS`; then copy
`C:\ProgramData\vm-agent\token` and `cert.pem` back with `vmrun copyFileFromGuestToHost`. `guest_tools`
used the Administrator account.

## 3. The server

The server finds `vmrun` by itself, although the installer's folder on `PATH` is its `bin`, one below
`vmrun.exe`: it reads the install folder from the registry. `vmmcp --check` shows what it found.

```toml
[vms.vmw-linux]
platform = "vmware"
guest_os = "linux"
ref = 'D:\vms\vmmcp-vmw-linux\vmmcp-vmw-linux.vmx'   # VMware knows a VM by its .vmx
token_file = 'C:\vmmcp\vmw-linux\token'
[vms.vmw-linux.channel]
type = "network"
url = "https://192.168.200.10:8765"
ca_file = 'C:\vmmcp\vmw-linux\cert.pem'

[vms.vmw-linux-serial]                  # the same guest over COM2
platform = "vmware"
guest_os = "linux"
ref = 'D:\vms\vmmcp-vmw-linux\vmmcp-vmw-linux.vmx'
token_file = 'C:\vmmcp\vmw-linux\token'
[vms.vmw-linux-serial.channel]
type = "pipe"
endpoint = '\\.\pipe\vmmcp-vmw-linux'

[vms.vmw-linux-tools]                   # the same guest through vmrun
platform = "vmware"
guest_os = "linux"
ref = 'D:\vms\vmmcp-vmw-linux\vmmcp-vmw-linux.vmx'
token_file = 'C:\vmmcp\vmw-linux\token'
[vms.vmw-linux-tools.channel]
type = "guest_tools"
username = "vmmcp-tools"
password_file = 'C:\vmmcp\vmw-linux\tools-password'
```

For `start_on_open` and `on_close`, a fourth entry like the first adds `start_on_open = true` and
`on_close = "shutdown"`. The server reads every `password_file` when it starts and refuses the whole
file if one is missing, so take out an entry whose password you delete. The Windows guest's entries are
the same with `guest_os = "windows"`, its own address, pipe, token and `.vmx`.

## 4. Testing

The [test clients](README.md#the-test-clients). VMware's `lifecycle.py` starts the VM again without a
window:

```powershell
C:\vmmcp\venv\Scripts\python.exe mcp-server\tests\e2e\smoke.py C:\vmmcp\vms.toml vmw-linux vmw-linux-serial vmw-linux-tools
C:\vmmcp\venv\Scripts\python.exe mcp-server\tests\e2e\vmware\lifecycle.py C:\vmmcp\vms.toml vmw-linux-life
C:\vmmcp\venv\Scripts\python.exe mcp-server\tests\e2e\smoke.py C:\vmmcp\vms.toml vmw-windows vmw-windows-serial vmw-windows-tools
C:\vmmcp\venv\Scripts\python.exe mcp-server\tests\e2e\vmware\lifecycle.py C:\vmmcp\vms.toml vmw-windows-life
```

## What was found

- Nothing in vmmcp needed changing. `vmrun list`, `start ... nogui`, `stop ... soft`,
  `copyFileFromHostToGuest`, `copyFileFromGuestToHost`, `runProgramInGuest` and `deleteFileInGuest`
  behave as the code expects, with Linux and Windows guests, and `guest_tools` left no files in
  either guest. With Windows, `C:\Windows\Temp` paths and `vm-agent.exe oneshot` worked as written.
- A wrong guest password gives "Invalid user name or password for the guest OS", with the password
  kept out of the error.
- A COM-port pipe that VMware creates can be opened without elevation, unlike Hyper-V's.
- After the security fixes that follow 0.2.0, on the Linux guest: `guest_tools` passed again with
  requests in `/home/NAME/.vmmcp`, which `vmrun runProgramInGuest` made with `/bin/mkdir -p -m 700`
  (mode 700, the login's, nothing in `/tmp`). [`security.py`](README.md#the-test-clients) passed: a
  256 MiB answer at a 1 MiB limit was refused, `vmrun` was stopped when 1.3 MB had arrived, and no
  file or process was left on the host. Not run again on the Windows guest.
- The agent reports the hypervisor as `VMwareVMware`.
- Uploads over COM2 are the slowest of the three platforms tried, about 11 KiB/s, but passed with the
  stream limits as they are.

Still open:

- A `.vmx` path with spaces in it was not tried.
- VMware Fusion on a Mac, and Workstation on Linux.
