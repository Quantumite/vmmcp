package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io/fs"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"golang.org/x/sys/unix"
)

// A timeout must also kill children, and a grandchild that moved to its own
// session and was orphaned.
func TestTimeoutKillsTree(t *testing.T) {
	a, _ := testAgent(t)
	c := startStream(t, a).call
	mark := "31.4" + fmt.Sprint(os.Getpid())
	r := mustExec(t, c, execJSON(fmt.Sprintf("sleep %[1]s & (setsid sleep %[1]s >/dev/null 2>&1 &) ; sh -c 'sleep %[1]s; true'; sleep %[1]s", mark), 1))
	if !r.TimedOut {
		t.Fatalf("%+v", r)
	}
	time.Sleep(100 * time.Millisecond)
	if out, _ := exec.Command("pgrep", "-f", "sleep "+mark).Output(); len(out) > 0 {
		t.Fatalf("processes survived: %s", out)
	}
}

func TestBackgroundProcessDoesNotBlock(t *testing.T) {
	a, _ := testAgent(t)
	start := time.Now()
	r := mustExec(t, startStream(t, a).call, execJSON("sleep 5 & echo hi", 20))
	if r.Stdout != "hi\n" || *r.ExitCode != 0 || time.Since(start) > 3*time.Second {
		t.Fatalf("%+v after %v", r, time.Since(start))
	}
}

func TestInterpreterAndCleanup(t *testing.T) {
	tmp := t.TempDir()
	t.Setenv("TMPDIR", tmp)
	a, _ := testAgent(t)
	c := startStream(t, a).call
	r := mustExec(t, c, execJSON("import sys\nprint('it\\'s \"quoted\"')\nsys.exit(3)", 20, "interpreter", "python3"))
	if r.Stdout != "it's \"quoted\"\n" || *r.ExitCode != 3 {
		t.Fatalf("%+v", r)
	}
	mustExec(t, c, execJSON("import time\ntime.sleep(60)", 1, "interpreter", "python3"))
	if left, _ := filepath.Glob(filepath.Join(tmp, "vm-agent-*")); len(left) > 0 {
		t.Fatalf("temporary source left behind: %v", left)
	}
}

func TestTokenIsNotInherited(t *testing.T) {
	t.Setenv("VM_AGENT_TOKEN", testToken)
	p := filepath.Join(t.TempDir(), "c.json")
	os.WriteFile(p, []byte(`{"listen":"127.0.0.1:1"}`), 0o600)
	cfg, err := loadConfig(p)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.token != testToken || os.Getenv("VM_AGENT_TOKEN") != "" {
		t.Fatal("the token is still in the environment")
	}
}

func TestOpenTokenFileIsRefused(t *testing.T) {
	dir := t.TempDir()
	os.WriteFile(filepath.Join(dir, "token"), []byte(testToken), 0o644)
	os.Chmod(filepath.Join(dir, "token"), 0o644)
	p := filepath.Join(dir, "c.json")
	os.WriteFile(p, []byte(`{"listen":"127.0.0.1:1","token_file":"token"}`), 0o600)
	if _, err := loadConfig(p); err == nil || !strings.Contains(err.Error(), "chmod") {
		t.Fatal(err)
	}
}

func TestPutKeepsModeAndLink(t *testing.T) {
	a, _ := testAgent(t)
	dir := t.TempDir()
	real, link := filepath.Join(dir, "real"), filepath.Join(dir, "link")
	os.WriteFile(real, []byte("old"), 0o600)
	os.Chmod(real, 0o750)
	os.Symlink(real, link)
	if _, err := a.put(link, strings.NewReader("new"), false); err != nil {
		t.Fatal(err)
	}
	st, _ := os.Lstat(link)
	rst, _ := os.Stat(real)
	b, _ := os.ReadFile(real)
	if st.Mode()&os.ModeSymlink == 0 || rst.Mode().Perm() != 0o750 || string(b) != "new" {
		t.Fatal("link or mode was lost")
	}
}

// Whoever owns the folder can replace the put's temporary file with a link
// while the upload runs. A root agent must not then change the link's target.
func TestPutDoesNotFollowASwappedTemporaryFile(t *testing.T) {
	a, _ := testAgent(t)
	victim := filepath.Join(t.TempDir(), "victim")
	os.WriteFile(victim, []byte("secret"), 0o600)
	target := filepath.Join(t.TempDir(), "target")
	os.WriteFile(target, []byte("old"), 0o644)
	chmod = func(f *os.File, mode fs.FileMode) error {
		if err := os.Rename(f.Name(), f.Name()+".moved"); err != nil {
			t.Error(err)
		}
		if err := os.Symlink(victim, f.Name()); err != nil {
			t.Error(err)
		}
		return f.Chmod(mode)
	}
	defer func() { chmod = (*os.File).Chmod }()
	_, _ = a.put(target, strings.NewReader("new"), true) // whether it succeeds is not the point
	st, err := os.Stat(victim)
	if err != nil || st.Mode().Perm() != 0o600 {
		t.Fatalf("the put changed another file's mode: %v %v", st.Mode(), err)
	}
	if b, _ := os.ReadFile(victim); string(b) != "secret" {
		t.Fatalf("the put changed another file: %q", b)
	}
}

// The same for the owner, which only root can change and which the test above cannot see: the
// owner goes on the open file, so a link put in its place is not followed.
func TestKeepOwnerDoesNotFollowASwappedFile(t *testing.T) {
	if os.Getuid() != 0 {
		t.Skip("only root can give a file to another user")
	}
	dir := t.TempDir()
	victim := filepath.Join(dir, "victim")
	os.WriteFile(victim, []byte("secret"), 0o600)
	old := filepath.Join(dir, "old")
	os.WriteFile(old, nil, 0o644)
	if err := os.Chown(old, 65534, 65534); err != nil {
		t.Fatal(err)
	}
	replaced, err := os.Stat(old)
	if err != nil {
		t.Fatal(err)
	}
	tmp, err := os.CreateTemp(dir, "tmp")
	if err != nil {
		t.Fatal(err)
	}
	defer tmp.Close()
	if err := os.Rename(tmp.Name(), tmp.Name()+".moved"); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(victim, tmp.Name()); err != nil {
		t.Fatal(err)
	}
	linuxPlatform{}.KeepOwner(tmp, replaced)
	uid := func(st fs.FileInfo, err error) uint32 {
		if err != nil {
			t.Fatal(err)
		}
		return st.Sys().(*syscall.Stat_t).Uid
	}
	if got := uid(os.Stat(victim)); got != 0 {
		t.Fatalf("the link's target was given to user %d", got)
	}
	if got := uid(tmp.Stat()); got != 65534 {
		t.Fatalf("the new file belongs to user %d, not to the owner of the file it replaces", got)
	}
}

func TestGetProcAndFIFO(t *testing.T) {
	a, _ := testAgent(t)
	c := startStream(t, a).call
	if st, b := c("get", "/proc/self/status", testToken, nil); st != 200 || !strings.Contains(string(b), "Pid:") {
		t.Fatal(st)
	}
	fifo := filepath.Join(t.TempDir(), "fifo")
	unix.Mkfifo(fifo, 0o600)
	if st, _ := c("get", fifo, testToken, nil); st != 400 {
		t.Fatal(st)
	}
}

// The real serial code on a pseudo-terminal, which starts in terminal mode
// with echo on, so this also proves that raw mode is set.
func TestSerialPort(t *testing.T) {
	m, err := os.OpenFile("/dev/ptmx", os.O_RDWR|unix.O_NOCTTY, 0)
	if err != nil {
		t.Skip(err)
	}
	defer m.Close()
	n, err := unix.IoctlGetUint32(int(m.Fd()), unix.TIOCGPTN)
	if err != nil {
		t.Fatal(err)
	}
	unix.IoctlSetPointerInt(int(m.Fd()), unix.TIOCSPTLCK, 0)
	name := fmt.Sprintf("/dev/pts/%d", n)
	keep, err := os.OpenFile(name, os.O_RDWR|unix.O_NOCTTY, 0) // stops hang-ups between opens
	if err != nil {
		t.Fatal(err)
	}
	defer keep.Close()
	a, _ := testAgent(t)
	a.cfg.Serial = []string{name}
	a.cfg.SerialBaud = 115200
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { a.serveSerial(ctx, name); close(done) }()
	time.Sleep(300 * time.Millisecond)
	checkChannel(t, newStreamHost(t, m).call, t.TempDir(), 1<<20)
	cancel()
	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatal("the port did not close")
	}
}

// The main use: put a program, then run it with a command.
func TestPutAndRunProgram(t *testing.T) {
	a, _ := testAgent(t)
	srv := httptest.NewServer(a.httpHandler())
	defer srv.Close()
	program, err := os.ReadFile("/bin/true")
	if err != nil {
		t.Skip(err)
	}
	h := startStream(t, a)
	dir := t.TempDir()
	path := func(n string) string { return filepath.Join(dir, n) }
	run := func(file string) int { return *mustExec(t, h.call, execJSON(file, 10)).ExitCode }

	if st, _ := h.call("put", path("plain"), testToken, program); st != 200 || run(path("plain")) != 126 {
		t.Fatal("a plain put should not be executable")
	}
	req, _ := http.NewRequest("PUT", srv.URL+"/files?executable=true&path="+path("http"), bytes.NewReader(program))
	req.Header.Set("Authorization", "Bearer "+testToken)
	if resp, err := srv.Client().Do(req); err != nil || resp.StatusCode != 200 || run(path("http")) != 0 {
		t.Fatal(resp, err)
	}
	h.executable = true
	if st, _ := h.call("put", path("stream"), testToken, program); st != 200 || run(path("stream")) != 0 {
		t.Fatal(st)
	}
	h.executable = false
	cp, _ := json.Marshal(map[string]any{"src": path("plain"), "dst": path("copy"), "executable": true})
	if st, _ := h.call("copy", "", testToken, cp); st != 200 || run(path("copy")) != 0 {
		t.Fatal(st)
	}
	// A private file becomes executable for its owner only.
	os.WriteFile(path("private"), nil, 0o600)
	a.put(path("private"), bytes.NewReader(program), true)
	if st, _ := os.Stat(path("private")); st.Mode().Perm() != 0o700 {
		t.Fatal(st.Mode())
	}
	// Refused: an error, and nothing left behind.
	chmod = func(*os.File, fs.FileMode) error { return fs.ErrPermission }
	defer func() { chmod = (*os.File).Chmod }()
	if _, err := a.put(path("refused"), bytes.NewReader(program), true); errStatus(err) != 403 {
		t.Fatal(err)
	}
	if _, err := os.Stat(path("refused")); err == nil {
		t.Fatal("a file that cannot run was left behind")
	}
}
