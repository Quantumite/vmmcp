#!/bin/sh
# Adds an ARM64 guest to the folder: an Ubuntu kernel, and a tiny system in memory with busybox and the
# VM agent. It proves that the guest's architecture can differ from the host's. Needs curl, cpio, dpkg-deb.
# usage: build_arm64.sh DIR AGENT_DIR
set -eu
DIR=$(realpath "${1:?usage: build_arm64.sh DIR AGENT_DIR}")
AGENT=$(realpath "${2:?usage: build_arm64.sh DIR AGENT_DIR}")
PORTS=${PORTS:-http://ports.ubuntu.com/ubuntu-ports}
W=$(mktemp -d)
trap 'rm -rf "$W"' EXIT
if [ ! -e "$DIR/vmlinuz-arm64" ] || [ ! -e "$DIR/busybox-arm64" ]; then
  curl -sSf "$PORTS/dists/noble/main/binary-arm64/Packages.gz" | gunzip > "$W/packages"
  fetch() { # package-name-pattern: download, check and unpack
    awk -v want="^Package: $1\$" '$0 ~ want {p=1} p && /^(Filename|SHA256):/ {print $2} /^$/ {if (p) exit}' "$W/packages" > "$W/found"
    curl -sSf -o "$W/x.deb" "$PORTS/$(sed -n 1p "$W/found")"
    echo "$(sed -n 2p "$W/found")  $W/x.deb" | sha256sum -c --quiet
    dpkg-deb -x "$W/x.deb" "$W/x"
  }
  fetch 'busybox-static'
  fetch 'linux-image-[0-9.-]*-generic'
  cp "$(find "$W/x" -name busybox -type f)" "$DIR/busybox-arm64"
  cp "$W"/x/boot/vmlinuz-* "$DIR/vmlinuz-arm64"
fi
R=$W/root
mkdir -p "$R/bin" "$R/proc" "$R/sys" "$R/dev" "$R/tmp" "$R/etc/vm-agent"
cp "$DIR/busybox-arm64" "$R/bin/busybox"
for a in sh mount uname sleep cat sha256sum chmod echo; do ln -s busybox "$R/bin/$a"; done
cp "$AGENT/dist/vm-agent-linux-arm64" "$R/bin/vm-agent"
printf 'arm64-test-token-0123456789-0123456789' > "$R/etc/vm-agent/token"
chmod 600 "$R/etc/vm-agent/token"
cp "$R/etc/vm-agent/token" "$DIR/token-arm64"
echo '{"token_file":"token","serial":["/dev/vport0p1"],"default_cwd":"/"}' > "$R/etc/vm-agent/config.json"
printf '#!/bin/sh\nexport PATH=/bin\nmount -t proc p /proc; mount -t sysfs s /sys; mount -t devtmpfs d /dev\nexec vm-agent run\n' > "$R/init"
chmod +x "$R/init" "$R/bin/vm-agent" "$R/bin/busybox"
(cd "$R" && find . | cpio -o -H newc 2>/dev/null | gzip -1) > "$DIR/initrd-arm64.gz"
echo "built the ARM64 guest in $DIR"
