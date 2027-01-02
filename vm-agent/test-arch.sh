#!/bin/sh
# Runs the tests built for other CPU architectures, under qemu-user emulation.
# Needs qemu-user-static 8 or so: programs crash or hang in 6.2, which Ubuntu 22.04 has.
# usage: ./test-arch.sh [ARCH...], with the names that build.sh uses
set -u
cd "$(dirname "$0")"
[ $# -gt 0 ] || set -- 386 arm armv5 arm64 mips mipsle mips64 mips64le riscv64 ppc64le s390x
export CGO_ENABLED=0 GOOS=linux GOMIPS=softfloat GOMIPS64=softfloat
W=$(mktemp -d)
trap 'rm -rf "$W"' EXIT
one() {
  # QEMU's own choice of processor can do more than the devices a build is for: it would also run
  # a build that needs a floating point unit. So name the least one that each build promises.
  goarch=$1 goarm=7 cpu=
  case $1 in
    386) q=i386 ;;
    arm) q=arm cpu=cortex-a9 ;;
    armv5) q=arm goarch=arm goarm=5 cpu=arm926 ;;
    arm64) q=aarch64 ;;
    mips) q=mips cpu=4Kc ;;
    mipsle) q=mipsel cpu=4Kc ;;
    mips64) q=mips64 cpu=5Kc ;;
    mips64le) q=mips64el cpu=5Kc ;;
    *) q=$1 ;;
  esac
  mkdir "$W/$1"
  GOARCH=$goarch GOARM=$goarm go test -c -o "$W/$1/t" . &&
    (cd "$W/$1" && "qemu-$q-static" ${cpu:+-cpu $cpu} ./t -test.v -test.timeout=5m) > "$W/$1.log" 2>&1
  r=$?
  echo "$1: exit $r, $(grep -c '^--- PASS' "$W/$1.log") passed, $(grep -c '^--- FAIL' "$W/$1.log") failed, $(grep -c '^--- SKIP' "$W/$1.log") skipped"
  [ $r = 0 ] || { cat "$W/$1.log"; touch "$W/failed"; }
}
# Three at a time, because the tests measure timeouts.
while [ $# -gt 0 ]; do
  n=0
  while [ $# -gt 0 ] && [ $n -lt 3 ]; do one "$1" & shift; n=$((n + 1)); done
  wait
done
[ ! -e "$W/failed" ]
