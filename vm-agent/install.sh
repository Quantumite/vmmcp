#!/bin/sh
# Installs vm-agent on a Linux VM, or on a device with OpenWrt. Run as root, beside the vm-agent binary.
set -eu

usage() {
  cat <<'U'
usage: install.sh [--listen IP:PORT] [--serial PORT[,PORT]] [--vsock PORT]
                  [--tls-names NAME[,NAME]] [--full-control] [--no-tls]
       install.sh --uninstall

  --listen        network channel, for example 192.168.56.10:8765
  --serial        serial channel, for example /dev/ttyS1
  --vsock         direct host connection on KVM/QEMU, for example 8765
  --tls-names     more addresses or names that the host reaches this machine
                  by, for example after a forwarded port
  --full-control  run as root; a new install defaults to an unprivileged
                  "vm-agent" user, and an upgrade keeps the account in use.
                  OpenWrt needs this: it has no tool to make that user
  --no-tls        plain HTTP: the token crosses the network in the clear
With no channel option, only the one-shot command for guest tools
is set up, and no service runs. Run it again to upgrade: the config, token and
channels are kept.
U
}
die() { echo "install.sh: $*" >&2; exit 1; }

LISTEN= SERIAL= VSOCK= NAMES= RUNAS= NOTLS= UNINSTALL=
while [ $# -gt 0 ]; do
  case $1 in
    --listen) LISTEN=${2:?}; shift ;;
    --serial) SERIAL=${2:?}; shift ;;
    --vsock) VSOCK=${2:?}; shift ;;
    --tls-names) NAMES=${2:?}; shift ;;
    --full-control) RUNAS=root ;;
    --no-tls) NOTLS=-no-tls ;;
    --uninstall) UNINSTALL=1 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
done
[ "$(id -u)" = 0 ] || die "run it as root"

BIN=/usr/local/bin/vm-agent
ETC=/etc/vm-agent
UNIT=/etc/systemd/system/vm-agent.service
RULE=/etc/udev/rules.d/60-vm-agent.rules
RC=/etc/init.d/vm-agent # OpenWrt
PROCD=
if ! command -v systemctl >/dev/null && [ -x /sbin/procd ] && [ -e /etc/rc.common ]; then PROCD=1; fi

if [ -n "$UNINSTALL" ]; then
  if [ -n "$PROCD" ]; then
    if [ -x "$RC" ]; then "$RC" disable || true; "$RC" stop || true; fi
    rm -f "$BIN" "$RC"
  else
    systemctl disable --now vm-agent 2>/dev/null || true
    rm -f "$BIN" "$UNIT" "$RULE"
    systemctl daemon-reload || true
  fi
  echo "Removed the program and its service. The config and token are still in $ETC."
  exit 0
fi

# An upgrade keeps the account that the service already uses.
[ -n "$RUNAS" ] || RUNAS=$(sed -n 's/^User=//p' "$UNIT" 2>/dev/null || true)
if [ -z "$RUNAS" ] && [ -n "$PROCD" ] && [ -e "$RC" ]; then RUNAS=root; fi
RUNAS=${RUNAS:-vm-agent}
# The OpenWrt service below runs as root, also where a package has added useradd. So root must be asked for.
if [ -n "$PROCD" ] && [ "$RUNAS" != root ]; then
  die "on OpenWrt the agent runs as root, and whoever holds its token controls the device. If that is what you want, add --full-control"
fi

HERE=$(cd "$(dirname "$0")" && pwd)
# Names the ready-made binary for a machine. $1 is what "uname -m" says, $2 a program that runs here.
# For MIPS, "uname -m" does not say the byte order, so read it from that program's file. Counting from
# 0, byte 4 of an ELF file is 2 for 64 bit, and byte 5 is 1 for little-endian. Starting each binary to
# see which one works is not safe: some shells run a file that the kernel refuses as a script.
binary_for() {
  case $1 in
    x86_64) echo amd64 ;; i?86) echo 386 ;; aarch64) echo arm64 ;; armv7*|armv8l) echo arm ;; riscv64) echo riscv64 ;;
    armv5*|armv6*) echo armv5 ;;
    mips|mips64)
      # A 64-bit kernel often has 32-bit programs only. Then it surely runs those, so use that agent.
      bits= order=
      [ "$(dd if="$2" bs=1 skip=4 count=1 2>/dev/null)" != "$(printf '\002')" ] || bits=64
      [ "$(dd if="$2" bs=1 skip=5 count=1 2>/dev/null)" != "$(printf '\001')" ] || order=le
      echo "mips$bits$order" ;;
    *) echo "$1" ;; # no ready-made binary; one built by hand can be here as "vm-agent"
  esac
}
ARCH=$(binary_for "$(uname -m)" /bin/sh)
SRC=
for f in "$HERE/vm-agent-linux-$ARCH" "$HERE/dist/vm-agent-linux-$ARCH" "$HERE/vm-agent"; do
  [ -f "$f" ] && { SRC=$f; break; }
done
[ -n "$SRC" ] || die "vm-agent-linux-$ARCH is not beside this script. Build it as README.md says and put it here as vm-agent"

# A login console on the same port would swallow the requests.
for p in $(echo "$SERIAL" | tr , ' '); do
  tty=${p#/dev/}
  if systemctl is-active --quiet "serial-getty@$tty.service" 2>/dev/null; then
    die "$p has a login console. Use another port, or run: systemctl disable --now serial-getty@$tty"
  fi
  [ -n "$PROCD" ] || continue
  if grep -q "^$tty:" /etc/inittab; then
    die "$p has a login console. Use another port, or delete the line that starts with $tty: from /etc/inittab and restart"
  fi
  # The kernel writes its messages there, and "askconsole" in /etc/inittab puts a login there.
  if grep -qw "$tty" /sys/class/tty/console/active; then die "$p is the system's console. Use another port"; fi
done

if [ "$RUNAS" != root ] && ! id "$RUNAS" >/dev/null 2>&1; then
  command -v useradd >/dev/null || die "there is no useradd here to make the user $RUNAS. To run the agent as root instead, add --full-control"
  useradd --system --create-home --home-dir /var/lib/vm-agent --shell /usr/sbin/nologin "$RUNAS"
fi

mkdir -p "$(dirname "$BIN")"
# The old binary stays until the new one is complete, so an upgrade needs room for both.
cp "$SRC" "$BIN.new" || { rm -f "$BIN.new"; die "cannot write $BIN.new. Check that there is room for it. An agent that was installed before is unchanged"; }
chmod 755 "$BIN.new"
mv "$BIN.new" "$BIN" # a rename, because a running binary cannot be overwritten

if [ -e "$ETC/config.json" ]; then
  echo "Keeping the existing $ETC/config.json; the channel options were ignored."
else
  "$BIN" init -dir "$ETC" ${LISTEN:+-listen "$LISTEN"} ${SERIAL:+-serial "$SERIAL"} ${VSOCK:+-vsock "$VSOCK"} \
    ${NAMES:+-tls-names "$NAMES"} $NOTLS
fi
if [ "$RUNAS" = root ]; then GROUP=root; else GROUP=$(id -gn "$RUNAS"); fi
chown -R "root:$GROUP" "$ETC"
chmod 750 "$ETC"
for f in config.json token key.pem; do [ ! -e "$ETC/$f" ] || chmod 640 "$ETC/$f"; done
"$BIN" check -config "$ETC/config.json"

if ! grep -Eq '"(listen|serial|vsock)"' "$ETC/config.json"; then
  sync # a power cut soon after must not leave empty files
  echo "Installed for guest tools only: $BIN oneshot. No service is running."
  exit 0
fi

if [ -n "$PROCD" ]; then
  cat > "$RC" <<U
#!/bin/sh /etc/rc.common
# VM agent: runs commands and moves files for an authenticated host
START=95
USE_PROCD=1

start_service() {
	procd_open_instance
	procd_set_param command $BIN run -config $ETC/config.json
	procd_set_param respawn 3600 2 0 # for ever: the address may not be up yet at boot
	procd_set_param stderr 1
	procd_close_instance
}
U
  chmod 755 "$RC"
  "$RC" enable
  "$RC" restart
  sync # a power cut soon after must not leave empty files
  echo "Installed and started as root. Log: logread -e vm-agent"
  exit 0
fi

command -v systemctl >/dev/null || die "neither systemd nor OpenWrt's procd found. The agent is installed; have your system start this at boot, as user $RUNAS: $BIN run -config $ETC/config.json"

# virtio-serial ports belong to root alone unless a rule says otherwise.
if getent group dialout >/dev/null && [ -d "$(dirname "$RULE")" ]; then
  echo 'SUBSYSTEM=="virtio-ports", ATTR{name}=="vm-agent", GROUP="dialout", MODE="0660"' > "$RULE"
  udevadm control --reload 2>/dev/null && udevadm trigger --subsystem-match=virtio-ports 2>/dev/null || true
fi
GROUPS_LINE=
getent group dialout >/dev/null && GROUPS_LINE="SupplementaryGroups=dialout"
cat > "$UNIT" <<U
[Unit]
Description=VM agent: runs commands and moves files for an authenticated host
After=network-online.target
Wants=network-online.target
# Keep trying when the address is not up yet at boot.
StartLimitIntervalSec=0

[Service]
ExecStart=$BIN run -config $ETC/config.json
User=$RUNAS
$GROUPS_LINE
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
U
systemctl daemon-reload
systemctl enable vm-agent
systemctl restart vm-agent
sync # a power cut soon after must not leave empty files
echo "Installed and started as user $RUNAS. Log: journalctl -u vm-agent"
