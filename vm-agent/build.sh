#!/bin/sh
# Builds every binary that the installers know, into dist/.
# VERSION=0.2.0 ./build.sh stamps that version into them; otherwise they report the one in ops.go.
set -eu
cd "$(dirname "$0")"
ldflags='-s -w'
if [ -n "${VERSION:-}" ]; then ldflags="$ldflags -X main.version=$VERSION"; fi
for t in linux/amd64 linux/arm64 linux/arm linux/386 linux/riscv64 windows/amd64 windows/arm64; do
  os=${t%/*} arch=${t#*/} ext=
  [ $os = windows ] && ext=.exe
  CGO_ENABLED=0 GOOS=$os GOARCH=$arch go build -trimpath -ldflags="$ldflags" -o "dist/vm-agent-$os-$arch$ext" .
done
