package main

import (
	"fmt"
	"io"

	"golang.org/x/sys/unix"
)

// vsockListener accepts connections from the host over AF_VSOCK. The guest
// kernel picks the transport: virtio on KVM/QEMU.
type vsockListener struct{ *fdPort }

func (linuxPlatform) ListenVsock(port uint32) (VsockListener, error) {
	// Creating the socket makes the kernel load its vsock module.
	fd, err := unix.Socket(unix.AF_VSOCK, unix.SOCK_STREAM|unix.SOCK_NONBLOCK|unix.SOCK_CLOEXEC, 0)
	if err != nil {
		return nil, fmt.Errorf("vsock: %w", err)
	}
	if err = unix.Bind(fd, &unix.SockaddrVM{CID: unix.VMADDR_CID_ANY, Port: port}); err == nil {
		err = unix.Listen(fd, 16)
	}
	if err != nil {
		unix.Close(fd)
		return nil, fmt.Errorf("vsock port %d: %w", port, err)
	}
	return vsockListener{&fdPort{fd: fd}}, nil
}

func (l vsockListener) Accept() (conn io.ReadWriteCloser, cid uint32, err error) {
	_, err = l.do(unix.POLLIN, func() (int, error) {
		fd, sa, err := unix.Accept4(l.fd, unix.SOCK_NONBLOCK|unix.SOCK_CLOEXEC)
		if err != nil {
			return 0, err
		}
		if vm, ok := sa.(*unix.SockaddrVM); ok {
			cid = vm.CID
		}
		conn = &fdPort{fd: fd}
		return 0, nil
	})
	return conn, cid, err
}
