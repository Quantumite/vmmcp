package main

import (
	"errors"
	"fmt"
	"io"
	"os"
	"sync"
	"sync/atomic"

	"golang.org/x/sys/unix"
)

var bauds = map[int]uint32{9600: unix.B9600, 19200: unix.B19200, 38400: unix.B38400, 57600: unix.B57600,
	115200: unix.B115200, 230400: unix.B230400, 460800: unix.B460800, 921600: unix.B921600}

// fdPort is a tty, a virtio-serial port or a vsock connection. Calls poll in short steps so
// that Close can always finish.
type fdPort struct {
	fd     int
	closed atomic.Bool
	users  sync.RWMutex // held for reading while fd is in use
}

func (linuxPlatform) OpenSerial(name string, baud int) (io.ReadWriteCloser, error) {
	fd, err := unix.Open(name, unix.O_RDWR|unix.O_NOCTTY|unix.O_NONBLOCK|unix.O_CLOEXEC, 0)
	if err != nil {
		return nil, &os.PathError{Op: "open", Path: name, Err: err}
	}
	t, err := unix.IoctlGetTermios(fd, unix.TCGETS)
	if err == nil { // virtio-serial ports are not ttys and need no settings
		speed, ok := bauds[baud]
		if !ok {
			unix.Close(fd)
			return nil, fmt.Errorf("unsupported serial_baud %d", baud)
		}
		t.Iflag, t.Oflag, t.Lflag = 0, 0, 0
		t.Cflag = unix.CS8 | unix.CREAD | unix.CLOCAL | speed
		t.Ispeed, t.Ospeed = speed, speed
		t.Cc[unix.VMIN], t.Cc[unix.VTIME] = 1, 0
		if err := unix.IoctlSetTermios(fd, unix.TCSETS, t); err != nil {
			unix.Close(fd)
			return nil, &os.PathError{Op: "configure", Path: name, Err: err}
		}
		_ = unix.IoctlSetInt(fd, unix.TCFLSH, unix.TCIOFLUSH) // drop stale bytes; best effort
	}
	return &fdPort{fd: fd}, nil
}

func (p *fdPort) do(event int16, call func() (int, error)) (int, error) {
	p.users.RLock()
	defer p.users.RUnlock()
	for !p.closed.Load() {
		fds := []unix.PollFd{{Fd: int32(p.fd), Events: event}} //nolint:gosec // a file descriptor fits in int32
		if n, err := unix.Poll(fds, 200); n == 0 || errors.Is(err, unix.EINTR) {
			continue
		} else if err != nil {
			return 0, err
		}
		n, err := call()
		if errors.Is(err, unix.EAGAIN) || errors.Is(err, unix.EINTR) {
			continue
		}
		return max(n, 0), err
	}
	return 0, os.ErrClosed
}

func (p *fdPort) Read(b []byte) (int, error) {
	n, err := p.do(unix.POLLIN, func() (int, error) { return unix.Read(p.fd, b) })
	if n == 0 && err == nil {
		err = io.EOF // the host end is closed
	}
	return n, err
}

// maxPortWrite keeps vsock packets small. With a newer guest kernel (Ubuntu
// 6.8.0-163), one 64 KiB write over vsock never arrived at the user-space device
// vhost-device-vsock 0.4.0; 16 KiB writes did. Newer kernels send large packets
// in fragments, which is the likely cause.
const maxPortWrite = 16 << 10

func (p *fdPort) Write(b []byte) (int, error) {
	sent := 0
	for sent < len(b) {
		n, err := p.do(unix.POLLOUT, func() (int, error) { return unix.Write(p.fd, b[sent:min(len(b), sent+maxPortWrite)]) })
		if err != nil {
			return sent, err
		}
		sent += n
	}
	return sent, nil
}

func (p *fdPort) Close() error {
	if p.closed.Swap(true) {
		return nil
	}
	p.users.Lock()
	defer p.users.Unlock()
	return unix.Close(p.fd)
}
