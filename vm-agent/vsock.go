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

// vsockAuthWithin is how long a connection may stay open without a request
// that has the right token. Any user of the host can connect, and each
// connection takes one of maxVsockConns.
var vsockAuthWithin = 10 * time.Second

// serveVsock serves the stream encoding to the host over vsock, reopening the
// listener when it fails.
func (a *Agent) serveVsock(ctx context.Context, port uint32) {
	// Connections outlive the listener that accepted them, so a failed Accept
	// does not keep new connections out until every old one has closed.
	var conns sync.WaitGroup
	defer conns.Wait()
	slots := make(chan struct{}, maxVsockConns)
	last := ""
	for ctx.Err() == nil {
		ln, err := a.platform.ListenVsock(port)
		if err == nil {
			last = ""
			a.log.Info("listening on vsock", "port", port)
			err = a.acceptVsock(ctx, ln, &conns, slots)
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

func (a *Agent) acceptVsock(ctx context.Context, ln VsockListener, conns *sync.WaitGroup, slots chan struct{}) error {
	defer ln.Close()
	defer context.AfterFunc(ctx, func() { ln.Close() })()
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
		conns.Add(1)
		go func(conn io.ReadWriteCloser) {
			defer conns.Done()
			defer func() { <-slots }()
			_ = a.serveStreamWithin(ctx, fmt.Sprintf("vsock:%d", cid), conn, vsockAuthWithin) // ends when the host hangs up
		}(conn)
	}
}
