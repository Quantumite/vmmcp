#!/bin/sh
# Runs the tests built for other CPU architectures, under qemu-user emulation.
# Needs qemu-user-static. usage: ./test-arch.sh [GOARCH...]
set -u
cd "$(dirname "$0")"
[ $# -gt 0 ] || set -- 386 arm arm64 riscv64 ppc64le s390x
W=$(mktemp -d)
trap 'rm -rf "$W"' EXIT
one() {
  case $1 in arm64) q=aarch64 ;; 386) q=i386 ;; *) q=$1 ;; esac
  mkdir "$W/$1"
  CGO_ENABLED=0 GOOS=linux GOARCH=$1 go test -c -o "$W/$1/t" . &&
    (cd "$W/$1" && "qemu-$q-static" ./t -test.v) > "$W/$1.log" 2>&1
  r=$?
  echo "$1: exit $r, $(grep -c '^--- PASS' "$W/$1.log") passed, $(grep -c '^--- FAIL' "$W/$1.log") failed"
  [ $r = 0 ] || { cat "$W/$1.log"; touch "$W/failed"; }
}
# Three at a time, because the tests measure timeouts.
while [ $# -gt 0 ]; do
  n=0
  while [ $# -gt 0 ] && [ $n -lt 3 ]; do one "$1" & shift; n=$((n + 1)); done
  wait
done
[ ! -e "$W/failed" ]
