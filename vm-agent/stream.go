package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"hash/crc32"
	"io"
	"sync"
	"time"
)

// The stream encoding from protocol/PROTOCOL.md, for serial ports and other plain
// two-way byte channels.

const (
	frameMagic   = "VMA1"
	maxHeaderLen = 16384
	maxBodyLen   = 65536
	firstBodyLen = 4096 // rule 1: start small, because the line may be slow
)

var (
	frameTime      = 5 * time.Second  // rule 1: how long a later frame should take
	partialTimeout = 15 * time.Second // rule 6
	ackTimeout     = 30 * time.Second // rule 7
	uploadIdle     = 30 * time.Second // give up on a put whose host went silent
)

type frameHeader struct {
	V      int    `json:"v"`
	ID     string `json:"id"`
	Op     string `json:"op,omitempty"`
	Token  string `json:"token,omitempty"`
	Path   string `json:"path,omitempty"`
	Exec   bool   `json:"executable,omitempty"`
	Status int    `json:"status,omitempty"`
	Seq    *int   `json:"seq,omitempty"`
	More   *bool  `json:"more,omitempty"`
	Ack    *int   `json:"ack,omitempty"`
}

type frame struct {
	h    frameHeader
	body []byte
}

func encodeFrame(h frameHeader, body []byte) []byte {
	hb, _ := json.Marshal(h)
	b := make([]byte, 0, 16+len(hb)+len(body))
	b = append(b, frameMagic...)
	b = binary.BigEndian.AppendUint32(b, uint32(len(hb)))   //nolint:gosec // a header is a few hundred bytes
	b = binary.BigEndian.AppendUint32(b, uint32(len(body))) //nolint:gosec // callers send at most maxBodyLen
	b = append(b, hb...)
	b = append(b, body...)
	return binary.BigEndian.AppendUint32(b, crc32.ChecksumIEEE(b[4:]))
}

// decoder finds frames in a byte stream that may hold noise.
type decoder struct {
	buf     []byte
	damaged int // whole frames dropped for a bad CRC or header since the caller last looked
}

// next returns the next good frame, or nil when it needs more bytes.
func (d *decoder) next() *frame {
	for {
		i := bytes.Index(d.buf, []byte(frameMagic))
		if i < 0 {
			d.buf = d.buf[max(0, len(d.buf)-len(frameMagic)+1):]
			return nil
		}
		d.buf = d.buf[i:]
		if len(d.buf) < 12 {
			return nil
		}
		hl, bl := binary.BigEndian.Uint32(d.buf[4:]), binary.BigEndian.Uint32(d.buf[8:])
		if hl > maxHeaderLen || bl > maxBodyLen {
			d.skip()
			continue
		}
		end := 12 + int(hl) + int(bl)
		if len(d.buf) < end+4 {
			return nil
		}
		f := &frame{}
		if crc32.ChecksumIEEE(d.buf[4:end]) != binary.BigEndian.Uint32(d.buf[end:]) ||
			json.Unmarshal(d.buf[12:12+hl], &f.h) != nil {
			d.damaged++
			d.skip()
			continue
		}
		f.body = bytes.Clone(d.buf[12+hl : end])
		d.buf = d.buf[end+4:]
		return f
	}
}

// partial reports whether a started frame is waiting for more bytes.
func (d *decoder) partial() bool { return bytes.HasPrefix(d.buf, []byte(frameMagic)) }

// skip steps past the current magic so the search resumes in bytes already read.
func (d *decoder) skip() { d.buf = d.buf[len(frameMagic):] }

// streamReq is the one request in progress on a channel.
type streamReq struct {
	id     string
	next   int // next expected seq
	more   bool
	body   *io.PipeWriter
	idle   *time.Timer
	acks   chan int
	ctx    context.Context
	cancel context.CancelFunc
}

type streamConn struct {
	a    *Agent
	name string
	port io.ReadWriteCloser

	mu  sync.Mutex // guards writes and cur
	cur *streamReq
	wg  sync.WaitGroup

	authed   chan struct{} // closed by the first request with the right token
	authOnce sync.Once
	onAuth   func() bool
}

// serveStream handles requests until the port fails or closes, and closes it.
func (a *Agent) serveStream(ctx context.Context, name string, port io.ReadWriteCloser) error {
	return a.serveStreamWithin(ctx, name, port, 0, nil)
}

// serveStreamWithin is serveStream for a channel that anyone on the other side
// can open, such as a vsock connection: unless authWithin is 0, the port is
// closed if no request with the right token has arrived by then.
//
// onAuth, if not nil, is called once, when the first request with the right
// token arrives and before it runs. If it returns false the request is dropped:
// the port was closed meanwhile.
func (a *Agent) serveStreamWithin(ctx context.Context, name string, port io.ReadWriteCloser, authWithin time.Duration, onAuth func() bool) error {
	ctx, cancel := context.WithCancel(ctx)
	c := &streamConn{a: a, name: name, port: port, authed: make(chan struct{}), onAuth: onAuth}
	defer c.wg.Wait()
	defer c.drop()
	defer port.Close() // first: it releases a write that holds the lock drop needs
	defer cancel()
	if authWithin > 0 {
		t := time.AfterFunc(authWithin, func() {
			select {
			case <-c.authed:
			default:
				a.log.Warn("closed a connection that sent no request with the right token", "port", name)
				port.Close() // the read below then fails, and this function returns
			}
		})
		defer t.Stop()
	}

	chunks, readErr := make(chan []byte, 16), make(chan error, 1)
	go func() {
		buf := make([]byte, 32<<10)
		for {
			n, err := port.Read(buf)
			if n > 0 {
				select {
				case chunks <- bytes.Clone(buf[:n]):
				case <-ctx.Done():
					return
				}
			}
			if err != nil {
				readErr <- err
				return
			}
		}
	}()

	var d decoder
	for {
		var stall <-chan time.Time
		if d.partial() {
			stall = time.After(partialTimeout)
		}
		select {
		case b := <-chunks:
			d.buf = append(d.buf, b...)
		case <-stall:
			// A lost byte leaves a frame that never completes: the sender then waits for an ack in vain.
			c.a.log.Warn("dropped an incomplete frame", "port", c.name, "bytes", len(d.buf))
			d.skip()
		case err := <-readErr:
			return err
		case <-ctx.Done():
			return ctx.Err()
		}
		for f := d.next(); f != nil; f = d.next() {
			c.handle(ctx, f)
		}
		if d.damaged > 0 {
			c.a.log.Warn("dropped a damaged frame", "port", c.name, "count", d.damaged)
			d.damaged = 0
		}
	}
}

// drop abandons the current request: its command is killed, its temporary file
// deleted and its response discarded.
func (c *streamConn) drop() {
	c.mu.Lock()
	r := c.cur
	c.cur = nil
	c.mu.Unlock()
	if r != nil {
		r.cancel()
		r.idle.Stop()
		r.body.CloseWithError(errors.New("the request was abandoned"))
	}
}

// refuse answers 401 to a request that never became the current one.
func (c *streamConn) refuse(id string) {
	seq, more := 0, false
	b := encodeFrame(frameHeader{V: 1, ID: id, Status: 401, Seq: &seq, More: &more}, errBody(errf(401, "bad token")))
	c.mu.Lock()
	defer c.mu.Unlock()
	_, _ = c.port.Write(b) // the caller logged it; the host may have gone
}

// send writes a frame if r is still the current request.
func (c *streamConn) send(r *streamReq, h frameHeader, body []byte) error {
	h.V, h.ID = 1, r.id
	b := encodeFrame(h, body)
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.cur != r {
		return errors.New("the request was abandoned")
	}
	_, err := c.port.Write(b)
	return err
}

func (c *streamConn) handle(ctx context.Context, f *frame) {
	h := f.h
	r := c.cur // only this goroutine changes cur
	switch {
	case h.V != 1 || h.ID == "" || h.Status != 0: // Status: our own echo
		return
	case h.Ack != nil:
		if r != nil && r.id == h.ID {
			select {
			case r.acks <- *h.Ack:
			default:
			}
		}
		return
	case h.Seq == nil:
		return
	}
	more := h.More != nil && *h.More

	if *h.Seq == 0 {
		if h.Op == "" || (r != nil && r.id == h.ID) {
			return
		}
		// The token comes before anything else: a frame without it must not end
		// the request in progress. The helper's pipe has no token: the pipe's
		// access list and the checks at connection time stand for it (see
		// helper_windows.go).
		if c.a.helper == nil && !c.a.authorized(h.Token) {
			c.a.logRequest("stream", c.name, "unauthorized", 401, time.Now(), nil)
			c.refuse(h.ID)
			return
		}
		welcome := true
		c.authOnce.Do(func() {
			close(c.authed)
			if c.onAuth != nil {
				welcome = c.onAuth()
			}
		})
		if !welcome {
			return
		}
		c.drop()
		pr, pw := io.Pipe()
		r = &streamReq{id: h.ID, body: pw, acks: make(chan int, 1)}
		r.ctx, r.cancel = context.WithCancel(ctx)
		r.idle = time.AfterFunc(uploadIdle, func() { pw.CloseWithError(errf(400, "the host stopped sending")) })
		c.mu.Lock()
		c.cur = r
		c.mu.Unlock()
		c.wg.Add(1)
		go func() {
			defer c.wg.Done()
			defer r.cancel()
			c.run(r, h, pr)
		}()
	} else if r == nil || r.id != h.ID || !r.more {
		return
	} else if *h.Seq != r.next {
		r.body.CloseWithError(errf(400, "expected seq %d, got %d", r.next, *h.Seq))
		r.more = false
		return
	}

	r.next, r.more = *h.Seq+1, more
	r.idle.Reset(uploadIdle)
	if len(f.body) == 0 {
		// Nothing to pass on.
	} else if _, err := r.body.Write(f.body); err != nil {
		// The operation already ended and is sending its response, so no ack.
		r.idle.Stop()
		r.more = false
		return
	}
	if more {
		_ = c.send(r, frameHeader{Ack: h.Seq}, nil) // fails only if the request was abandoned
	} else {
		r.idle.Stop()
		r.body.Close()
	}
}

func (c *streamConn) run(r *streamReq, h frameHeader, body *io.PipeReader) {
	op, path := h.Op, h.Path
	if hs := c.a.helper; hs != nil {
		hs.activity(true)
		defer hs.activity(false) // deferred first, so it runs after the response
	}
	start, attrs, status := time.Now(), []any(nil), 200
	defer func() { c.a.logRequest("stream", c.name, op, status, start, attrs) }()
	defer body.Close()

	var v any
	var err error
	switch op {
	case "health":
		if _, err = io.Copy(io.Discard, body); err == nil {
			v = json.RawMessage(c.a.health())
		}
	case "desktop":
		if _, err = io.Copy(io.Discard, body); err == nil {
			v, err = c.a.desktopOp(r.ctx)
		}
	case "exec", "copy", "close":
		var b []byte
		if b, err = io.ReadAll(io.LimitReader(body, maxJSONBody+1)); err != nil {
			break
		}
		switch {
		case len(b) > maxJSONBody:
			err = errf(413, "the request is too large")
		case op == "exec":
			v, err = c.a.exec(r.ctx, b, &attrs)
		case op == "copy":
			v, err = c.a.copy(b, &attrs)
		default:
			v, err = c.a.closeOp(r.ctx, b)
		}
	case "put":
		attrs = append(attrs, "path", path)
		v, err = c.a.put(path, body, h.Exec)
	case "get":
		attrs = append(attrs, "path", path)
		if _, err = io.Copy(io.Discard, body); err != nil {
			break
		}
		var f *openFile
		var size int64
		if f, size, err = c.a.get(path); err == nil {
			defer f.Close()
			var n int64
			if n, err = c.respond(r, 200, f, size); err == nil {
				return
			}
			attrs = append(attrs, "aborted", true)
			if n > 0 || !errors.Is(err, errShrank) {
				return
			}
			// Nothing was sent yet, so the host can still be told.
		}
	default:
		op, err = "unknown", errf(400, "unknown op")
	}
	var out []byte
	if err != nil {
		status, out = errStatus(err), errBody(err)
	} else {
		out, _ = json.Marshal(v)
	}
	body.Close() // an early error must release a sender before it gets the response
	if _, serr := c.respond(r, status, bytes.NewReader(out), int64(len(out))); serr != nil {
		attrs = append(attrs, "aborted", true)
	}
}

// nextSize is how much body the next frame may have, after one with sent bytes
// took this long to be acked. It never shrinks: a virtual serial port that
// pauses for a moment is not a slow one.
func nextSize(size, sent int, took time.Duration) int {
	fits := float64(sent) * float64(frameTime) / float64(max(took, time.Millisecond))
	return int(min(maxBodyLen, max(float64(size), fits)))
}

var errShrank = errf(409, "the file got shorter while it was read")

// respond sends a response body in frames, waiting for the ack of each frame
// but the last. It looks one byte ahead to know which frame is the last.
//
// body must hold length bytes. If it ends early, a file got shorter meanwhile,
// or if it cannot be read, no last frame is sent: the host then times out. The
// stream encoding carries no length, so a short file would look complete.
func (c *streamConn) respond(r *streamReq, status int, body io.Reader, length int64) (sent int64, err error) {
	in, block, size := bufio.NewReader(body), make([]byte, maxBodyLen), firstBodyLen
	for seq := 0; ; seq++ {
		n, err := io.ReadFull(in, block[:size])
		if err == nil {
			_, err = in.Peek(1)
		}
		more := err == nil
		if !more && !errors.Is(err, io.EOF) && !errors.Is(err, io.ErrUnexpectedEOF) {
			return sent, err
		}
		if !more && sent+int64(n) != length {
			return sent, errShrank
		}
		start := time.Now()
		if err = c.send(r, frameHeader{Status: status, Seq: &seq, More: &more}, block[:n]); err != nil {
			return sent, err
		}
		sent += int64(n)
		if !more {
			return sent, nil
		}
		timeout := time.After(ackTimeout)
		for acked := false; !acked; {
			select {
			case n := <-r.acks:
				acked = n == seq
			case <-timeout:
				return sent, errors.New("no ack from the host")
			case <-r.ctx.Done():
				return sent, r.ctx.Err()
			}
		}
		size = nextSize(size, n, time.Since(start))
	}
}
