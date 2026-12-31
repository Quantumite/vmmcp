package main

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"io"
	"sync"
	"time"
)

// streamClient is the host's side of the stream encoding, for the service to
// send requests to a desktop helper. One request at a time; after an error the
// caller closes it, because the other end may still be in the old request.
type streamClient struct {
	rw     io.ReadWriteCloser
	frames chan *frame   // frames with an ack or a status; closed when the channel fails
	done   chan struct{} // closed when the channel has failed or been closed
	once   sync.Once
}

var errChannelClosed = errors.New("the channel closed")

func newStreamClient(rw io.ReadWriteCloser) *streamClient {
	c := &streamClient{rw: rw, frames: make(chan *frame, 16), done: make(chan struct{})}
	go func() {
		defer close(c.frames)
		var d decoder
		buf := make([]byte, 32<<10)
		for {
			n, err := rw.Read(buf)
			d.buf = append(d.buf, buf[:n]...)
			for f := d.next(); f != nil; f = d.next() {
				select {
				case c.frames <- f:
				case <-c.done:
					return
				}
			}
			if err != nil {
				c.Close()
				return
			}
		}
	}()
	return c
}

func (c *streamClient) Close() error {
	var err error
	c.once.Do(func() { close(c.done); err = c.rw.Close() })
	return err
}

// Closed reports whether the channel has failed or been closed.
func (c *streamClient) Closed() bool {
	select {
	case <-c.done:
		return true
	default:
		return false
	}
}

// recv returns the next frame, waiting at most wait.
func (c *streamClient) recv(ctx context.Context, wait time.Duration) (*frame, error) {
	t := time.NewTimer(wait)
	defer t.Stop()
	select {
	case f, ok := <-c.frames:
		if !ok {
			return nil, errChannelClosed
		}
		return f, nil
	case <-t.C:
		return nil, errors.New("no answer in time")
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

func (c *streamClient) write(h frameHeader, body []byte) error {
	h.V = 1
	_, err := c.rw.Write(encodeFrame(h, body))
	return err
}

// call sends one request and returns the response's status and body. wait is
// how long the response may take once the request is sent.
func (c *streamClient) call(ctx context.Context, op string, body []byte, wait time.Duration) (int, []byte, error) {
	b := make([]byte, 8)
	rand.Read(b)
	id := hex.EncodeToString(b)
	// next returns the next frame of this request, skipping stale ones.
	next := func(wait time.Duration) (*frame, error) {
		deadline := time.Now().Add(wait)
		for {
			f, err := c.recv(ctx, time.Until(deadline))
			if err != nil || (f.h.ID == id && f.h.Op == "") {
				return f, err
			}
		}
	}
	for seq := 0; ; seq++ {
		n := min(len(body), maxBodyLen)
		more := n < len(body)
		h := frameHeader{ID: id, Seq: &seq, More: &more}
		if seq == 0 {
			h.Op = op
		}
		if err := c.write(h, body[:n]); err != nil {
			return 0, nil, err
		}
		body = body[n:]
		if !more {
			break
		}
		f, err := next(ackTimeout)
		if err != nil {
			return 0, nil, err
		}
		if f.h.Status != 0 { // an early error
			return f.h.Status, f.body, nil
		}
		if f.h.Ack == nil || *f.h.Ack != seq {
			return 0, nil, errors.New("the other end did not ack in order")
		}
	}
	var out []byte
	for seq := 0; ; seq++ {
		f, err := next(wait)
		if err != nil {
			return 0, nil, err
		}
		if f.h.Status == 0 || f.h.Seq == nil || *f.h.Seq != seq {
			return 0, nil, errors.New("a response frame came out of order")
		}
		out = append(out, f.body...)
		if f.h.More == nil || !*f.h.More {
			return f.h.Status, out, nil
		}
		if len(out) > 64<<20 {
			return 0, nil, errors.New("the response is too large")
		}
		if err := c.write(frameHeader{ID: id, Ack: &seq}, nil); err != nil {
			return 0, nil, err
		}
		wait = ackTimeout
	}
}
