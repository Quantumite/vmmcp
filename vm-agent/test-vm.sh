#!/bin/sh
# Boots a throwaway Linux VM with the agent inside and runs TestVMSerial against
# its emulated serial port and its virtio-serial port. No disk, no network.
# The VM may have another CPU architecture than this computer.
#
# usage: ./test-vm.sh amd64|arm64 VMLINUZ [BUSYBOX]
#
# Needs QEMU, cpio, zstd, Go, a static busybox built for the VM's architecture (default:
# the installed one), and a kernel with CONFIG_VIRTIO_CONSOLE=y, such as Ubuntu's.
#
# To test vsock too, set VSOCK_MODULES to the kernel's net/vmw_vsock module folder
# and VHOST_VSOCK to the vhost-device-vsock program (cargo install
# vhost-device-vsock). It stands in for /dev/vhost-vsock, which this host may lack.
set -eu
[ $# -ge 2 ] || { sed -n '6p' "$0" >&2; exit 2; }
ARCH=$1 KERNEL=$(realpath "$2") BUSYBOX=$(realpath "${3:-$(command -v busybox)}")
cd "$(dirname "$0")"

ACCEL=tcg
case $ARCH in
  amd64)
    [ "$(uname -m)" = x86_64 ] && [ -w /dev/kvm ] && ACCEL=kvm
    MACHINE="qemu-system-x86_64 -accel $ACCEL" CONSOLE=ttyS0 PORT=ttyS1 UART= ;;
  arm64)
    CPU=cortex-a72
    [ "$(uname -m)" = aarch64 ] && [ -w /dev/kvm ] && ACCEL=kvm CPU=host
    MACHINE="qemu-system-aarch64 -M virt -cpu $CPU -accel $ACCEL" CONSOLE=ttyAMA0 PORT=ttyS0 UART=pci ;;
  *) echo "add a case for $ARCH to this script" >&2; exit 2 ;;
esac

W=$(mktemp -d)
QEMU=
VDEV=
trap 'kill $QEMU $VDEV 2>/dev/null || true; rm -rf "$W"' EXIT
mkdir -p "$W/root/bin" "$W/root/proc" "$W/root/sys" "$W/root/dev" "$W/root/tmp" "$W/root/etc/vm-agent"
cp "$BUSYBOX" "$W/root/bin/busybox"
for a in sh mount ps grep wc sleep uname id insmod; do ln -s busybox "$W/root/bin/$a"; done
CGO_ENABLED=0 GOOS=linux GOARCH=$ARCH go build -o "$W/root/bin/vm-agent" .
printf 'test-token-0123456789-0123456789-abcdef' > "$W/root/etc/vm-agent/token"
chmod 600 "$W/root/etc/vm-agent/token"
echo '{"token_file":"token","serial":["/dev/'$PORT'","/dev/vport0p1"],"vsock":8765,"default_cwd":"/"}' > "$W/root/etc/vm-agent/config.json"
cat > "$W/root/init" <<'I'
#!/bin/sh
export PATH=/bin
mount -t proc proc /proc; mount -t sysfs sys /sys; mount -t devtmpfs dev /dev
for m in vsock vmw_vsock_virtio_transport_common vmw_vsock_virtio_transport; do
  [ ! -e /lib/$m.ko ] || insmod /lib/$m.ko
done
exec vm-agent run
I
VSOCK= SOCKETS="$W/serial.sock,$W/virtio.sock"
if [ -n "${VSOCK_MODULES:-}" ]; then
  mkdir "$W/root/lib"
  for m in vsock vmw_vsock_virtio_transport_common vmw_vsock_virtio_transport; do
    cp "$VSOCK_MODULES/$m".ko* "$W/root/lib/"
  done
  for z in "$W"/root/lib/*.zst; do [ ! -e "$z" ] || zstd -q -d --rm "$z"; done
  "${VHOST_VSOCK:?}" --guest-cid 42 --socket "$W/vhost.sock" --uds-path "$W/vsock.sock" &
  VDEV=$!
  while [ ! -S "$W/vhost.sock" ]; do sleep 0.1; done
  VSOCK="-object memory-backend-memfd,id=mem,size=512M,share=on -numa node,memdev=mem
    -chardev socket,id=v0,path=$W/vhost.sock -device vhost-user-vsock-pci,chardev=v0"
  SOCKETS="$SOCKETS,vsock:$W/vsock.sock"
fi
chmod +x "$W/root/init"
(cd "$W/root" && find . | cpio -o -H newc 2>/dev/null | gzip) > "$W/initrd.gz"

if [ -n "$UART" ]; then
  UART="-chardev socket,id=s1,path=$W/serial.sock,server=on,wait=off -device pci-serial,chardev=s1"
else
  UART="-serial unix:$W/serial.sock,server=on,wait=off"
fi
$MACHINE -m 512 -display none -no-reboot -monitor none -nic none \
  -kernel "$KERNEL" -initrd "$W/initrd.gz" -append "console=$CONSOLE quiet panic=-1" \
  -serial "file:$W/console.log" $UART \
  -device virtio-serial-pci -chardev "socket,id=c0,path=$W/virtio.sock,server=on,wait=off" \
  -device virtserialport,chardev=c0,name=vm-agent $VSOCK &
QEMU=$!
n=0
until [ "$(grep -c 'serial port open' "$W/console.log" 2>/dev/null)" = 2 ]; do
  n=$((n + 1)); [ $n -lt 90 ] || { cat "$W/console.log"; exit 1; }
  sleep 1
done
VM_AGENT_E2E="$SOCKETS" go test -count=1 -v -run TestVMSerial .
