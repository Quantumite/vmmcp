#!/bin/sh
# Builds every binary that the installers know, into dist/.
# VERSION=0.2.0 ./build.sh stamps that version into them; otherwise they report the one in ops.go.
set -eu
cd "$(dirname "$0")"
ldflags='-s -w'
if [ -n "${VERSION:-}" ]; then ldflags="$ldflags -X main.version=$VERSION"; fi
# Many MIPS devices have no floating point unit, and a soft-float program runs on all of them.
export CGO_ENABLED=0 GOMIPS=softfloat GOMIPS64=softfloat
for t in linux/amd64 linux/arm64 linux/arm linux/armv5 linux/386 linux/riscv64 \
  linux/mips linux/mipsle linux/mips64 linux/mips64le windows/amd64 windows/arm64; do
  os=${t%/*} arch=${t#*/} ext=
  [ $os = windows ] && ext=.exe
  case $arch in
    armv5) goarch=arm goarm=5 ;; # ARMv5 and ARMv6, and ARMv7 without a floating point unit
    *) goarch=$arch goarm=7 ;;
  esac
  GOOS=$os GOARCH=$goarch GOARM=$goarm go build -trimpath -ldflags="$ldflags" -o "dist/vm-agent-$os-$arch$ext" .
done
