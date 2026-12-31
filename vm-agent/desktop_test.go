package main

import (
	"bytes"
	"context"
	"encoding/json"
	"net"
	"strings"
	"testing"
	"time"
)

func TestParseSession(t *testing.T) {
	for raw, want := range map[string]int{``: sessionService, `null`: sessionService, `"service"`: sessionService,
		`"desktop"`: sessionDesktop, `3`: 3} {
		if got, err := parseSession(json.RawMessage(raw)); err != nil || got != want {
			t.Errorf("%q: got %d, %v", raw, got, err)
		}
	}
	for _, raw := range []string{`0`, `-2`, `1.5`, `"console"`, `true`, `{}`} {
		if _, err := parseSession(json.RawMessage(raw)); errStatus(err) != 400 {
			t.Errorf("%q: wanted 400, got %v", raw, err)
		}
	}
}

// Without a helper, the desktop requests fail with a status that says why.
func TestNoDesktop(t *testing.T) {
	a, _ := testAgent(t)
	c := startStream(t, a).call
	if st, b := c("health", "", testToken, nil); st != 200 || bytes.Contains(b, []byte("desktop")) {
		t.Fatalf("health: %d %s", st, b)
	}
	for _, tc := range []struct {
		op     string
		body   []byte
		status int
	}{
		{"exec", execJSON("echo x", 5, "session", "desktop"), 501},
		{"exec", []byte(`{"command": "echo x", "session": 2}`), 501},
		{"exec", []byte(`{"command": "echo x", "session": "elsewhere"}`), 400},
		{"exec", []byte(`{"command": "echo x", "detach": true}`), 400},
		{"desktop", nil, 501},
		{"close", []byte(`{"handle": null}`), 501},
		{"close", []byte(`{"grace_s": 99}`), 400},
	} {
		if st, b := c(tc.op, "", testToken, tc.body); st != tc.status {
			t.Errorf("%s %s: wanted %d, got %d %s", tc.op, tc.body, tc.status, st, b)
		}
	}
	// Unknown fields still do nothing, as before.
	if r := mustExec(t, c, []byte(`{"command": "echo x", "session": "service"}`)); *r.ExitCode != 0 {
		t.Fatalf("%+v", r)
	}
}

// The service speaks to its helpers with streamClient: it must work against the
// agent's own stream server, large bodies and errors included.
func TestStreamClient(t *testing.T) {
	a, _ := testAgent(t)
	host, guest := net.Pipe()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { _ = a.serveStream(ctx, "test", guest); close(done) }()
	defer func() { cancel(); host.Close(); <-done }()
	c := newStreamClient(&tokenConn{host})
	defer c.Close()

	st, b, err := c.call(ctx, "health", nil, 10*time.Second)
	if err != nil || st != 200 || !bytes.Contains(b, []byte(`"status":"ok"`)) {
		t.Fatalf("health: %d %s %v", st, b, err)
	}
	// Several frames each way: a padded request, and about 130 kB of output.
	big := strings.Repeat("x", 3*maxBodyLen)
	line := "0123456789012345678901234567890123456789"
	cmd := onWindows("for /l %i in (1,1,3000) do @echo "+line, "yes "+line+" | head -n 3000")
	st, b, err = c.call(ctx, "exec", execJSON(cmd, 30, "pad", big), 40*time.Second)
	var r execResult
	if err != nil || st != 200 || json.Unmarshal(b, &r) != nil || strings.Count(r.Stdout, line) != 3000 {
		t.Fatalf("exec: %d %.200s %v", st, b, err)
	}
	st, b, err = c.call(ctx, "nonsense", []byte(big), 10*time.Second)
	if err != nil || st != 400 {
		t.Fatalf("unknown op: %d %s %v", st, b, err)
	}
}

// tokenConn adds the test token to each request frame, as the stream server
// outside the helper wants one.
type tokenConn struct{ net.Conn }

func (t *tokenConn) Write(p []byte) (int, error) {
	var d decoder
	d.buf = p
	f := d.next()
	if f == nil || f.h.Op == "" {
		return t.Conn.Write(p)
	}
	f.h.Token = testToken
	if _, err := t.Conn.Write(encodeFrame(f.h, f.body)); err != nil {
		return 0, err
	}
	return len(p), nil
}
