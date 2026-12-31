package main

import (
	"context"
	"encoding/json"
	"log/slog"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"golang.org/x/sys/windows"
)

// deskTest runs the service's side and the helper in this process: the test's
// own account and session stand for LocalService and the signed-in user.
type deskTest struct {
	a       *Agent
	call    caller
	session uint32
	user    string
	starts  atomic.Int32
}

func newDeskTest(t *testing.T) *deskTest {
	d := &deskTest{}
	hello, err := selfHello()
	if err != nil {
		t.Fatal(err)
	}
	d.session, d.user = hello.Session, hello.User
	tu, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	var helpers sync.WaitGroup
	saved := []func(){}
	set := func(restore func()) { saved = append(saved, restore) }
	{
		p, o, s, r, w := desktopPipe, serviceOwners, serviceSession, refuseSession0, helperStartWait
		i, st, e, l, sp := helperTaskInstalled, startHelperTask, endHelperTask, listSessions, servicePID
		set(func() {
			desktopPipe, serviceOwners, serviceSession, refuseSession0, helperStartWait = p, o, s, r, w
			helperTaskInstalled, startHelperTask, endHelperTask, listSessions, servicePID = i, st, e, l, sp
		})
	}
	desktopPipe = `\\.\pipe\vmmcp-desktop-test-` + newID()
	serviceOwners = []string{tu.User.Sid.String()}
	serviceSession = d.session
	refuseSession0 = false
	servicePID = func() (uint32, error) { return windows.GetCurrentProcessId(), nil } // the test is the service
	helperStartWait = 5 * time.Second
	helperTaskInstalled = func() bool { return true }
	endHelperTask = func() {}
	listSessions = func() ([]wtsSession, error) {
		return []wtsSession{{id: d.session, user: d.user, state: "active"}}, nil
	}
	startHelperTask = func(session uint32) error {
		d.starts.Add(1)
		helpers.Go(func() {
			if err := runHelper(ctx, desktopPipe, slog.New(slog.DiscardHandler)); err != nil {
				t.Log("helper:", err)
			}
		})
		return nil
	}

	d.a, _ = testAgent(t)
	var wg sync.WaitGroup
	d.a.desktop = startDesktop(ctx, d.a, &wg)
	d.call = startStream(t, d.a).call
	t.Cleanup(func() {
		cancel()
		wg.Wait()
		helpers.Wait()
		for _, restore := range saved {
			restore()
		}
	})
	for end := time.Now().Add(5 * time.Second); !d.a.desktop.Available(); time.Sleep(50 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatal("the desktop pipe did not come up")
		}
	}
	return d
}

func (d *deskTest) json(t *testing.T, op string, body []byte, want int, v any) {
	t.Helper()
	st, b := d.call(op, "", testToken, body)
	if st != want {
		t.Fatalf("%s %s: wanted %d, got %d %s", op, body, want, st, b)
	}
	if v != nil {
		if err := json.Unmarshal(b, v); err != nil {
			t.Fatalf("%s: %v: %s", op, err, b)
		}
	}
}

type detachAnswer struct {
	execResult
	Handle  string   `json:"handle"`
	PID     int      `json:"pid"`
	Windows []string `json:"windows"`
}

func TestDesktopExec(t *testing.T) {
	d := newDeskTest(t)
	var h map[string]any
	d.json(t, "health", nil, 200, &h)
	if h["desktop"] != true {
		t.Fatalf("health: %v", h)
	}
	var r execResult
	d.json(t, "exec", deskJSON("echo %USERNAME%", 20, false), 200, &r)
	if *r.ExitCode != 0 || !strings.Contains(strings.ToLower(d.user), strings.ToLower(strings.TrimSpace(r.Stdout))) {
		t.Fatalf("%+v, user %s", r, d.user)
	}
	// By id, on the helper that already runs.
	body, _ := json.Marshal(map[string]any{"command": "exit /b 4", "session": d.session})
	d.json(t, "exec", body, 200, &r)
	if *r.ExitCode != 4 || d.starts.Load() != 1 {
		t.Fatalf("%+v, %d starts", r, d.starts.Load())
	}
	body, _ = json.Marshal(map[string]any{"command": "echo x", "session": d.session + 100})
	d.json(t, "exec", body, 409, nil)
}

// A detached program without a window: listed, then killed by close.
func TestDesktopDetachAndClose(t *testing.T) {
	d := newDeskTest(t)
	var r detachAnswer
	d.json(t, "exec", deskJSON("ping -n 60 127.0.0.1", 2, true), 200, &r)
	if r.Handle == "" || r.PID == 0 || r.ExitCode != nil || r.TimedOut || r.Windows == nil {
		t.Fatalf("%+v", r)
	}
	var list desktopList
	d.json(t, "desktop", nil, 200, &list)
	if len(list.Sessions) != 1 || !list.Sessions[0].Helper || len(list.Sessions[0].Programs) != 1 ||
		list.Sessions[0].Programs[0].Handle != r.Handle {
		t.Fatalf("%+v", list)
	}
	var c closeResult
	d.json(t, "close", []byte(`{"handle": "`+r.Handle+`", "grace_s": 1}`), 200, &c)
	if len(c.Programs) != 1 || c.Programs[0].How != "killed" || c.Programs[0].Handle != r.Handle {
		t.Fatalf("%+v", c)
	}
	d.json(t, "desktop", nil, 200, &list)
	if len(list.Sessions[0].Programs) != 0 {
		t.Fatalf("%+v", list)
	}
	d.json(t, "close", []byte(`{"handle": "`+r.Handle+`"}`), 404, nil)
	d.json(t, "close", []byte(`{"handle": "nonsense"}`), 404, nil)
}

// A detached command that ends at once is answered as without detach, and
// whatever a desktop command leaves behind dies with it.
func TestDesktopShortCommands(t *testing.T) {
	d := newDeskTest(t)
	var r detachAnswer
	d.json(t, "exec", deskJSON("exit /b 3", 10, true), 200, &r)
	if r.Handle != "" || r.ExitCode == nil || *r.ExitCode != 3 {
		t.Fatalf("%+v", r)
	}
	// A timeout kills the command in the helper too.
	d.json(t, "exec", deskJSON("ping -n 30 127.0.0.1", 1, false), 200, &r)
	if !r.TimedOut || r.ExitCode != nil {
		t.Fatalf("%+v", r)
	}
}

// Close with no handle stops the helper; the next request starts a new one.
func TestDesktopCloseAllAndRestart(t *testing.T) {
	d := newDeskTest(t)
	var r detachAnswer
	for range 2 {
		d.json(t, "exec", deskJSON("ping -n 60 127.0.0.1", 1, true), 200, &r)
	}
	var c closeResult
	d.json(t, "close", []byte(`{"handle": null, "grace_s": 0}`), 200, &c)
	if len(c.Programs) != 2 || c.Programs[0].How != "killed" || c.Programs[1].How != "killed" {
		t.Fatalf("%+v", c)
	}
	var list desktopList
	for end := time.Now().Add(10 * time.Second); ; time.Sleep(200 * time.Millisecond) {
		d.json(t, "desktop", nil, 200, &list)
		if !list.Sessions[0].Helper {
			break
		}
		if time.Now().After(end) {
			t.Fatalf("the helper did not exit: %+v", list)
		}
	}
	var e execResult
	d.json(t, "exec", deskJSON("echo again", 20, false), 200, &e)
	if *e.ExitCode != 0 || d.starts.Load() != 2 {
		t.Fatalf("%+v, %d starts", e, d.starts.Load())
	}
}

// A helper refuses a pipe that is not the service's, so no helper connects.
func TestDesktopHelperRefusesStranger(t *testing.T) {
	d := newDeskTest(t)
	serviceOwners = []string{"S-1-5-19"} // the test's pipe belongs to the test's account
	d.json(t, "exec", deskJSON("echo x", 10, false), 409, nil)
}

// The right owner is not enough: other services share the account, so the
// helper also wants the pipe's server to be the service's own process.
func TestDesktopHelperRefusesOtherProcess(t *testing.T) {
	d := newDeskTest(t)
	servicePID = func() (uint32, error) { return windows.GetCurrentProcessId() + 4, nil }
	d.json(t, "exec", deskJSON("echo x", 10, false), 409, nil)
}

// A command right after close-all gets a new helper at once, not an error or a
// wait for the old one to be forgotten, and the new helper's handles do not
// match the old ones.
func TestDesktopRightAfterCloseAll(t *testing.T) {
	d := newDeskTest(t)
	var first, second detachAnswer
	d.json(t, "exec", deskJSON("ping -n 60 127.0.0.1", 1, true), 200, &first)
	d.json(t, "close", []byte(`{"handle": null, "grace_s": 0}`), 200, nil)
	var e execResult
	start := time.Now()
	d.json(t, "exec", deskJSON("echo again", 20, false), 200, &e)
	if *e.ExitCode != 0 || d.starts.Load() != 2 {
		t.Fatalf("%+v, %d starts", e, d.starts.Load())
	}
	if took := time.Since(start); took > 2500*time.Millisecond { // the old helper is forgotten only after 3 s
		t.Fatalf("the new helper took %v", took)
	}
	d.json(t, "exec", deskJSON("ping -n 60 127.0.0.1", 1, true), 200, &second)
	if first.Handle == second.Handle {
		t.Fatalf("handle %s was given twice", first.Handle)
	}
	d.json(t, "close", []byte(`{"handle": "`+first.Handle+`"}`), 404, nil)
	d.json(t, "close", []byte(`{"handle": "`+second.Handle+`", "grace_s": 0}`), 200, nil)
}

// Polite close: the program's window gets WM_CLOSE and the program exits.
// Run interactively, this shows a "vmmcp close test" window on your desktop for a few seconds.
func TestDesktopPoliteClose(t *testing.T) {
	d := newDeskTest(t)
	ps := `Add-Type -AssemblyName System.Windows.Forms; $f = New-Object Windows.Forms.Form; $f.Text = 'vmmcp close test'; [void]$f.ShowDialog()`
	var r detachAnswer
	d.json(t, "exec", deskJSON(`powershell -NoProfile -Command "`+ps+`"`, 30, true), 200, &r)
	if r.Handle == "" || len(r.Windows) != 1 || !strings.HasPrefix(r.Windows[0], "powershell.exe: vmmcp close test") {
		t.Fatalf("%+v", r)
	}
	var c closeResult
	d.json(t, "close", []byte(`{"handle": "`+r.Handle+`", "grace_s": 10}`), 200, &c)
	if len(c.Programs) != 1 || c.Programs[0].How != "exited" || c.Programs[0].ExitCode == nil {
		t.Fatalf("%+v", c)
	}
}

// deskJSON is an exec request for the desktop session.
func deskJSON(command string, timeout float64, detach bool) []byte {
	b, _ := json.Marshal(map[string]any{"command": command, "timeout_s": timeout, "session": "desktop", "detach": detach})
	return b
}
