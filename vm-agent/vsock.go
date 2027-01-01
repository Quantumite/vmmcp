package main

import (
	"context"
	"fmt"
	"io"
	"log/slog"
	"slices"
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

// vsockPeers is the open vsock connections, oldest first. Any user of the host
// can open them, so the ones that have not sent the token give way to new
// ones: see protocol/PROTOCOL.md, "Vsock".
type vsockPeers struct {
	log *slog.Logger

	mu       sync.Mutex
	open     []*vsockPeer
	warned   time.Time // one log line per minute: a flood of connections must not fill the log
	unlogged int
}

type vsockPeer struct {
	conn   io.Closer
	authed bool
}

// add takes a new connection in. When all places are taken it closes the
// connection that has waited longest without sending the token; if every one
// has sent it, add returns nil and the new connection is not taken.
func (s *vsockPeers) add(conn io.Closer) *vsockPeer {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.open) >= maxVsockConns {
		i := slices.IndexFunc(s.open, func(p *vsockPeer) bool { return !p.authed })
		if i >= 0 {
			_ = s.open[i].conn.Close() // its read fails, and its goroutine ends
			s.open = slices.Delete(s.open, i, i+1)
		}
		s.unlogged++
		if time.Since(s.warned) >= time.Minute {
			s.log.Warn("vsock connections are all in use: closed or refused some", "count", s.unlogged)
			s.warned, s.unlogged = time.Now(), 0
		}
		if i < 0 {
			return nil
		}
	}
	p := &vsockPeer{conn: conn}
	s.open = append(s.open, p)
	return p
}

// authorize records that p sent the token, so that it is never closed to make
// room. It returns false if p was closed for that a moment ago.
func (s *vsockPeers) authorize(p *vsockPeer) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !slices.Contains(s.open, p) {
		return false
	}
	p.authed = true
	return true
}

func (s *vsockPeers) remove(p *vsockPeer) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if i := slices.Index(s.open, p); i >= 0 {
		s.open = slices.Delete(s.open, i, i+1)
	}
}

// serveVsock serves the stream encoding to the host over vsock, reopening the
// listener when it fails.
func (a *Agent) serveVsock(ctx context.Context, port uint32) {
	// Connections outlive the listener that accepted them, so a failed Accept
	// does not keep new connections out until every old one has closed.
	var conns sync.WaitGroup
	defer conns.Wait()
	peers := &vsockPeers{log: a.log}
	last := ""
	for ctx.Err() == nil {
		ln, err := a.platform.ListenVsock(port)
		if err == nil {
			last = ""
			a.log.Info("listening on vsock", "port", port)
			err = a.acceptVsock(ctx, ln, &conns, peers)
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

func (a *Agent) acceptVsock(ctx context.Context, ln VsockListener, conns *sync.WaitGroup, peers *vsockPeers) error {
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
		peer := peers.add(conn)
		if peer == nil { // every connection has sent the token: the host's own are all in use
			conn.Close()
			continue
		}
		conns.Add(1)
		go func(conn io.ReadWriteCloser) {
			defer conns.Done()
			defer peers.remove(peer)
			authorize := func() bool { return peers.authorize(peer) }
			_ = a.serveStreamWithin(ctx, fmt.Sprintf("vsock:%d", cid), conn, vsockAuthWithin, authorize) // ends when the host hangs up
		}(conn)
	}
}
