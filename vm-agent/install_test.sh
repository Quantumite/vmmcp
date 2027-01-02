#!/bin/sh
# Tests how install.sh picks a binary, with the script's own function. It installs nothing.
# usage: ./build.sh && sh install_test.sh
set -eu
cd "$(dirname "$0")"
eval "$(sed -n '/^binary_for() {$/,/^}$/p' install.sh)"
bad=0
is() { # expected, uname -m, a program of that machine
  got=$(binary_for "$2" "$3")
  [ "$got" = "$1" ] || { echo "$2 with $3: $got, expected $1"; bad=1; }
}
d=dist/vm-agent-linux
# The names that install.sh has always known must not change.
is amd64 x86_64 $d-amd64
is 386 i686 $d-386
is 386 i586 $d-386
is arm64 aarch64 $d-arm64
is arm armv7l $d-arm
is arm armv8l $d-arm
is riscv64 riscv64 $d-riscv64
is ppc64le ppc64le $d-amd64 # built by hand
is armv5 armv6l $d-armv5
is armv5 armv5tejl $d-armv5
# "uname -m" says the same for both byte orders.
is mips mips $d-mips
is mipsle mips $d-mipsle
is mips64 mips64 $d-mips64
is mips64le mips64 $d-mips64le
is mips mips64 $d-mips # a 64-bit kernel with 32-bit programs
is mipsle mips64 $d-mipsle
# Every name must be a file that build.sh makes.
for a in amd64 386 arm64 arm armv5 riscv64 mips mipsle mips64 mips64le; do
  [ -f "$d-$a" ] || { echo "build.sh makes no $d-$a"; bad=1; }
done
[ $bad = 0 ] && echo "ok"
