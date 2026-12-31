//go:build !amd64

package main

var hostArch Arch = portableArch{}
