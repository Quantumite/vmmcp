#!/bin/sh
# Builds every binary that the installers know, into dist/.
set -eu
cd "$(dirname "$0")"
for t in linux/amd64 linux/arm64 linux/arm linux/386 linux/riscv64 windows/amd64 windows/arm64; do
  os=${t%/*} arch=${t#*/} ext=
  [ $os = windows ] && ext=.exe
  CGO_ENABLED=0 GOOS=$os GOARCH=$arch go build -trimpath -ldflags='-s -w' -o "dist/vm-agent-$os-$arch$ext" .
done
