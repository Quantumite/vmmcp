#!/bin/sh
# Installs vm-agent on a Linux VM. Run as root, beside the vm-agent binary.
set -eu

usage() {
  cat <<'U'
usage: install.sh [--listen IP:PORT] [--serial PORT[,PORT]] [--vsock PORT]
                  [--full-control] [--no-tls]
       install.sh --uninstall

  --listen        network channel, for example 192.168.56.10:8765
  --serial        serial channel, for example /dev/ttyS1
  --vsock         direct host connection on KVM/QEMU, for example 8765
  --full-control  run as root; a new install defaults to an unprivileged
                  "vm-agent" user, and an upgrade keeps the account in use
  --no-tls        plain HTTP: the token crosses the network in the clear
With no channel option, only the one-shot command for guest tools
is set up, and no service runs. Run it again to upgrade: the config, token and
channels are kept.
U
}
die() { echo "install.sh: $*" >&2; exit 1; }

LISTEN= SERIAL= VSOCK= RUNAS= NOTLS= UNINSTALL=
while [ $# -gt 0 ]; do
  case $1 in
    --listen) LISTEN=${2:?}; shift ;;
    --serial) SERIAL=${2:?}; shift ;;
    --vsock) VSOCK=${2:?}; shift ;;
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

if [ -n "$UNINSTALL" ]; then
  systemctl disable --now vm-agent 2>/dev/null || true
  rm -f "$BIN" "$UNIT" "$RULE"
  systemctl daemon-reload || true
  echo "Removed the program and its service. The config and token are still in $ETC."
  exit 0
fi

# An upgrade keeps the account that the service already uses.
[ -n "$RUNAS" ] || RUNAS=$(sed -n 's/^User=//p' "$UNIT" 2>/dev/null || true)
RUNAS=${RUNAS:-vm-agent}

HERE=$(cd "$(dirname "$0")" && pwd)
case $(uname -m) in
  x86_64) ARCH=amd64 ;; i?86) ARCH=386 ;; aarch64) ARCH=arm64 ;; armv7*|armv8l) ARCH=arm ;; riscv64) ARCH=riscv64 ;;
  *) ARCH=$(uname -m) ;; # no ready-made binary; one built by hand can be here as "vm-agent"
esac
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
done

if [ "$RUNAS" != root ] && ! id "$RUNAS" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir /var/lib/vm-agent --shell /usr/sbin/nologin "$RUNAS"
fi

cp "$SRC" "$BIN.new"
chmod 755 "$BIN.new"
mv "$BIN.new" "$BIN" # a rename, because a running binary cannot be overwritten

if [ -e "$ETC/config.json" ]; then
  echo "Keeping the existing $ETC/config.json; the channel options were ignored."
else
  "$BIN" init -dir "$ETC" ${LISTEN:+-listen "$LISTEN"} ${SERIAL:+-serial "$SERIAL"} ${VSOCK:+-vsock "$VSOCK"} $NOTLS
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

command -v systemctl >/dev/null || die "systemd not found; start this yourself: $BIN run"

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
