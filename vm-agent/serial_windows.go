package main

import (
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"strings"
	"sync"
	"sync/atomic"

	"golang.org/x/sys/windows"
)

// serialPort uses overlapped I/O, because a plain COM handle runs reads and
// writes one after the other and a waiting read would block every write.
type serialPort struct {
	h      windows.Handle
	closed atomic.Bool
	users  sync.RWMutex
	rd, wr *overlapped
}

type overlapped struct {
	ov  windows.Overlapped
	n   uint32
	buf [32 << 10]byte
}

func (windowsPlatform) OpenSerial(name string, baud int) (io.ReadWriteCloser, error) {
	if !strings.HasPrefix(name, `\\`) {
		name = `\\.\` + name // needed from COM10 up
	}
	p16, err := windows.UTF16PtrFromString(name)
	if err != nil {
		return nil, err
	}
	h, err := windows.CreateFile(p16, windows.GENERIC_READ|windows.GENERIC_WRITE, 0, nil,
		windows.OPEN_EXISTING, windows.FILE_FLAG_OVERLAPPED, 0)
	if err != nil {
		return nil, &os.PathError{Op: "open", Path: name, Err: err}
	}
	p := &serialPort{h: h, rd: &overlapped{}, wr: &overlapped{}}
	if err := p.configure(baud); err != nil {
		windows.CloseHandle(h)
		return nil, &os.PathError{Op: "configure", Path: name, Err: err}
	}
	return p, nil
}

func (p *serialPort) configure(baud int) error {
	var dcb windows.DCB
	dcb.DCBlength = 28
	if err := windows.GetCommState(p.h, &dcb); err != nil {
		return err
	}
	if baud <= 0 || int64(baud) > math.MaxUint32 {
		return fmt.Errorf("unsupported serial_baud %d", baud)
	}
	dcb.BaudRate = uint32(baud)
	dcb.Flags = 1 | 1<<4 | 1<<12 // binary, DTR on, RTS on; no parity check or flow control
	dcb.ByteSize, dcb.Parity, dcb.StopBits = 8, 0, 0
	// There is no flow control, so bytes that arrive while the driver's input buffer is full are lost.
	// The default buffer lost bytes in every 1 MiB put on a Hyper-V COM port. The driver may round or
	// refuse the size, and the port still works if it does, so the error is ignored.
	_ = windows.SetupComm(p.h, 1<<20, 64<<10)
	if err := windows.SetCommState(p.h, &dcb); err != nil {
		return err
	}
	// A read ends after a 5 ms gap in the data, or after half a second. The usual
	// "all ones" setting, which ends it at the first byte, hangs under Wine.
	if err := windows.SetCommTimeouts(p.h, &windows.CommTimeouts{
		ReadIntervalTimeout: 5, ReadTotalTimeoutConstant: 500,
		WriteTotalTimeoutMultiplier: 2, WriteTotalTimeoutConstant: 10000,
	}); err != nil {
		return err
	}
	for _, o := range []*overlapped{p.rd, p.wr} {
		ev, err := windows.CreateEvent(nil, 1, 0, nil)
		if err != nil {
			return err
		}
		o.ov.HEvent = ev
	}
	return nil
}

func (p *serialPort) wait(o *overlapped, err error) (int, error) {
	if errors.Is(err, windows.ERROR_IO_PENDING) {
		err = windows.GetOverlappedResult(p.h, &o.ov, &o.n, true)
	}
	if errors.Is(err, windows.WAIT_TIMEOUT) {
		err = nil // Wine reports an elapsed timeout as an error, Windows as success
	}
	return int(o.n), err
}

func (p *serialPort) Read(b []byte) (int, error) {
	p.users.RLock()
	defer p.users.RUnlock()
	for !p.closed.Load() {
		p.rd.n = 0
		n, err := p.wait(p.rd, windows.ReadFile(p.h, p.rd.buf[:min(len(b), len(p.rd.buf))], &p.rd.n, &p.rd.ov))
		if n > 0 || err != nil {
			return copy(b, p.rd.buf[:n]), err
		}
	}
	return 0, os.ErrClosed
}

func (p *serialPort) Write(b []byte) (int, error) {
	p.users.RLock()
	defer p.users.RUnlock()
	sent := 0
	for sent < len(b) {
		if p.closed.Load() {
			return sent, os.ErrClosed
		}
		p.wr.n = 0
		k := copy(p.wr.buf[:], b[sent:])
		n, err := p.wait(p.wr, windows.WriteFile(p.h, p.wr.buf[:k], &p.wr.n, &p.wr.ov))
		sent += n
		if err != nil {
			return sent, err
		}
		if n == 0 {
			return sent, errors.New("serial write timed out")
		}
	}
	return sent, nil
}

func (p *serialPort) Close() error {
	if p.closed.Swap(true) {
		return nil
	}
	_ = windows.CancelIoEx(p.h, nil) // wakes a blocked read; fails if none is waiting
	p.users.Lock()
	defer p.users.Unlock()
	windows.CloseHandle(p.rd.ov.HEvent)
	windows.CloseHandle(p.wr.ov.HEvent)
	return windows.CloseHandle(p.h)
}
