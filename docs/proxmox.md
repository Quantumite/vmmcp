# vmmcp on Proxmox VE

How vmmcp was set up and tested on Proxmox VE, with a Linux and a Windows guest. Every step below was run
on 2027-01-01. The Proxmox node was itself a VM, under Hyper-V with nested virtualization, so the
guests ran two levels deep. The addresses are examples: the test network here is `192.168.200.0/24`, with
the host at `.1`, the node at `.2`, the Linux guest at `.10` and the Windows guest at `.20`.

| | Tested with |
|---|---|
| Node | Proxmox VE 9.3.1 (Debian 13, kernel 7.0), in a Hyper-V generation 2 VM: 8 vCPUs, 16 GB, nested virtualization on |
| Linux guest | Ubuntu 24.04 cloud image, SeaBIOS, virtio-scsi disk, virtio network card, `qemu-guest-agent` |
| Windows guest | Windows Server 2025 Standard evaluation, Server Core, UEFI (OVMF), SATA disk, e1000e network card, virtio-win guest tools |
| vmmcp | 0.2.0 |

## Two places for the server

A Proxmox guest can be reached in two ways, and both were tested:

- **On another computer** (here the Windows host). `network` talks to the agent over HTTPS, and
  `guest_tools` goes through the Proxmox API to the QEMU guest agent. `start_on_open` and `on_close`
  use the same API.
- **On the node itself**, for the `pipe` channel: a guest's serial ports are Unix sockets on the node,
  `/var/run/qemu-server/VMID.serialN`, readable by root only. An MCP client elsewhere starts the server
  over SSH, as `ssh root@NODE vmmcp --config /root/vmmcp/vms.toml`; stdio carries MCP through SSH.

## Results

| | Linux guest | Windows guest |
|---|---|---|
| `network` channel (HTTPS) | pass | pass |
| `pipe` channel (serial socket, server on the node) | pass | pass |
| `pipe` over SSH, from an MCP client on another computer | pass | not tried |
| `guest_tools` (QEMU guest agent through the API) | pass | pass |
| `start_on_open`, `on_close` | pass | pass, with and without the guest agent |

Nothing in vmmcp needed changing: the code written from Proxmox's documentation worked as it was. Each
pass is the [whole tool set](README.md#what-a-pass-means); the timings are in [one table for every
platform](README.md#speed).

A `guest_tools` command takes about 1 to 2 s: the request is written into the guest, run, and the answer
read back and deleted, each an API call. With `start_on_open`, `open_vm` found the VM off, started it and
reached the agent in 12 s (Linux) and 23 s (Windows). After `close_vm` both were off within 6 s.

Proxmox's shutdown goes through the QEMU guest agent when the VM has one, and otherwise presses the ACPI
power button. Windows Server 2025 obeyed both at the logon screen with nobody signed in, unlike on
VirtualBox, where it ignored the ACPI button.

## 1. The node

Any Proxmox install will do. To run one inside Hyper-V: a generation 2 VM with fixed memory,
`Set-VMProcessor -ExposeVirtualizationExtensions $true`, MAC address spoofing on its network card (the
guests' bridged cards send from their own addresses), and Secure Boot with the
`MicrosoftUEFICertificateAuthority` template. Here it sat on an internal switch with `New-NetNat`, so
the node and its guests reach the internet through the host.

The install was unattended: `proxmox-auto-install-assistant prepare-iso --fetch-from iso --answer-file
answer.toml` on the Proxmox ISO, with an answer file that sets the root password's hash, an SSH key, a
fixed address and the disk. Check afterwards that `/dev/kvm` exists on the node.

**An API user for vmmcp.** It needs three privileges on Proxmox VE 9, and nothing else:

```sh
pveum role add VmmcpAgent --privs "VM.Audit,VM.PowerMgmt,VM.GuestAgent.Unrestricted"
pveum user add vmmcp@pve
pveum acl modify /vms --users vmmcp@pve --roles VmmcpAgent
pveum user token add vmmcp@pve mcp --privsep 0
```

`VM.Audit` reads a VM's state, `VM.PowerMgmt` starts and shuts it down, and
`VM.GuestAgent.Unrestricted` is needed for the guest agent's `exec`, `file-read` and `file-write`:
without it, `guest_tools` fails with "Permission check failed (/vms/101, VM.GuestAgent.Unrestricted)".
Give it `/vms/VMID` instead of `/vms` to limit it to some VMs. Proxmox VE 8 has no `VM.GuestAgent.*`
privileges and used `VM.Monitor` for the guest agent; that was not tried.

Save the token's secret in a file that only you can read, and the node's CA,
`/etc/pve/pve-root-ca.pem`, beside it: its certificate names the node's address.

## 2. Linux guest

The Ubuntu cloud image, imported as the VM's disk, with cloud-init from a snippet for the user, SSH key
and `qemu-guest-agent` (snippets must be enabled on the storage: `pvesm set local --content
iso,vztmpl,backup,snippets`):

```sh
qm create 101 --name linux --memory 2048 --cores 2 --scsihw virtio-scsi-single \
  --net0 virtio,bridge=vmbr0 --serial0 socket --serial1 socket --agent enabled=1 \
  --ide2 local-lvm:cloudinit --ipconfig0 ip=192.168.200.10/24,gw=192.168.200.1 \
  --cicustom user=local:snippets/vmmcp-linux.yaml --boot order=scsi0
qm importdisk 101 noble-server-cloudimg-amd64.img local-lvm
qm set 101 --scsi0 local-lvm:vm-101-disk-0
qm resize 101 scsi0 16G
qm start 101
```

`serial0` is the console; `serial1` is `/dev/ttyS1` in the guest, for vmmcp. Then the agent over SSH,
with both channels, and copy the token and certificate back:

```sh
ssh ubuntu@192.168.200.10 'sudo sh install.sh --listen 192.168.200.10:8765 --serial /dev/ttyS1'
```

## 3. Windows guest

The same approach as for [VirtualBox](virtualbox.md#2-windows-guest): your own `autounattend.xml` and a
first-logon `setup.ps1` on a small ISO, with the Administrator password put in when the ISO is built,
and the [virtio-win ISO](https://github.com/virtio-win/virtio-win-pkg-scripts) as another DVD.
`setup.ps1` finds that DVD by its volume label, runs `virtio-win-guest-tools.exe /install /quiet
/norestart` (the QEMU guest agent and the drivers), sets the address, and runs
`install.ps1 -Listen 192.168.200.20:8765 -Serial COM1 -AllowFrom 192.168.200.1`. The network card is
e1000e, which Windows drives by itself.

On a real Proxmox host this is ordinary: UEFI, and press a key in the console for "Press any key to
boot from CD or DVD". Two levels deep it was not, and these are what made it work:

- **UEFI.** From SeaBIOS, Windows Setup took 40 minutes to load its files from an IDE DVD and then
  started over, and from a SATA DVD it did not get past the BIOS.
- **No boot prompt.** Windows' UEFI DVD loader ignored every key that `qm sendkey` and the QEMU monitor
  sent during its prompt, so it timed out each time. The ISO has a second UEFI boot image without the
  prompt, `efi/microsoft/boot/efisys_noprompt.bin`, the same size as `efisys.bin`. Write it over
  `efisys.bin` in a copy of the ISO, at the sector the El Torito catalogue names for UEFI
  (`xorriso -indev ISO -report_el_torito plain`; 548 on this ISO): `dd if=efisys_noprompt.bin
  of=COPY.iso bs=2048 seek=548 conv=notrunc`.
- **One CPU while installing.** With four, the firmware took over ten minutes to reach the DVD; with
  one, under two.
- **`--cpu host`, and the DVD on virtio-scsi as well as SATA.** The firmware boots from the virtio-scsi
  copy, and Setup, which has no virtio driver, reads the SATA copy. With both changes Windows Setup
  started in under 4 minutes and finished in about 6; which of the two mattered was not measured.

```sh
qm create 102 --name windows --ostype win11 --machine q35 --bios ovmf --cpu host --cores 1 --memory 6144 \
  --efidisk0 local-lvm:1,efitype=4m,pre-enrolled-keys=0 --sata0 local-lvm:40 \
  --scsihw virtio-scsi-single --scsi1 local:iso/WindowsServer2025-noprompt.iso,media=cdrom \
  --sata1 local:iso/WindowsServer2025-noprompt.iso,media=cdrom \
  --sata2 local:iso/setup.iso,media=cdrom --sata3 local:iso/virtio-win.iso,media=cdrom \
  --net0 e1000e,bridge=vmbr0 --serial0 socket --agent enabled=1 --boot "order=sata0;scsi1"
```

The answer file makes the usual UEFI layout: a 260 MB EFI partition, a 16 MB MSR and Windows. `serial0`
is COM1 in the guest. Read `C:\ProgramData\vm-agent\token` and `cert.pem` back through the guest agent,
into files, without printing them:

```sh
pvesh get /nodes/pve/qemu/102/agent/file-read --file 'C:\ProgramData\vm-agent\token' --output-format json \
  | python3 -c 'import json,sys; open("token","w").write(json.load(sys.stdin)["content"])'
```

## 4. The server

On another computer:

```toml
[vms.pve-linux]
platform = "proxmox"
guest_os = "linux"
ref = "101"                             # the VMID
token_file = 'C:\vmmcp\pve-linux\token'
[vms.pve-linux.channel]
type = "network"
url = "https://192.168.200.10:8765"
ca_file = 'C:\vmmcp\pve-linux\cert.pem'

[vms.pve-linux-tools]                   # the same guest through the QEMU guest agent
platform = "proxmox"
guest_os = "linux"
ref = "101"
token_file = 'C:\vmmcp\pve-linux\token'
[vms.pve-linux-tools.channel]
type = "guest_tools"
[vms.pve-linux-tools.proxmox]
api_url = "https://192.168.200.2:8006"
node = "pve"
api_token_file = 'C:\vmmcp\pve\api-token'  # vmmcp@pve!mcp=SECRET
ca_file = 'C:\vmmcp\pve\pve-root-ca.pem'
```

For `start_on_open` and `on_close`, an entry like the first adds `start_on_open = true`,
`on_close = "shutdown"` and the same `[...proxmox]` table. The Windows guest's entries are the same with
`guest_os = "windows"`, `ref = "102"` and its own address, token and certificate.

On the node, install vmmcp with `pipx install vmmcp` and link it where SSH finds it:
`ln -s /root/.local/bin/vmmcp /usr/local/bin/vmmcp`. A command run by `ssh` gets a short `PATH`
without `~/.local/bin`. Its config:

```toml
[server]
transfer_dir = "/root/vmmcp/transfer"

[vms.pve-linux-serial]
platform = "proxmox"
guest_os = "linux"
ref = "101"
token_file = "/root/vmmcp/pve-linux.token"
[vms.pve-linux-serial.channel]
type = "pipe"
endpoint = "/var/run/qemu-server/101.serial1"
```

The Windows guest's entry is the same with `ref = "102"` and `endpoint =
"/var/run/qemu-server/102.serial0"`. This entry has no `[...proxmox]` table, so it cannot start or stop
the VM; add one to allow that.

## 5. Testing

The [test clients](README.md#the-test-clients). Proxmox's `lifecycle.py` stops and starts the VM
through the API; on the node, run `smoke.py` with the Python of vmmcp's pipx environment:

```powershell
C:\vmmcp\venv\Scripts\python.exe mcp-server\tests\e2e\smoke.py C:\vmmcp\vms.toml pve-linux pve-linux-tools
C:\vmmcp\venv\Scripts\python.exe mcp-server\tests\e2e\proxmox\lifecycle.py C:\vmmcp\vms.toml pve-linux-life
C:\vmmcp\venv\Scripts\python.exe mcp-server\tests\e2e\proxmox\over_ssh.py root@192.168.200.2 /root/vmmcp/vms.toml pve-linux-serial
```

```sh
/root/.local/share/pipx/venvs/vmmcp/bin/python smoke.py /root/vmmcp/vms.toml pve-linux-serial pve-windows-serial
```

### Security checks

Run after the security fixes that follow 0.2.0, with the agents built from the same commit. On the
host, then on the node, then as SYSTEM in the Windows guest:

```powershell
C:\vmmcp\venv\Scripts\python.exe mcp-server\tests\e2e\security.py C:\vmmcp\vms.toml pve-linux pve-linux-tools pve-windows pve-windows-tools
```

```sh
P=/root/.local/share/pipx/venvs/vmmcp/bin/python
$P stream_rules.py /var/run/qemu-server/101.serial1 /root/vmmcp/pve-linux.token
$P stream_rules.py /var/run/qemu-server/102.serial0 /root/vmmcp/pve-windows.token --windows
$P stream_rules.py vsock:42:8765 /root/vmmcp/pve-linux.token
qm guest exec 102 --timeout 600 -- powershell -NoProfile -ExecutionPolicy Bypass -File 'C:\Windows\Temp\vmmcp-test\install_guest_test.ps1'
```

| Check | Linux guest | Windows guest |
|---|---|---|
| A 3 MiB answer is refused at a 1 MiB `max_file_bytes`, and the entry works afterwards: `network` and `guest_tools` | pass | pass |
| `guest_tools` requests are in `/root/.vmmcp`, mode 700, root's; user `nobody` cannot list it; nothing of earlier requests is left in it | pass | does not apply |
| No token, over HTTPS, with a body announced and never sent: 401, and the agent closes the connection after 2 s | pass | pass |
| A frame with a bad token on the serial port gets 401, and the command that was running finishes with exit code 0 | pass | pass |
| vsock: the host gets in past 32 silent connections (0.2 s) and the oldest gives way; the others are closed after 10 s; a bad token does not keep one; with 32 that sent the token, one more is refused and none is closed | pass | not tried |
| A two-day-old request and answer left in the request folder are deleted by the next `guest_tools` request; newer ones and other files stay | pass | pass |
| A 3 MB `guest_tools` put cancelled part-way leaves nothing in the request folder | pass | not tried |
| `install_guest_test.ps1`: 12 checks, as SYSTEM, Windows PowerShell 5.1 | does not apply | pass |

For the vsock row the guest got a vsock device for the test (`qm set 101 --args '-device
vhost-vsock-pci,guest-cid=42'`, then a stop and a start) and the agent `"vsock": 8765` in its config.
On the Windows guest, a file that the QEMU guest agent makes in `C:\Windows\Temp` can be read by
Administrators and SYSTEM only, so requests there need no folder of their own.

## What was found

- Nothing in vmmcp needed changing. `status/current`, `status/start`, `status/shutdown`, and the guest
  agent's `exec`, `exec-status`, `file-write` and `file-read` behave as the code expects, with Linux and
  Windows guests, and `guest_tools` left no request, answer or part files in either guest.
- A wrong API token gives "Proxmox API agent/file-write failed: 401 Authentication failed!", with the
  token kept out of the error.
- The agent reports the hypervisor as `KVMKVMKVM`.
- Limits of the API, measured, for later speedups: `file-write` accepts at most 61,440 characters of
  content (vmmcp sends 40,000), and each call takes about 0.6 s whatever its size. `exec` accepts about
  60,000 characters of `input-data`. `exec-status` returned 1 MB of output in 3.6 s; an 8 MB answer
  failed, and Proxmox then reported the guest agent as not running for a while.

Still open:

- Proxmox VE 8, and a cluster of more than one node.
- A non-root account on the node for the `pipe` channel: the serial sockets are root's.
- `pipe` over SSH with the Windows guest; the same path passed with Linux.
