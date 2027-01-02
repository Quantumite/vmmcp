package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

const testToken = "test-token-0123456789-0123456789-abcdef"

type syncBuffer struct {
	mu sync.Mutex
	b  bytes.Buffer
}

func (s *syncBuffer) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.b.Write(p)
}
func (s *syncBuffer) String() string { s.mu.Lock(); defer s.mu.Unlock(); return s.b.String() }

func testAgent(t *testing.T) (*Agent, *syncBuffer) {
	cfg := &Config{token: testToken, DefaultCwd: t.TempDir()}
	cfg.setDefaults()
	log := &syncBuffer{}
	return newAgent(cfg, slog.New(slog.NewJSONHandler(log, nil))), log
}

// caller sends one operation over some channel.
type caller func(op, path, token string, body []byte) (int, []byte)

func httpCaller(t *testing.T, base string, c *http.Client) caller {
	return func(op, path, token string, body []byte) (int, []byte) {
		t.Helper()
		m := map[string]string{"health": "GET /health", "exec": "POST /exec", "put": "PUT /files", "get": "GET /files", "copy": "POST /files/copy"}
		method, route, _ := strings.Cut(m[op], " ")
		req, _ := http.NewRequest(method, base+route+"?path="+url.QueryEscape(path), bytes.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+token)
		resp, err := c.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		b, err := io.ReadAll(resp.Body)
		if err != nil {
			t.Fatal(err)
		}
		if h := resp.Header.Get("X-Content-SHA256"); op == "get" && resp.StatusCode == 200 && h != sha(b) {
			t.Fatalf("hash header %s does not match", h)
		}
		return resp.StatusCode, b
	}
}

// streamHost is a host-side client for the stream encoding.
type streamHost struct {
	t      testing.TB
	rw     io.ReadWriter
	frames chan *frame

	executable bool  // flag for the next put
	sizes      []int // body sizes of the response frames so far
}

func newStreamHost(t testing.TB, rw io.ReadWriter) *streamHost {
	h := &streamHost{t: t, rw: rw, frames: make(chan *frame, 64)}
	go func() {
		var d decoder
		buf := make([]byte, 4096)
		for {
			n, err := rw.Read(buf)
			d.buf = append(d.buf, buf[:n]...)
			for f := d.next(); f != nil; f = d.next() {
				if f.h.Op == "" {
					h.frames <- f
				}
			}
			if err != nil {
				close(h.frames)
				return
			}
		}
	}()
	return h
}

func newID() string { b := make([]byte, 8); rand.Read(b); return hex.EncodeToString(b) }

func (h *streamHost) next(id string, wait time.Duration) *frame {
	h.t.Helper()
	for deadline := time.After(wait); ; {
		select {
		case f, ok := <-h.frames:
			if !ok {
				h.t.Fatal("channel closed")
			}
			if f.h.ID == id {
				return f
			}
		case <-deadline:
			h.t.Fatal("no frame from the agent")
		}
	}
}

func (h *streamHost) call(op, path, token string, body []byte) (int, []byte) {
	h.t.Helper()
	id := newID()
	for seq := 0; ; seq++ {
		n := min(len(body), maxBodyLen)
		more := n < len(body)
		fh := frameHeader{V: 1, ID: id, Seq: &seq, More: &more}
		if seq == 0 {
			fh.Op, fh.Path, fh.Token, fh.Exec = op, path, token, h.executable
		}
		if _, err := h.rw.Write(encodeFrame(fh, body[:n])); err != nil {
			h.t.Fatal(err)
		}
		body = body[n:]
		if !more {
			break
		}
		f := h.next(id, 20*time.Second)
		if f.h.Status != 0 {
			return f.h.Status, f.body // an early error
		}
		if f.h.Ack == nil || *f.h.Ack != seq {
			h.t.Fatalf("wanted ack %d, got %+v", seq, f.h)
		}
	}
	var out []byte
	for seq := 0; ; seq++ {
		f := h.next(id, 60*time.Second)
		if f.h.Status == 0 || *f.h.Seq != seq {
			h.t.Fatalf("wanted response seq %d, got %+v", seq, f.h)
		}
		out = append(out, f.body...)
		h.sizes = append(h.sizes, len(f.body))
		if !*f.h.More {
			return f.h.Status, out
		}
		h.rw.Write(encodeFrame(frameHeader{V: 1, ID: id, Ack: &seq}, nil))
	}
}

func startStream(t *testing.T, a *Agent) *streamHost {
	host, guest := net.Pipe()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { a.serveStream(ctx, "test", guest); close(done) }()
	t.Cleanup(func() { cancel(); host.Close(); <-done })
	return newStreamHost(t, host)
}

func oneshotCaller(t *testing.T) caller {
	dir := t.TempDir()
	os.WriteFile(filepath.Join(dir, "token"), []byte(testToken), 0o600)
	cfg := filepath.Join(dir, "config.json")
	os.WriteFile(cfg, []byte(`{"token_file": "token"}`), 0o600)
	n := 0
	return func(op, path, token string, body []byte) (status int, out []byte) {
		t.Helper()
		n++
		b64 := n%2 == 0
		// Capture the raw request that a real client would send.
		var raw bytes.Buffer
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { r.Write(&raw) }))
		defer srv.Close()
		c := httpCaller(t, srv.URL, srv.Client())
		func() { c(map[bool]string{true: "health", false: op}[op == "get"], path, token, body) }()
		if op == "get" { // the capture server cannot answer a hash
			raw.Reset()
			fmt.Fprintf(&raw, "GET /files?path=%s HTTP/1.1\r\nHost: vm\r\nAuthorization: Bearer %s\r\n\r\n", url.QueryEscape(path), token)
		}
		in, resp := filepath.Join(dir, "req"), filepath.Join(dir, "resp")
		data := raw.Bytes()
		if b64 {
			data = []byte(base64.StdEncoding.EncodeToString(data))
		}
		os.WriteFile(in, data, 0o600)
		if err := oneshot(cfg, in, resp, true, b64); err != nil {
			t.Fatal(err)
		}
		if _, err := os.Stat(in); err == nil {
			t.Fatal("the request file, which holds the token, was not deleted")
		}
		data, err := os.ReadFile(resp)
		if err != nil {
			t.Fatal(err)
		}
		if b64 {
			if data, err = base64.StdEncoding.DecodeString(string(data)); err != nil {
				t.Fatal(err)
			}
		}
		res, err := http.ReadResponse(bufio.NewReader(bytes.NewReader(data)), nil)
		if err != nil {
			t.Fatal(err)
		}
		out, err = io.ReadAll(res.Body)
		if err != nil {
			t.Fatal(err)
		}
		return res.StatusCode, out
	}
}

func sha(b []byte) string { s := sha256.Sum256(b); return hex.EncodeToString(s[:]) }

func execJSON(command string, timeout float64, extra ...string) []byte {
	m := map[string]any{"command": command, "timeout_s": timeout}
	for i := 0; i < len(extra); i += 2 {
		m[extra[i]] = extra[i+1]
	}
	b, _ := json.Marshal(m)
	return b
}

func mustExec(t testing.TB, c caller, body []byte) execResult {
	t.Helper()
	st, b := c("exec", "", testToken, body)
	var r execResult
	if err := json.Unmarshal(b, &r); st != 200 || err != nil {
		t.Fatalf("exec: status %d, %s", st, b)
	}
	return r
}

func onWindows(win, other string) string {
	if runtime.GOOS == "windows" {
		return win
	}
	return other
}

// checkChannel is the acceptance list. Every channel must pass all of it.
func checkChannel(t *testing.T, c caller, dir string, size int) {
	if st, b := c("health", "", testToken, nil); st != 200 || !bytes.Contains(b, []byte(`"status":"ok"`)) {
		t.Fatalf("health: %d %s", st, b)
	}

	r := mustExec(t, c, execJSON(onWindows("echo out& echo err>&2& exit /b 7", "echo out; echo err >&2; exit 7"), 20))
	if r.ExitCode == nil || *r.ExitCode != 7 || strings.TrimSpace(r.Stdout) != "out" || strings.TrimSpace(r.Stderr) != "err" || r.TimedOut || r.Truncated {
		t.Fatalf("exec: %+v", r)
	}

	start := time.Now()
	r = mustExec(t, c, execJSON(onWindows("echo before& ping -n 60 127.0.0.1 >nul", "echo before; sleep 60"), 1.5))
	if !r.TimedOut || r.ExitCode != nil || strings.TrimSpace(r.Stdout) != "before" {
		t.Fatalf("timeout: %+v", r)
	}
	if d := time.Since(start); d > 10*time.Second {
		t.Fatalf("the timeout took %v", d)
	}

	data := make([]byte, size)
	rand.Read(data)
	path := filepath.Join(dir, "bin é.dat")
	st, b := c("put", path, testToken, data)
	var p putResult
	json.Unmarshal(b, &p)
	if st != 200 || p.Bytes != int64(size) || p.SHA256 != sha(data) {
		t.Fatalf("put: %d %s", st, b)
	}
	if st, b = c("get", path, testToken, nil); st != 200 || !bytes.Equal(b, data) {
		t.Fatalf("get: status %d, %d bytes, want %d unchanged", st, len(b), size)
	}
	dst := filepath.Join(dir, "copy.dat")
	cp, _ := json.Marshal(map[string]string{"src": path, "dst": dst})
	if st, b = c("copy", "", testToken, cp); st != 200 || !bytes.Contains(b, []byte(sha(data))) {
		t.Fatalf("copy: %d %s", st, b)
	}
	if st, _ = c("put", path, testToken, nil); st != 200 {
		t.Fatalf("empty put: %d", st)
	}
	if st, b = c("get", path, testToken, nil); st != 200 || len(b) != 0 {
		t.Fatalf("empty get: %d", st)
	}

	secret := filepath.Join(dir, "never")
	for _, op := range []string{"health", "exec", "put", "get", "copy"} {
		if st, _ := c(op, secret, "wrong-token", execJSON("echo x > "+secret, 5)); st != 401 {
			t.Fatalf("%s with a bad token: %d", op, st)
		}
	}
	if _, err := os.Stat(secret); err == nil {
		t.Fatal("a request with a bad token had an effect")
	}

	for _, e := range []struct {
		op, path string
		body     []byte
		want     int
	}{
		{"get", filepath.Join(dir, "missing"), nil, 404},
		{"put", filepath.Join(dir, "no", "such", "folder"), []byte("x"), 404},
		{"get", "relative.txt", nil, 400},
		{"put", "relative.txt", []byte("x"), 400},
		{"get", dir, nil, 400},
		{"exec", "", []byte("{"), 400},
		{"exec", "", execJSON("echo x", 99999), 400},
		{"exec", "", execJSON("echo x", 5, "interpreter", "no-such-thing"), 400},
		{"exec", "", execJSON("echo x", 5, "cwd", filepath.Join(dir, "missing")), 400},
	} {
		if st, b := c(e.op, e.path, testToken, e.body); st != e.want || !bytes.HasPrefix(b, []byte(`{"error":`)) {
			t.Errorf("%s %q %s: status %d %s, want %d", e.op, e.path, e.body, st, b, e.want)
		}
	}
	if left, _ := filepath.Glob(filepath.Join(dir, ".vm-agent-*")); len(left) > 0 {
		t.Errorf("temporary files left behind: %v", left)
	}
}

func TestChannels(t *testing.T) {
	t.Run("http", func(t *testing.T) {
		a, _ := testAgent(t)
		srv := httptest.NewServer(a.httpHandler())
		defer srv.Close()
		checkChannel(t, httpCaller(t, srv.URL, srv.Client()), t.TempDir(), 5<<20)
	})
	t.Run("stream", func(t *testing.T) {
		a, _ := testAgent(t)
		checkChannel(t, startStream(t, a).call, t.TempDir(), firstBodyLen+2*maxBodyLen) // the last frame is full
	})
	t.Run("oneshot", func(t *testing.T) {
		checkChannel(t, oneshotCaller(t), t.TempDir(), 300_000)
	})
}

// slowPort sends at most rate bytes a second, like a serial line.
type slowPort struct {
	io.ReadWriteCloser
	rate int
}

func (p slowPort) Write(b []byte) (int, error) {
	time.Sleep(time.Duration(len(b)) * time.Second / time.Duration(p.rate))
	return p.ReadWriteCloser.Write(b)
}

// A response's frames must each arrive before the host gives up, whatever the line's speed.
func TestFramesFitTheLine(t *testing.T) {
	defer func(d time.Duration) { frameTime = d }(frameTime)
	frameTime = 200 * time.Millisecond
	a, _ := testAgent(t)
	path := filepath.Join(t.TempDir(), "f")
	want := bytes.Repeat([]byte("0123456789abcdef"), 20_000) // 320 KB
	for _, c := range []struct {
		name         string
		rate, size   int
		least, limit int // the largest body sent must be between these
	}{
		{"slow", 40_000, 60_000, firstBodyLen, 8_000},
		{"fast", 1 << 30, len(want), maxBodyLen, maxBodyLen},
	} {
		t.Run(c.name, func(t *testing.T) {
			if err := os.WriteFile(path, want[:c.size], 0o600); err != nil {
				t.Fatal(err)
			}
			host, guest := net.Pipe()
			ctx, cancel := context.WithCancel(context.Background())
			done := make(chan struct{})
			go func() { a.serveStream(ctx, "test", slowPort{guest, c.rate}); close(done) }()
			defer func() { cancel(); host.Close(); <-done }()
			h := newStreamHost(t, host)
			st, got := h.call("get", path, testToken, nil)
			if st != 200 || !bytes.Equal(got, want[:c.size]) {
				t.Fatalf("status %d, %d bytes", st, len(got))
			}
			if h.sizes[0] != firstBodyLen {
				t.Errorf("the first frame had %d bytes", h.sizes[0])
			}
			if m := slices.Max(h.sizes); m < c.least || m > c.limit {
				t.Errorf("the largest frame had %d bytes, want %d to %d", m, c.least, c.limit)
			}
		})
	}
}

// The body sizes around every boundary. An empty last frame, or a missing one, would show here.
func TestResponseFrames(t *testing.T) {
	a, _ := testAgent(t)
	path := filepath.Join(t.TempDir(), "f")
	h := startStream(t, a)
	const first, full = firstBodyLen, maxBodyLen
	for _, want := range [][]int{
		{1}, {first - 1}, {first}, {first, 1}, {first, full - 1}, {first, full}, {first, full, 1}, {first, full, full},
	} {
		size := 0
		for _, n := range want {
			size += n
		}
		body := bytes.Repeat([]byte("x"), size)
		if err := os.WriteFile(path, body, 0o600); err != nil {
			t.Fatal(err)
		}
		h.sizes = nil
		if st, got := h.call("get", path, testToken, nil); st != 200 || !bytes.Equal(got, body) || !slices.Equal(h.sizes, want) {
			t.Errorf("status %d, %d of %d bytes in frames %v, want %v", st, len(got), size, h.sizes, want)
		}
	}
}

// A file that gets shorter while it is pulled must not arrive as if it were complete.
func TestPullOfAShrinkingFile(t *testing.T) {
	a, _ := testAgent(t)
	path := filepath.Join(t.TempDir(), "f")
	if err := os.WriteFile(path, make([]byte, 300_000), 0o600); err != nil {
		t.Fatal(err)
	}
	h := startStream(t, a)
	id, seq, more := newID(), 0, false
	h.rw.Write(encodeFrame(frameHeader{V: 1, ID: id, Op: "get", Path: path, Token: testToken, Seq: &seq, More: &more}, nil))
	h.next(id, 10*time.Second)
	if err := os.Truncate(path, 50_000); err != nil {
		t.Fatal(err)
	}
	h.rw.Write(encodeFrame(frameHeader{V: 1, ID: id, Ack: &seq}, nil))
	select {
	case f := <-h.frames:
		t.Fatalf("a frame of %d bytes came, more %v", len(f.body), *f.h.More)
	case <-time.After(500 * time.Millisecond):
	}
}

// The whole program: init, run, TLS trusted through cert.pem only, stop.
func TestTLSEndToEnd(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	addr := ln.Addr().String()
	ln.Close()
	dir := t.TempDir()
	if err := initConfig(dir, addr, "", "", 0, false); err != nil {
		t.Fatal(err)
	}
	if initConfig(dir, addr, "", "", 0, false) == nil {
		t.Fatal("init replaced an existing config")
	}
	cfg, err := loadConfig(filepath.Join(dir, "config.json"))
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- run(ctx, cfg) }()

	cert, _ := os.ReadFile(filepath.Join(dir, "cert.pem"))
	pool := x509.NewCertPool()
	pool.AppendCertsFromPEM(cert)
	c := &http.Client{Transport: &http.Transport{TLSClientConfig: &tls.Config{RootCAs: pool}}}
	for i := 0; ; i++ {
		if conn, err := net.Dial("tcp", addr); err == nil {
			conn.Close()
			break
		} else if i > 100 {
			t.Fatal(err)
		}
		time.Sleep(20 * time.Millisecond)
	}
	if st, b := httpCaller(t, "https://"+addr, c)("health", "", cfg.token, nil); st != 200 {
		t.Fatalf("%d %s", st, b)
	}
	plain := &http.Client{Transport: &http.Transport{}}
	if _, err := plain.Get("https://" + addr + "/health"); err == nil {
		t.Fatal("a client without the certificate trusted the agent")
	}
	cancel()
	if err := <-done; err != nil {
		t.Fatal(err)
	}
}

func TestRefusesUnsafeConfig(t *testing.T) {
	os.Unsetenv("VM_AGENT_TOKEN")
	good := `"token_file":"token"`
	for name, c := range map[string]struct {
		json, want string
	}{
		"no token":          {`{"listen":"127.0.0.1:1"}`, "no token"},
		"short token":       {`{"listen":"127.0.0.1:1","token_file":"short"}`, "shorter than"},
		"no address":        {`{` + good + `,"listen":":8765"}`, "IP address"},
		"host name":         {`{` + good + `,"listen":"localhost:8765"}`, "IP address"},
		"plaintext on LAN":  {`{` + good + `,"listen":"192.0.2.1:8765"}`, "TLS is off"},
		"cert without key":  {`{` + good + `,"listen":"192.0.2.1:8765","tls_cert":"x"}`, "together"},
		"misspelled option": {`{` + good + `,"max_outputs":3}`, "unknown field"},
	} {
		dir := t.TempDir()
		os.WriteFile(filepath.Join(dir, "token"), []byte(testToken), 0o600)
		os.WriteFile(filepath.Join(dir, "short"), []byte("abc"), 0o600)
		p := filepath.Join(dir, "c.json")
		os.WriteFile(p, []byte(c.json), 0o600)
		if _, err := loadConfig(p); err == nil || !strings.Contains(err.Error(), c.want) {
			t.Errorf("%s: got %v", name, err)
		}
	}
}

func TestOutputCapAndEncoding(t *testing.T) {
	a, _ := testAgent(t)
	a.cfg.MaxOutputBytes = 1000
	c := startStream(t, a).call
	r := mustExec(t, c, execJSON(onWindows("for /L %i in (1,1,2000) do @echo 0123456789", "yes 0123456789 | head -c 3000000"), 30))
	if !r.Truncated || len(r.Stdout) != 1000 || r.ExitCode == nil {
		t.Fatalf("truncated=%v len=%d", r.Truncated, len(r.Stdout))
	}
	if runtime.GOOS != "windows" {
		if r = mustExec(t, c, execJSON(`printf 'a\377b'`, 5)); r.Stdout != "a\uFFFDb" {
			t.Fatalf("%q", r.Stdout)
		}
	}
}

func TestLogHasNoSecrets(t *testing.T) {
	a, log := testAgent(t)
	c := startStream(t, a).call
	mustExec(t, c, execJSON("echo hunter2", 5))
	c("health", "", "wrong-token-value", nil)
	time.Sleep(50 * time.Millisecond)
	s := log.String()
	for _, bad := range []string{testToken, "hunter2", "wrong-token-value"} {
		if strings.Contains(s, bad) {
			t.Errorf("the log contains %q", bad)
		}
	}
	if !strings.Contains(s, `"op":"exec"`) || !strings.Contains(s, `"op":"unauthorized"`) {
		t.Errorf("requests are missing from the log: %s", s)
	}
}

func TestInterruptedPutKeepsOriginal(t *testing.T) {
	a, _ := testAgent(t)
	h := startStream(t, a)
	dir := t.TempDir()
	path := filepath.Join(dir, "f")
	os.WriteFile(path, []byte("original"), 0o644)
	id, zero, more := newID(), 0, true
	h.rw.Write(encodeFrame(frameHeader{V: 1, ID: id, Op: "put", Path: path, Token: testToken, Seq: &zero, More: &more}, []byte("partial")))
	h.next(id, 5*time.Second)
	if st, _ := h.call("health", "", testToken, nil); st != 200 { // a new request abandons the put
		t.Fatal(st)
	}
	for i := 0; i < 100; i++ {
		if left, _ := filepath.Glob(filepath.Join(dir, ".vm-agent-*")); len(left) == 0 {
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	ents, _ := os.ReadDir(dir)
	b, _ := os.ReadFile(path)
	if len(ents) != 1 || string(b) != "original" {
		t.Fatalf("%v %q", ents, b)
	}
}

func TestStreamSurvivesNoise(t *testing.T) {
	a, _ := testAgent(t)
	h := startStream(t, a)
	noise := func(b []byte) {
		h.rw.Write(b)
		if st, _ := h.call("health", "", testToken, nil); st != 200 {
			t.Fatal(st)
		}
	}
	noise([]byte("login: \r\nVMA1VMA1 garbage"))
	bad := encodeFrame(frameHeader{V: 1, ID: "x", Op: "health", Token: testToken, Seq: new(int)}, nil)
	bad[20] ^= 1
	noise(bad)
	noise(bad[:30]) // a frame cut short; the next request is found inside the bytes it claims
}

func TestSpecVector(t *testing.T) {
	want, _ := hex.DecodeString("564d413100000040000000007b2276223a312c226964223a223031222c226f70" +
		"223a226865616c7468222c22746f6b656e223a2274222c22736571223a302c226d6f7265223a66616c73657d97502b10")
	d := decoder{buf: want}
	f := d.next()
	if f == nil || f.h.Op != "health" || f.h.ID != "01" || f.h.Token != "t" || *f.h.Seq != 0 || *f.h.More {
		t.Fatalf("%+v", f)
	}
}

func TestDisconnectKillsCommand(t *testing.T) {
	a, log := testAgent(t)
	srv := httptest.NewServer(a.httpHandler())
	defer srv.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 700*time.Millisecond)
	defer cancel()
	req, _ := http.NewRequestWithContext(ctx, "POST", srv.URL+"/exec", bytes.NewReader(execJSON(onWindows("ping -n 30 127.0.0.1 >nul", "sleep 30"), 40)))
	req.Header.Set("Authorization", "Bearer "+testToken)
	if _, err := srv.Client().Do(req); err == nil {
		t.Fatal("expected the client to give up")
	}
	for i := 0; !strings.Contains(log.String(), `"status":500`); i++ {
		if i > 250 {
			t.Fatal("the command kept running after the host left")
		}
		time.Sleep(20 * time.Millisecond)
	}
}

func TestTooManyExecs(t *testing.T) {
	a, _ := testAgent(t)
	for range a.cfg.MaxExecs {
		a.slots <- struct{}{}
	}
	if st, _ := startStream(t, a).call("exec", "", testToken, execJSON("echo x", 5)); st != 429 {
		t.Fatal(st)
	}
}

// Runs the acceptance list against an agent inside a real VM. Set
// VM_AGENT_E2E to its serial Unix sockets, separated by commas.
func TestVMSerial(t *testing.T) {
	list := os.Getenv("VM_AGENT_E2E")
	if list == "" {
		t.Skip("VM_AGENT_E2E is not set")
	}
	for _, sock := range strings.Split(list, ",") {
		t.Run(filepath.Base(sock), func(t *testing.T) {
			sock, viaVsock := strings.CutPrefix(sock, "vsock:")
			conn, err := net.Dial("unix", sock)
			if err != nil {
				t.Fatal(err)
			}
			defer conn.Close()
			if viaVsock {
				// The user-space vsock device asks which guest port to reach.
				fmt.Fprintf(conn, "CONNECT 8765\n")
				ok := make([]byte, 0, 32)
				for b := make([]byte, 1); !bytes.HasSuffix(ok, []byte("\n")); ok = append(ok, b[0]) {
					if _, err := conn.Read(b); err != nil {
						t.Fatalf("vsock connect: %v", err)
					}
				}
			}
			c := newStreamHost(t, conn).call
			_, health := c("health", "", testToken, nil)
			t.Logf("%s", health)
			r := mustExec(t, c, execJSON("uname -a; id; echo err >&2; exit 7", 20))
			t.Logf("%s", r.Stdout)
			if *r.ExitCode != 7 || r.Stderr != "err\n" {
				t.Fatalf("%+v", r)
			}
			if r = mustExec(t, c, execJSON("sleep 60 & sleep 60", 2)); !r.TimedOut {
				t.Fatalf("%+v", r)
			}
			if r = mustExec(t, c, execJSON("ps | grep '[s]leep' | wc -l", 20)); strings.TrimSpace(r.Stdout) != "0" {
				t.Fatalf("sleep survived: %+v", r)
			}
			data := make([]byte, 1<<20)
			rand.Read(data)
			start := time.Now()
			if st, b := c("put", "/tmp/x", testToken, data); st != 200 || !bytes.Contains(b, []byte(sha(data))) {
				t.Fatalf("%d %s", st, b)
			}
			up := time.Since(start)
			if st, b := c("get", "/tmp/x", testToken, nil); st != 200 || !bytes.Equal(b, data) {
				t.Fatalf("get %d, %d bytes", st, len(b))
			}
			t.Log("1 MiB: put " + up.String() + ", get " + (time.Since(start) - up).String() + " " + strconv.Itoa(len(data)))
			if st, _ := c("health", "", "wrong", nil); st != 401 {
				t.Fatal(st)
			}
		})
	}
}

// An unknown operation and an oversized JSON body get the same status over
// HTTP and over a stream (PROTOCOL.md, "Operations").
func TestEncodingsAgreeOnErrors(t *testing.T) {
	big := bytes.Repeat([]byte("x"), maxJSONBody+1)
	a, _ := testAgent(t)
	srv := httptest.NewServer(a.httpHandler())
	defer srv.Close()
	post := func(method, route string, body []byte) int {
		req, _ := http.NewRequest(method, srv.URL+route, bytes.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+testToken)
		resp, err := srv.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		return resp.StatusCode
	}
	if st := post("GET", "/nonsense", nil); st != 400 {
		t.Errorf("http unknown operation: %d, want 400", st)
	}
	if st := post("POST", "/desktop/close", big); st != 413 {
		t.Errorf("http close over the limit: %d, want 413", st)
	}
	s := startStream(t, a)
	if st, b := s.call("nonsense", "", testToken, nil); st != 400 {
		t.Errorf("stream unknown operation: %d %s, want 400", st, b)
	}
	if st, b := s.call("close", "", testToken, big); st != 413 {
		t.Errorf("stream close over the limit: %d %s, want 413", st, b)
	}
}

// A frame with a bad token is refused and changes nothing: whoever can write to
// the channel must not be able to end a command without the token.
func TestBadTokenLeavesTheRunningRequestAlone(t *testing.T) {
	a, _ := testAgent(t)
	h := startStream(t, a)
	send := func(id, op, token string, body []byte) {
		seq, more := 0, false
		if _, err := h.rw.Write(encodeFrame(frameHeader{V: 1, ID: id, Op: op, Token: token, Seq: &seq, More: &more}, body)); err != nil {
			t.Fatal(err)
		}
	}
	running, intruder := newID(), newID()
	send(running, "exec", testToken, execJSON(onWindows("ping -n 3 127.0.0.1 >nul", "sleep 1"), 20))
	time.Sleep(200 * time.Millisecond)
	send(intruder, "health", "not-the-token", nil)
	if f := h.next(intruder, 5*time.Second); f.h.Status != 401 {
		t.Fatalf("bad token: %+v", f.h)
	}
	f := h.next(running, 15*time.Second)
	var r execResult
	if json.Unmarshal(f.body, &r); f.h.Status != 200 || r.ExitCode == nil || *r.ExitCode != 0 {
		t.Fatalf("the command did not finish: %+v %s", f.h, f.body)
	}
}

// Without the token, a caller gets its 401 at once and the connection closes,
// also when it announced a body and never sent it.
func TestBadTokenClosesTheHTTPConnection(t *testing.T) {
	a, _ := testAgent(t)
	srv := httptest.NewServer(a.httpHandler())
	defer srv.Close()
	conn, err := net.Dial("tcp", srv.Listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	fmt.Fprint(conn, "PUT /files?path=/x HTTP/1.1\r\nHost: vm\r\nAuthorization: Bearer not-the-token\r\nContent-Length: 1000\r\n\r\n")
	sent := time.Now()
	conn.SetReadDeadline(sent.Add(5 * time.Second))
	head := make([]byte, 12)
	if _, err := io.ReadFull(conn, head); err != nil || string(head) != "HTTP/1.1 401" {
		t.Fatalf("%v %q", err, head)
	}
	if d := time.Since(sent); d > time.Second { // not after waiting for the body
		t.Fatalf("the 401 came after %v, not at once", d)
	}
	if _, err := io.ReadAll(conn); err != nil { // ends when the agent hangs up
		t.Fatalf("the agent did not hang up: %v", err)
	}
}

func TestCertificateNamesAndDates(t *testing.T) {
	parse := func(names []string, now time.Time) *x509.Certificate {
		t.Helper()
		b, _, err := selfSigned(names, now)
		if err != nil {
			t.Fatal(err)
		}
		p, _ := pem.Decode(b)
		c, err := x509.ParseCertificate(p.Bytes)
		if err != nil {
			t.Fatal(err)
		}
		return c
	}
	now := time.Date(2030, 5, 1, 0, 0, 0, 0, time.UTC)
	c := parse([]string{"10.0.2.15", "127.0.0.1", "router.lan", "fe80::1"}, now)
	for _, n := range []string{"10.0.2.15", "127.0.0.1", "router.lan", "fe80::1", "vm-agent"} {
		if err := c.VerifyHostname(n); err != nil {
			t.Error(err)
		}
	}
	if c.VerifyHostname("10.0.2.16") == nil || c.VerifyHostname("other.lan") == nil {
		t.Error("valid for a name that nobody gave")
	}
	if c = parse([]string{"10.0.2.15"}, now); len(c.IPAddresses) != 1 || len(c.DNSNames) != 1 {
		t.Error(c.IPAddresses, c.DNSNames)
	}
	// A device without a battery clock: the host, whose clock is right, must still accept it.
	for _, clock := range []time.Time{time.Unix(0, 0), time.Date(2025, 1, 1, 0, 0, 0, 0, time.UTC), now} {
		c = parse([]string{"10.0.2.15"}, clock)
		if now.Before(c.NotBefore) || clock.Before(c.NotBefore) || now.AddDate(4, 0, 0).After(c.NotAfter) {
			t.Errorf("clock %v: valid from %v to %v", clock, c.NotBefore, c.NotAfter)
		}
	}
	for _, bad := range []string{"", "a b", "https://x", "10.0.2.15:8765", "-x"} {
		if _, _, err := selfSigned([]string{"10.0.2.15", bad}, now); err == nil {
			t.Errorf("%q was accepted", bad)
		}
	}
	if initConfig(t.TempDir(), "", "", "router.lan", 8765, false) == nil || initConfig(t.TempDir(), "127.0.0.1:1", "", "router.lan", 0, true) == nil {
		t.Error("-tls-names without a certificate was accepted")
	}
}
