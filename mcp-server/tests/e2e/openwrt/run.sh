#!/bin/sh
# Boots OpenWrt for a MIPS board in QEMU, which installs the VM agent with install.sh (see device.sh), and
# runs smoke.py against it over the network and over a serial port. It stands in for a real device: no hypervisor tool is asked for
# anything. Needs no root.
#
# usage: run.sh DIR AGENT_DIR [be|le|be64|le64]
#   DIR        keeps the downloaded image, about 24 MB
#   AGENT_DIR  ../vm-agent, after its build.sh has filled dist/
#
# Needs curl, cpio, QEMU's system emulator for MIPS, and Python with vmmcp installed (PYTHON, default
# the project's). MEMORY is the device's memory in MB. KEEP=1 leaves it running until Enter is pressed.
set -eu
[ $# -ge 2 ] || { sed -n '6p' "$0" >&2; exit 2; }
HERE=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$1"
DIR=$(cd "$1" && pwd) AGENT=$(cd "$2" && pwd) KIND=${3:-be}
PYTHON=${PYTHON:-$HERE/../../../.venv/bin/python}
VERSION=25.12.7

# The processors have no floating point unit, as in many devices: a build that needs one fails here.
case $KIND in
  be) ARCH=mips QEMU="qemu-system-mips -cpu 24Kc" ;;
  le) ARCH=mipsle QEMU="qemu-system-mipsel -cpu 24Kc" ;;
  be64) ARCH=mips64 QEMU="qemu-system-mips64 -cpu 5KEc" ;;
  le64) ARCH=mips64le QEMU="qemu-system-mips64el -cpu 5KEc" ;;
  *) echo "unknown kind $KIND" >&2; exit 2 ;;
esac

URL=https://downloads.openwrt.org/releases/$VERSION/targets/malta/$KIND
IMAGE=openwrt-$VERSION-malta-$KIND-vmlinux-initramfs.elf
if [ ! -e "$DIR/$IMAGE" ]; then
  curl -sSf -o "$DIR/sums-$KIND" "$URL/sha256sums"
  curl -Sf --retry 5 -C - -o "$DIR/$IMAGE.part" "$URL/$IMAGE"
  want=$(sed -n "s/ \*$IMAGE\$//p" "$DIR/sums-$KIND")
  # A bad file must go: the next run would go on from its end.
  echo "$want  $DIR/$IMAGE.part" | sha256sum -c --quiet || { rm -f "$DIR/$IMAGE.part"; exit 1; }
  mv "$DIR/$IMAGE.part" "$DIR/$IMAGE"
fi

W=$(mktemp -d)
VM=
trap '[ -z "$VM" ] || kill $VM 2>/dev/null || true; wait; rm -rf "$W"' EXIT
PORT=$("$PYTHON" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')

# The kernel unpacks this over the system that it carries. It knows no gzip.
R=$W/root
mkdir -p "$R/root/agent" "$R/etc"
cp "$AGENT/dist/vm-agent-linux-$ARCH" "$AGENT/install.sh" "$HERE/device.sh" "$R/root/agent/"
echo 'sh /root/agent/device.sh >/dev/console 2>&1' > "$R/etc/rc.local"
# OpenWrt puts a login console on every serial port of this board. ttyS1 is the agent's.
printf '%s\n' '::sysinit:/etc/init.d/rcS S boot' '::shutdown:/etc/init.d/rcS K shutdown' \
  'ttyS0::askfirst:/usr/libexec/login.sh' > "$R/etc/inittab"
(cd "$R" && find . | cpio -o -H newc --owner=0:0 2>/dev/null) > "$W/overlay.cpio"

LOG=$W/console.log
$QEMU ${QEMU_DATA:+-L "$QEMU_DATA"} -M malta -m "${MEMORY:-128}" -vga none -display none -no-reboot -monitor none \
  -kernel "$DIR/$IMAGE" -initrd "$W/overlay.cpio" -append "console=ttyS0" \
  -netdev "user,id=lan,net=192.168.1.0/24,host=192.168.1.2,dhcpstart=192.168.1.100,hostfwd=tcp:127.0.0.1:$PORT-192.168.1.1:8765" \
  -device pcnet,netdev=lan,romfile= \
  -serial "file:$LOG" -serial "unix:$W/serial.sock,server=on,wait=off" 2>"$W/qemu.log" &
VM=$!
n=0
until grep -q "^DEVICE READY" "$LOG" 2>/dev/null; do
  n=$((n + 1))
  if [ $n -ge 90 ] || ! kill -0 $VM 2>/dev/null; then
    tr -d '\r\000' < "$LOG" | grep -v "^TOKEN" | tail -60
    cat "$W/qemu.log"
    echo "the device did not get ready" >&2
    exit 1
  fi
  sleep 2
done
echo "OpenWrt $VERSION, malta/$KIND, ${MEMORY:-128} MB"
tr -d '\r\000' < "$LOG" > "$W/console"
sed -n '/^\[FAIL\]/,/^\[PASS\]/p; /^\[PASS\]/p' "$W/console" | grep -v "^TOKEN" | uniq
(umask 077; sed -n 's/^TOKEN //p' "$W/console" > "$W/token"; printf 'Authorization: Bearer %s\n' "$(cat "$W/token")" > "$W/auth")
sed -n 's/^CERT //p' "$W/console" > "$W/cert.pem"

mkdir "$W/transfer"
entry() {
  printf '[vms.%s]\nplatform = "unmanaged"\nguest_os = "linux"\ntoken_file = "%s"\n[vms.%s.channel]\n' "$1" "$W/token" "$1"
}
{
  printf '[server]\ntransfer_dir = "%s"\n' "$W/transfer"
  entry device; printf 'type = "network"\nurl = "https://127.0.0.1:%s"\nca_file = "%s"\n' "$PORT" "$W/cert.pem"
  entry device-serial; printf 'type = "pipe"\nendpoint = "%s"\n' "$W/serial.sock"
} > "$W/vms.toml"
"$PYTHON" "$HERE/../smoke.py" "$W/vms.toml" device device-serial && r=0 || r=$?
! grep -q "^\[FAIL\]" "$W/console" || r=1

# What the agent costs the device.
ask() {
  curl -s --cacert "$W/cert.pem" -H "@$W/auth" -H 'Content-Type: application/json' --data-binary "{\"command\": \"$1\"}" \
    "https://127.0.0.1:$PORT/exec" | "$PYTHON" -c 'import json, sys; print(json.load(sys.stdin)["stdout"], end="")'
}
ask 'grep -e ^VmHWM -e ^VmRSS /proc/`pidof vm-agent`/status; grep ^Mem /proc/meminfo' | tr -s ' \t' ' '
curl -s -o /dev/null -w 'TLS handshake: %{time_appconnect} s\n' --cacert "$W/cert.pem" "https://127.0.0.1:$PORT/health" || true
[ -z "${KEEP:-}" ] || { echo "config: $W/vms.toml. Press Enter to stop the device."; read -r _; }
exit $r
