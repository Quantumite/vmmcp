package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"io/fs"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sync"
	"testing"
	"time"
)

type fakeArch struct{ portableArch } //nolint:unused // on amd64 every method is overridden

func (fakeArch) Hypervisor() string { return "TestVisor" }

// brokenStart is the host platform with one method replaced.
type brokenStart struct{ Platform }

func (brokenStart) Start(*exec.Cmd, string) (ProcTree, error) {
	return nil, errors.New("no processes here")
}

// The core must reach the machine only through the interfaces.
func TestCoreUsesInterfaces(t *testing.T) {
	a, _ := testAgent(t)
	a.arch, a.platform = fakeArch{}, brokenStart{hostPlatform}
	c := startStream(t, a).call
	_, b := c("health", "", testToken, nil)
	var h map[string]string
	json.Unmarshal(b, &h)
	if h["hypervisor"] != "TestVisor" || h["os"] != runtime.GOOS || h["arch"] != runtime.GOARCH {
		t.Fatalf("%s", b)
	}
	if st, b := c("exec", "", testToken, execJSON("echo x", 5)); st != 500 || !bytes.Contains(b, []byte("no processes here")) {
		t.Fatalf("%d %s", st, b)
	}
}

func TestHostArch(t *testing.T) {
	name := hostArch.Hypervisor() // must not crash on any CPU
	for _, r := range name {
		if r < ' ' || r > '~' {
			t.Fatalf("not a name: %q", name)
		}
	}
	t.Logf("%s on %s, hypervisor %q", runtime.GOOS, runtime.GOARCH, name)
}

// Shared folders may refuse chmod. A copy there must still work, over an old
// file as well as a new one.
func TestCopyWhereChmodIsRefused(t *testing.T) {
	chmod = func(f *os.File, _ fs.FileMode) error {
		return &fs.PathError{Op: "chmod", Path: f.Name(), Err: fs.ErrPermission}
	}
	defer func() { chmod = (*os.File).Chmod }()
	a, _ := testAgent(t)
	c := startStream(t, a).call
	dir := t.TempDir()
	src, dst := filepath.Join(dir, "src"), filepath.Join(dir, "dst")
	for _, text := range []string{"new", "replaced"} {
		os.WriteFile(src, []byte(text), 0o644)
		req, _ := json.Marshal(map[string]string{"src": src, "dst": dst})
		if st, b := c("copy", "", testToken, req); st != 200 {
			t.Fatalf("%d %s", st, b)
		}
		if b, _ := os.ReadFile(dst); string(b) != text {
			t.Fatalf("%q", b)
		}
	}
}

// fakeVsock hands out prepared connections.
type fakeVsock struct {
	Platform
	conns chan fakeConn
	done  chan struct{}
	once  sync.Once
}

type fakeConn struct {
	io.ReadWriteCloser
	cid uint32
}

func (f *fakeVsock) ListenVsock(uint32) (VsockListener, error) { return f, nil }
func (f *fakeVsock) Close() error                              { f.once.Do(func() { close(f.done) }); return nil }
func (f *fakeVsock) Accept() (io.ReadWriteCloser, uint32, error) {
	select {
	case c := <-f.conns:
		return c.ReadWriteCloser, c.cid, nil
	case <-f.done:
		return nil, 0, errors.New("closed")
	}
}

// Any user of the host can open a vsock connection. Ones that never send the
// token must not keep the real host out, neither for good nor for 10 seconds.
func TestVsockMakesRoomForTheHost(t *testing.T) {
	vsockAuthWithin = time.Second // long enough for a slow machine to get a request in
	defer func() { vsockAuthWithin = 10 * time.Second }()
	a, _ := testAgent(t)
	f := &fakeVsock{Platform: hostPlatform, conns: make(chan fakeConn), done: make(chan struct{})}
	a.platform = f
	ctx, cancel := context.WithCancel(context.Background())
	stopped := make(chan struct{})
	go func() { a.serveVsock(ctx, 8765); close(stopped) }()
	defer func() { cancel(); <-stopped }()
	connect := func() net.Conn {
		host, guest := net.Pipe()
		f.conns <- fakeConn{guest, vsockHostCID}
		t.Cleanup(func() { host.Close() })
		return host
	}
	closedWithin := func(c net.Conn, d time.Duration) bool {
		c.SetReadDeadline(time.Now().Add(d))
		_, err := c.Read(make([]byte, 1))
		return errors.Is(err, io.EOF)
	}
	healthy := func(h *streamHost) {
		t.Helper()
		if st, b := h.call("health", "", testToken, nil); st != 200 {
			t.Fatalf("%d %s", st, b)
		}
	}

	// With every place taken by a silent connection, the host still gets in at
	// once, and the one that waited longest gives way.
	silent := make([]net.Conn, maxVsockConns)
	for i := range silent {
		silent[i] = connect()
	}
	first := newStreamHost(t, connect())
	healthy(first)
	if !closedWithin(silent[0], 500*time.Millisecond) {
		t.Fatal("the oldest silent connection did not give way")
	}
	// The rest are closed for saying nothing.
	for i, c := range silent[1:] {
		if !closedWithin(c, 5*time.Second) {
			t.Fatalf("silent connection %d stayed open", i+1)
		}
	}
	// A bad token does not count as the token.
	wrong := connect()
	if st, _ := newStreamHost(t, wrong).call("health", "", "not-the-token", nil); st != 401 {
		t.Fatal(st)
	}
	if !closedWithin(wrong, 5*time.Second) {
		t.Fatal("a connection with a bad token stayed open")
	}

	// Connections that sent the token stay past the deadline, and none of them
	// gives way: with all places theirs, one more is refused.
	hosts := []*streamHost{first}
	for len(hosts) < maxVsockConns {
		h := newStreamHost(t, connect())
		healthy(h)
		hosts = append(hosts, h)
	}
	time.Sleep(2 * vsockAuthWithin)
	if !closedWithin(connect(), 500*time.Millisecond) {
		t.Fatal("one connection over the limit was not refused")
	}
	for _, h := range hosts {
		healthy(h)
	}
}

// What a host that gave up left behind is deleted by a later request, and
// nothing else is.
func TestOneshotSweepsStaleFiles(t *testing.T) {
	dir := t.TempDir()
	old := time.Now().Add(-staleAfter - time.Hour)
	write := func(name string, at time.Time) string {
		p := filepath.Join(dir, name)
		if err := os.WriteFile(p, []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Chtimes(p, at, at); err != nil {
			t.Fatal(err)
		}
		return p
	}
	var gone, kept []string
	for _, n := range []string{"vmmcp-0a1b.resp", "vmmcp-0a1b.req", "vmmcp-0a1b.req.p00003", ".vm-agent-123.tmp"} {
		gone = append(gone, write(n, old))
	}
	for _, n := range []string{"vmmcp-ffff.resp", "vmmcp-ffff.req", "vmmcp-ffff.req.p00003", ".vm-agent-456.tmp"} {
		kept = append(kept, write(n, time.Now())) // a request that is still running
	}
	for _, n := range []string{"vmmcp-smoke.bin", "notes.resp", "my-vmmcp-0a1b.resp", "vm-agent-123.tmp"} {
		kept = append(kept, write(n, old)) // someone else's
	}
	folder := filepath.Join(dir, "vmmcp-dir.resp")
	if err := os.Mkdir(folder, 0o700); err != nil {
		t.Fatal(err)
	}
	os.Chtimes(folder, old, old)
	kept = append(kept, folder)

	sweepOneshot(dir, time.Now())
	for _, p := range gone {
		if _, err := os.Lstat(p); err == nil {
			t.Errorf("%s was left", filepath.Base(p))
		}
	}
	for _, p := range kept {
		if _, err := os.Lstat(p); err != nil {
			t.Errorf("%s was deleted", filepath.Base(p))
		}
	}
}

func TestVsock(t *testing.T) {
	a, _ := testAgent(t)
	f := &fakeVsock{Platform: hostPlatform, conns: make(chan fakeConn), done: make(chan struct{})}
	a.platform = f
	ctx, cancel := context.WithCancel(context.Background())
	stopped := make(chan struct{})
	go func() { a.serveVsock(ctx, 8765); close(stopped) }()
	connect := func(cid uint32) net.Conn {
		host, guest := net.Pipe()
		f.conns <- fakeConn{guest, cid}
		return host
	}

	// A program in the VM, or another VM, is refused before it can send anything.
	for _, cid := range []uint32{1, 3, 42} {
		c := connect(cid)
		c.SetReadDeadline(time.Now().Add(2 * time.Second))
		if _, err := c.Read(make([]byte, 1)); !errors.Is(err, io.EOF) {
			t.Fatalf("cid %d: %v", cid, err)
		}
	}
	// Two host connections work at the same time, and one closing leaves the other alone.
	c1, c2 := connect(vsockHostCID), connect(vsockHostCID)
	h1, h2 := newStreamHost(t, c1), newStreamHost(t, c2)
	slow := make(chan int, 1)
	go func() {
		st, _ := h1.call("exec", "", testToken, execJSON(onWindows("ping -n 3 127.0.0.1 >nul", "sleep 1"), 20))
		slow <- st
	}()
	checkChannel(t, h2.call, t.TempDir(), 100_000)
	c2.Close()
	if st := <-slow; st != 200 {
		t.Fatal(st)
	}
	c1.Close()
	cancel()
	select {
	case <-stopped:
	case <-time.After(5 * time.Second):
		t.Fatal("vsock did not stop")
	}
}
