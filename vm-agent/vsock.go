package main

import (
	"context"
	"fmt"
	"io"
	"sync"
	"time"
)

const (
	vsockHostCID  = 2  // VMADDR_CID_HOST
	maxVsockConns = 32 // each connection runs one request at a time
)

// serveVsock serves the stream encoding to the host over vsock, reopening the
// listener when it fails.
func (a *Agent) serveVsock(ctx context.Context, port uint32) {
	last := ""
	for ctx.Err() == nil {
		ln, err := a.platform.ListenVsock(port)
		if err == nil {
			last = ""
			a.log.Info("listening on vsock", "port", port)
			err = a.acceptVsock(ctx, ln)
		}
		if ctx.Err() == nil && last != err.Error() { // log a lasting problem once
			last = err.Error()
			a.log.Error("vsock is not available, will keep trying", "error", last)
		}
		select {
		case <-ctx.Done():
		case <-time.After(2 * time.Second):
		}
	}
}

func (a *Agent) acceptVsock(ctx context.Context, ln VsockListener) error {
	var wg sync.WaitGroup
	defer wg.Wait()
	defer ln.Close()
	defer context.AfterFunc(ctx, func() { ln.Close() })()
	slots := make(chan struct{}, maxVsockConns)
	for {
		conn, cid, err := ln.Accept()
		if err != nil {
			return err
		}
		// Only the host may connect: not a program in this VM, nor another VM
		// where the hypervisor routes between them.
		if cid != vsockHostCID {
			a.log.Warn("refused a vsock connection that is not from the host", "cid", cid)
			conn.Close()
			continue
		}
		select {
		case slots <- struct{}{}:
		default:
			a.log.Warn("refused a vsock connection: too many are open")
			conn.Close()
			continue
		}
		wg.Add(1)
		go func(conn io.ReadWriteCloser) {
			defer wg.Done()
			defer func() { <-slots }()
			_ = a.serveStream(ctx, fmt.Sprintf("vsock:%d", cid), conn) // ends when the host hangs up
		}(conn)
	}
}
