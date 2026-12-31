#!/bin/sh
# Builds the throwaway Ubuntu guest for the end-to-end tests. It has systemd, Python and the QEMU guest
# agent, but not the VM agent: the tests install that. Run as root on Debian or Ubuntu with
# debootstrap and e2fsprogs. Safe to run again: an existing guest is kept.
# usage: build_guest.sh DIR [amd64]
set -eu
DIR=${1:?usage: build_guest.sh DIR}
MIRROR=${MIRROR:-http://archive.ubuntu.com/ubuntu}
mkdir -p "$DIR"
cd "$DIR"
[ ! -e disk.img ] || { echo "$DIR/disk.img exists already"; exit 0; }
if [ ! -e root/.built ]; then
  debootstrap --variant=minbase --components=main,universe \
    --include=systemd-sysv,udev,dbus,iproute2,python3-minimal,qemu-guest-agent,linux-image-virtual \
    noble root "$MIRROR"
  touch root/.built
fi
echo vmmcp-guest > root/etc/hostname
cat > root/etc/fstab <<'F'
/dev/vda / ext4 defaults 0 1
vmshare /mnt/share 9p trans=virtio,version=9p2000.L,nofail 0 0
F
mkdir -p root/mnt/share
cat > root/etc/systemd/network/10-test.network <<'N'
[Match]
Name=en* eth*
[Network]
Address=192.168.122.50/24
N
mkdir -p root/etc/systemd/system/multi-user.target.wants
ln -sf /usr/lib/systemd/system/systemd-networkd.service root/etc/systemd/system/multi-user.target.wants/
cp root/boot/vmlinuz-* vmlinuz
truncate -s 2G disk.img.new
mkfs.ext4 -q -d root disk.img.new
mv disk.img.new disk.img
rm -rf root
echo "built $DIR/disk.img"
