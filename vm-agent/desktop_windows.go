package main

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

// The service's side of the desktop helper (PROTOCOL.md, "Desktop helper").
// The helper itself is in helper_windows.go.

const (
	serviceName                      = "vm-agent"
	helperTaskFolder, helperTaskName = `\`, "vmmcp-desktop-helper"
	helperIdleS                      = 600
)

// errHelperGone: the helper exited, or is about to, after the request chose it.
var errHelperGone = errors.New("the desktop helper has exited")

var (
	kernel32 = windows.NewLazySystemDLL("kernel32.dll")
	advapi32 = windows.NewLazySystemDLL("advapi32.dll")
	wtsapi32 = windows.NewLazySystemDLL("wtsapi32.dll")

	impersonateNamedPipeClient  = advapi32.NewProc("ImpersonateNamedPipeClient")
	getNamedPipeClientSessionID = kernel32.NewProc("GetNamedPipeClientSessionId")
	getNamedPipeServerSessionID = kernel32.NewProc("GetNamedPipeServerSessionId")
	waitNamedPipeW              = kernel32.NewProc("WaitNamedPipeW")
	wtsQuerySessionInformationW = wtsapi32.NewProc("WTSQuerySessionInformationW")
)

// Replaced in tests, which run in a user's session and start no task.
var (
	desktopPipe = `\\.\pipe\vmmcp-desktop`
	// The service's account (the owner, named when the pipe is made) may do anything with the pipe.
	// Interactive users may connect, read and write, but not create an instance of their own: 0x12018b
	// is FILE_GENERIC_READ | FILE_WRITE_DATA | FILE_WRITE_ATTRIBUTES, without FILE_CREATE_PIPE_INSTANCE.
	desktopPipeSDDL     = "D:P(A;;GA;;;OW)(A;;0x12018b;;;IU)"
	refuseSession0      = true
	helperStartWait     = 15 * time.Second
	helperTaskInstalled = func() bool {
		return exec.Command(systemExe("schtasks.exe"), "/query", "/tn", `\`+helperTaskName).Run() == nil
	}
	startHelperTask = runHelperTask
	endHelperTask   = func() {
		_ = exec.Command(systemExe("schtasks.exe"), "/end", "/tn", `\`+helperTaskName).Run() // best effort
	}
	listSessions = wtsSessions
)

func systemExe(name string) string {
	sys, err := windows.GetSystemDirectory()
	if err != nil {
		sys = `C:\Windows\System32`
	}
	return filepath.Join(sys, name)
}

// runHelperTask starts the helper task in one session. Run or schtasks /run
// would start it in every session that has a signed-in user.
func runHelperTask(session uint32) error {
	// The only value in the script is a number.
	script := fmt.Sprintf(`$ErrorActionPreference = 'Stop'
try {
  $s = New-Object -ComObject Schedule.Service; $s.Connect()
  [void]$s.GetFolder('%s').GetTask('%s').RunEx($null, 4, %d, $null)  # 4: TASK_RUN_USE_SESSION_ID
  'ok'
} catch { $e = $_.Exception; while ($e.InnerException) { $e = $e.InnerException }; '0x{0:X8} {1}' -f $e.HResult, $e.Message }`,
		helperTaskFolder, helperTaskName, session)
	out, err := exec.Command(systemExe(`WindowsPowerShell\v1.0\powershell.exe`), "-NoProfile", "-NonInteractive", "-Command", script).Output()
	res := strings.TrimSpace(string(out))
	switch {
	case err != nil:
		return errf(500, "could not start the desktop helper: %v", err)
	case res == "ok":
		return nil
	case strings.HasPrefix(res, "0x80070057"), strings.HasPrefix(res, "0x80070002"): // E_INVALIDARG, ERROR_FILE_NOT_FOUND
		return errf(409, "session %d has no signed-in user", session)
	}
	return errf(500, "could not start the desktop helper: %s", res)
}

// Answers to desktop and close, as PROTOCOL.md gives them.
type (
	programInfo struct {
		Handle  string   `json:"handle"`
		PID     int      `json:"pid"`
		Command string   `json:"command"`
		Windows []string `json:"windows"`
	}
	sessionInfo struct {
		ID       uint32        `json:"id"`
		User     string        `json:"user"`
		State    string        `json:"state"`
		Helper   bool          `json:"helper"`
		Programs []programInfo `json:"programs"`
	}
	desktopList struct {
		Sessions []sessionInfo `json:"sessions"`
	}
	helperList struct { // the helper's own answer to desktop
		Programs []programInfo `json:"programs"`
	}
	closedProgram struct {
		Handle   string   `json:"handle"`
		How      string   `json:"how"` // exited, killed or gone
		ExitCode *int     `json:"exit_code"`
		Windows  []string `json:"windows"`
	}
	closeResult struct {
		Programs []closedProgram `json:"programs"`
		// Errors names the sessions whose helper could not close everything.
		Errors []string `json:"errors,omitempty"`
	}
)

type wtsSession struct {
	id          uint32
	user, state string
}

// wtsSessions lists the sessions that have a signed-in user. Never use
// WTSGetActiveConsoleSessionId for this: a Hyper-V enhanced session or a
// Remote Desktop user is not on the console.
func wtsSessions() ([]wtsSession, error) {
	var p *windows.WTS_SESSION_INFO
	var n uint32
	if err := windows.WTSEnumerateSessions(0, 0, 1, &p, &n); err != nil {
		return nil, errf(500, "cannot list sessions: %v", err)
	}
	defer windows.WTSFreeMemory(uintptr(unsafe.Pointer(p))) //nolint:gosec // frees what WTSEnumerateSessions allocated
	var out []wtsSession
	for _, s := range unsafe.Slice(p, n) { //nolint:gosec // the n entries WTSEnumerateSessions returned
		const wtsUserName, wtsDomainName = 5, 7
		user := wtsString(s.SessionID, wtsUserName)
		if s.SessionID == 0 || user == "" {
			continue
		}
		state := "other"
		switch s.State {
		case windows.WTSActive:
			state = "active"
		case windows.WTSDisconnected:
			state = "disconnected"
		}
		out = append(out, wtsSession{s.SessionID, wtsString(s.SessionID, wtsDomainName) + `\` + user, state})
	}
	return out, nil
}

func wtsString(session uint32, class uintptr) string {
	var p *uint16
	var n uint32
	if r, _, _ := wtsQuerySessionInformationW.Call(0, uintptr(session), class, uintptr(unsafe.Pointer(&p)), //nolint:gosec // out parameters of the call
		uintptr(unsafe.Pointer(&n))); r == 0 || p == nil {
		return ""
	}
	defer windows.WTSFreeMemory(uintptr(unsafe.Pointer(p)))
	return windows.UTF16PtrToString(p)
}

type desktopService struct {
	a         *Agent
	pipeOK    atomic.Bool
	installed atomic.Bool
	checked   atomic.Int64 // when installed was last read, in Unix seconds

	mu       sync.Mutex
	helpers  map[uint32]*deskHelper
	starting map[uint32]uint64 // sessions whose helper was started and has not said hello, to the start's number
	starts   uint64
	changed  chan struct{} // closed and replaced whenever helpers or starting change
}

// deskHelper is a connected helper: one process in one session, with a few
// pipe connections that wait for requests.
type deskHelper struct {
	session uint32
	user    string
	pid     uint32
	tag     string // in its programs' handles: a later helper numbers from 1 again
	idle    chan *streamClient
	gone    chan struct{} // closed when the service forgets it
	conns   int
	exiting bool            // it answered a close of everything, and then exits
	handles map[string]bool // its programs, as far as the service has seen
}

// startDesktop makes the pipe and waits for helpers until ctx ends.
func startDesktop(ctx context.Context, a *Agent, wg *sync.WaitGroup) Desktop {
	d := &desktopService{a: a, helpers: map[uint32]*deskHelper{}, starting: map[uint32]uint64{}, changed: make(chan struct{})}
	d.installed.Store(helperTaskInstalled())
	d.checked.Store(time.Now().Unix())
	wg.Add(1)
	go func() {
		defer wg.Done()
		d.serve(ctx)
	}()
	return d
}

func (d *desktopService) Available() bool {
	if !d.pipeOK.Load() {
		return false
	}
	// install.ps1 -Desktop may have run since the agent started.
	if now := time.Now().Unix(); !d.installed.Load() && now-d.checked.Load() >= 30 {
		d.checked.Store(now)
		d.installed.Store(helperTaskInstalled())
	}
	return d.installed.Load()
}

// broadcast wakes everyone waiting for a helper. Call it with mu held.
func (d *desktopService) broadcast() {
	close(d.changed)
	d.changed = make(chan struct{})
}

func (d *desktopService) serve(ctx context.Context) {
	// The owner is named, because helpers check it: LocalSystem's token, like an elevated
	// administrator's, would otherwise make Administrators the owner. A process may always
	// name its own user as owner.
	tu, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		d.a.log.Error("cannot read the service's account; the desktop is off", "error", err.Error())
		return
	}
	sd, err := windows.SecurityDescriptorFromString("O:" + tu.User.Sid.String() + desktopPipeSDDL)
	if err != nil {
		d.a.log.Error("bad desktop pipe security descriptor; the desktop is off", "error", err.Error())
		return
	}
	sa := &windows.SecurityAttributes{Length: uint32(unsafe.Sizeof(windows.SecurityAttributes{})), SecurityDescriptor: sd}
	name, err := windows.UTF16PtrFromString(desktopPipe)
	if err != nil {
		return
	}
	first := true
	for ctx.Err() == nil {
		flags := uint32(windows.PIPE_ACCESS_DUPLEX | windows.FILE_FLAG_OVERLAPPED)
		if first {
			flags |= windows.FILE_FLAG_FIRST_PIPE_INSTANCE // fails if someone else already made a pipe of that name
		}
		h, err := windows.CreateNamedPipe(name, flags,
			windows.PIPE_TYPE_BYTE|windows.PIPE_READMODE_BYTE|windows.PIPE_WAIT|windows.PIPE_REJECT_REMOTE_CLIENTS,
			windows.PIPE_UNLIMITED_INSTANCES, 64<<10, 64<<10, 0, sa)
		if err != nil {
			if first {
				d.a.log.Error("cannot create the desktop pipe, which another program may hold; the desktop is off",
					"pipe", desktopPipe, "error", err.Error())
				return
			}
			d.a.log.Warn("cannot create another desktop pipe instance", "error", err.Error())
			select {
			case <-ctx.Done():
			case <-time.After(time.Second):
			}
			continue
		}
		if first {
			first = false
			d.pipeOK.Store(true)
			defer d.pipeOK.Store(false)
		}
		conn, err := connectPipe(ctx, h)
		if err != nil {
			continue
		}
		go d.welcome(ctx, conn, h)
	}
}

// connectPipe waits for a client on a new pipe instance, and closes h if it fails.
func connectPipe(ctx context.Context, h windows.Handle) (*handleConn, error) {
	ev, err := windows.CreateEvent(nil, 1, 0, nil)
	if err != nil {
		windows.CloseHandle(h)
		return nil, err
	}
	defer windows.CloseHandle(ev)
	ov := &windows.Overlapped{HEvent: ev}
	err = windows.ConnectNamedPipe(h, ov)
	if errors.Is(err, windows.ERROR_IO_PENDING) {
		stop := context.AfterFunc(ctx, func() { _ = windows.CancelIoEx(h, ov) })
		var n uint32
		err = windows.GetOverlappedResult(h, ov, &n, true)
		stop()
	}
	if err != nil && !errors.Is(err, windows.ERROR_PIPE_CONNECTED) {
		windows.CloseHandle(h)
		return nil, err
	}
	return newHandleConn(h)
}

type helloRequest struct {
	Session uint32 `json:"session"`
	User    string `json:"user"`
	PID     uint32 `json:"pid"`
	Version string `json:"version"`
}

type helloAnswer struct {
	IdleS          float64 `json:"idle_s"`
	MaxTimeoutS    float64 `json:"max_timeout_s"`
	MaxOutputBytes int     `json:"max_output_bytes"`
	MaxExecs       int     `json:"max_execs"`
}

// welcome reads a helper's hello, checks who it is, and adds the connection to its pool.
func (d *desktopService) welcome(ctx context.Context, conn *handleConn, h windows.Handle) {
	c := newStreamClient(conn)
	f, err := c.recv(ctx, 5*time.Second)
	if err != nil || f.h.Op != "hello" || f.h.Seq == nil || *f.h.Seq != 0 || (f.h.More != nil && *f.h.More) {
		c.Close()
		return
	}
	zero, last := 0, false
	reply := func(status int, v any) {
		b, _ := json.Marshal(v)
		_ = c.write(frameHeader{ID: f.h.ID, Status: status, Seq: &zero, More: &last}, b) // a failure shows when it is used
	}
	refuse := func(reason string, args ...any) {
		d.a.log.Warn("refused a desktop helper", append([]any{"reason", reason}, args...)...)
		reply(403, map[string]string{"error": reason})
		c.Close()
	}
	var hello helloRequest
	if err := json.Unmarshal(f.body, &hello); err != nil {
		refuse("bad hello")
		return
	}
	// Windows lets the service impersonate a pipe client only once it has read from it.
	user, session, err := pipeClientIdentity(h)
	switch {
	case err != nil:
		refuse("cannot tell who the client is", "error", err.Error())
		return
	case session != hello.Session || !strings.EqualFold(user, hello.User):
		refuse("the hello does not match the client", "session", session, "user", user)
		return
	case refuseSession0 && session == 0:
		refuse("a helper may not run in session 0")
		return
	case hello.Version != version:
		refuse("the helper is another version", "helper_version", hello.Version)
		return
	}
	cfg := d.a.cfg
	d.mu.Lock()
	hp := d.helpers[session]
	switch {
	case hp != nil && hp.exiting:
		// The old one is on its way out and opens no more connections, so this is
		// the helper that replaces it.
		d.forget(hp)
		hp = nil
	case hp != nil && hp.pid != hello.PID:
		d.mu.Unlock()
		refuse("another helper is connected for this session", "session", session)
		return
	}
	if hp == nil {
		hp = &deskHelper{session: session, user: user, pid: hello.PID, tag: helperTag(), handles: map[string]bool{},
			idle: make(chan *streamClient, cfg.MaxExecs+1), gone: make(chan struct{})}
		d.helpers[session] = hp
		delete(d.starting, session) // the start it came from is done
		d.broadcast()
		d.a.log.Info("desktop helper connected", "session", session, "user", user, "pid", hello.PID)
	}
	if hp.conns++; hp.conns == 1 {
		d.broadcast() // a request may be waiting for it to come back
	}
	d.mu.Unlock()
	reply(200, helloAnswer{IdleS: helperIdleS, MaxTimeoutS: cfg.MaxTimeoutS, MaxOutputBytes: cfg.MaxOutputBytes, MaxExecs: cfg.MaxExecs})
	d.release(hp, c)
	go func() {
		<-c.done
		d.mu.Lock()
		defer d.mu.Unlock()
		if hp.conns--; hp.conns == 0 {
			// A helper reconnects after the service drops a connection; one that does not has gone.
			time.AfterFunc(3*time.Second, func() {
				d.mu.Lock()
				defer d.mu.Unlock()
				if hp.conns == 0 && d.helpers[session] == hp {
					d.forget(hp)
				}
			})
		}
	}()
}

// helperTag is a short random name for a helper's programs.
func helperTag() string {
	b := make([]byte, 4)
	_, _ = rand.Read(b) // never fails on Windows
	return hex.EncodeToString(b)
}

// forget drops a helper that has gone or is going. Call it with mu held.
func (d *desktopService) forget(hp *deskHelper) {
	if d.helpers[hp.session] != hp {
		return
	}
	delete(d.helpers, hp.session)
	close(hp.gone)
	d.broadcast()
	d.a.log.Info("desktop helper gone", "session", hp.session, "pid", hp.pid)
}

// pipeClientIdentity returns the user and session of the pipe's client.
func pipeClientIdentity(h windows.Handle) (string, uint32, error) {
	var pipeSession uint32
	if r, _, err := getNamedPipeClientSessionID.Call(uintptr(h), uintptr(unsafe.Pointer(&pipeSession))); r == 0 {
		return "", 0, err
	}
	type result struct {
		sid     *windows.SID
		session uint32
		err     error
	}
	ch := make(chan result, 1)
	go func() {
		// While impersonating, this thread is the client. If it cannot go back, the
		// goroutine ends still locked to it, and Go then ends the thread too.
		runtime.LockOSThread()
		if r, _, err := impersonateNamedPipeClient.Call(uintptr(h)); r == 0 {
			runtime.UnlockOSThread()
			ch <- result{err: err}
			return
		}
		var res result
		var tok windows.Token
		if res.err = windows.OpenThreadToken(windows.CurrentThread(), windows.TOKEN_QUERY, true, &tok); res.err == nil {
			var tu *windows.Tokenuser
			if tu, res.err = tok.GetTokenUser(); res.err == nil {
				res.sid, res.err = tu.User.Sid.Copy()
			}
			if res.err == nil {
				var n uint32
				res.err = windows.GetTokenInformation(tok, windows.TokenSessionId, (*byte)(unsafe.Pointer(&res.session)), 4, &n)
			}
			tok.Close()
		}
		if windows.RevertToSelf() != nil {
			ch <- result{err: errors.New("could not stop impersonating")}
			return
		}
		runtime.UnlockOSThread()
		ch <- res
	}()
	res := <-ch
	if res.err != nil {
		return "", 0, res.err
	}
	if res.session != pipeSession {
		return "", 0, fmt.Errorf("the token says session %d, the pipe %d", res.session, pipeSession)
	}
	account, domain, _, err := res.sid.LookupAccount("")
	if err != nil {
		return "", 0, err
	}
	return domain + `\` + account, res.session, nil
}

// release puts a connection back in its helper's pool.
func (d *desktopService) release(hp *deskHelper, c *streamClient) {
	select {
	case hp.idle <- c:
	default:
		c.Close()
	}
}

// conn takes a connection from the pool, waiting for the helper to open one.
func (d *desktopService) conn(ctx context.Context, hp *deskHelper) (*streamClient, error) {
	t := time.NewTimer(10 * time.Second)
	defer t.Stop()
	for {
		select {
		case c := <-hp.idle:
			if !c.Closed() {
				return c, nil
			}
		case <-hp.gone:
			return nil, errHelperGone
		case <-t.C:
			return nil, errf(429, "the desktop helper in session %d has no free connection", hp.session)
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
}

// ensure finds the session a request names and its helper, starting it if needed.
func (d *desktopService) ensure(ctx context.Context, sel int) (*deskHelper, error) {
	sessions, err := listSessions()
	if err != nil {
		return nil, err
	}
	var target *wtsSession
	if sel == sessionDesktop {
		switch len(sessions) {
		case 0:
			return nil, errf(409, "nobody is signed in")
		case 1:
			target = &sessions[0]
		default:
			var names []string
			for _, s := range sessions {
				names = append(names, fmt.Sprintf("%d %s (%s)", s.id, s.user, s.state))
			}
			return nil, errf(409, "%d users are signed in, in sessions %s: give the session id", len(sessions), strings.Join(names, ", "))
		}
	} else {
		for i := range sessions {
			if int(sessions[i].id) == sel {
				target = &sessions[i]
			}
		}
		if target == nil {
			return nil, errf(409, "session %d has no signed-in user", sel)
		}
	}
	id := target.id
	deadline := time.NewTimer(helperStartWait)
	defer deadline.Stop()
	for {
		d.mu.Lock()
		hp := d.helpers[id]
		// A helper with no connection has just exited or is reconnecting: wait to see which.
		// One that is exiting is replaced at once.
		ready := hp != nil && hp.conns > 0 && !hp.exiting
		_, pending := d.starting[id]
		start := (hp == nil || hp.exiting) && !pending
		var n uint64
		if start {
			d.starts++
			n = d.starts
			d.starting[id] = n
		}
		changed := d.changed
		d.mu.Unlock()
		if ready {
			return hp, nil
		}
		if start {
			if err := startHelperTask(id); err != nil {
				d.mu.Lock()
				delete(d.starting, id)
				d.broadcast()
				d.mu.Unlock()
				return nil, err
			}
			time.AfterFunc(helperStartWait, func() { // a start that never said hello may be tried again
				d.mu.Lock()
				defer d.mu.Unlock()
				if d.starting[id] == n {
					delete(d.starting, id)
					d.broadcast()
				}
			})
		}
		select {
		case <-changed:
		case <-deadline.C:
			return nil, errf(409, "the desktop helper did not start in session %d", id)
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
}

// call sends one request to a helper. On failure the connection is dropped,
// which also kills what the helper was running for it.
func (d *desktopService) call(ctx context.Context, hp *deskHelper, op string, body []byte, wait time.Duration) ([]byte, error) {
	c, err := d.conn(ctx, hp)
	if err != nil {
		return nil, err
	}
	st, out, err := c.call(ctx, op, body, wait)
	if err != nil {
		c.Close()
		if ctx.Err() != nil {
			return nil, errf(500, "the host disconnected or the agent is stopping")
		}
		return nil, errf(500, "the desktop helper in session %d did not answer: %v", hp.session, err)
	}
	d.release(hp, c)
	if st != 200 {
		var e struct{ Error string }
		_ = json.Unmarshal(out, &e) // an empty message is still an error
		return nil, errf(st, "%s", e.Error)
	}
	return out, nil
}

// fullHandle is what the host sees: the session, the helper's tag and the
// helper's own handle. The random tag keeps an old handle from naming a program of
// a later helper, which numbers its programs from 1 again.
func fullHandle(hp *deskHelper, local string) string {
	return fmt.Sprintf("%d-%s-%s", hp.session, hp.tag, local)
}

func splitHandle(h string) (session uint32, tag, local string, ok bool) {
	parts := strings.SplitN(h, "-", 3)
	if len(parts) != 3 || parts[1] == "" || parts[2] == "" {
		return 0, "", "", false
	}
	s, err := strconv.ParseUint(parts[0], 10, 32)
	return uint32(s), parts[1], parts[2], err == nil //nolint:gosec // ParseUint was given 32 bits
}

func (d *desktopService) Exec(ctx context.Context, sel int, body []byte, timeout float64) (json.RawMessage, error) {
	var hp *deskHelper
	var out []byte
	var err error
	// A helper that exits just as it is chosen is not an error: start another. The
	// request was not sent, since that needs a connection.
	for try := 0; ; try++ {
		if hp, err = d.ensure(ctx, sel); err != nil {
			return nil, err
		}
		out, err = d.call(ctx, hp, "exec", body, time.Duration(timeout*float64(time.Second))+15*time.Second)
		if !errors.Is(err, errHelperGone) {
			break
		}
		if try == 1 {
			return nil, errf(409, "the desktop helper in session %d exited while starting", hp.session)
		}
	}
	if err != nil {
		return nil, err
	}
	var m map[string]json.RawMessage
	if json.Unmarshal(out, &m) != nil {
		return nil, errf(500, "the desktop helper sent a bad answer")
	}
	var local string
	if raw, ok := m["handle"]; ok && json.Unmarshal(raw, &local) == nil {
		m["handle"], _ = json.Marshal(fullHandle(hp, local))
		d.mu.Lock()
		hp.handles[local] = true
		d.mu.Unlock()
		out, _ = json.Marshal(m)
	}
	return out, nil
}

func (d *desktopService) snapshot() []*deskHelper {
	d.mu.Lock()
	defer d.mu.Unlock()
	var hs []*deskHelper
	for _, hp := range d.helpers {
		hs = append(hs, hp)
	}
	slices.SortFunc(hs, func(a, b *deskHelper) int { return int(a.session) - int(b.session) })
	return hs
}

func (d *desktopService) List(ctx context.Context) (any, error) {
	sessions, err := listSessions()
	if err != nil {
		return nil, err
	}
	res := desktopList{Sessions: []sessionInfo{}}
	for _, s := range sessions {
		info := sessionInfo{ID: s.id, User: s.user, State: s.state, Programs: []programInfo{}}
		d.mu.Lock()
		hp := d.helpers[s.id]
		d.mu.Unlock()
		if hp != nil {
			info.Helper = true
			var hl helperList
			if out, err := d.call(ctx, hp, "desktop", nil, 10*time.Second); err == nil && json.Unmarshal(out, &hl) == nil {
				for _, p := range hl.Programs {
					p.Handle = fullHandle(hp, p.Handle)
					info.Programs = append(info.Programs, p)
				}
			} else if err != nil && !errors.Is(err, errHelperGone) {
				d.a.log.Warn("a desktop helper did not list its programs", "session", s.id, "error", err.Error())
			}
		}
		res.Sessions = append(res.Sessions, info)
	}
	return res, nil
}

func (d *desktopService) Close(ctx context.Context, req closeRequest) (any, error) {
	grace, _ := req.grace() // checked by parseClose
	res := closeResult{Programs: []closedProgram{}}
	if req.Handle == nil {
		// Every helper at once, so that the time is one grace period, not one per session.
		hs := d.snapshot()
		type part struct {
			programs []closedProgram
			err      error
		}
		parts := make([]part, len(hs))
		var wg sync.WaitGroup
		for i, hp := range hs {
			wg.Go(func() {
				ps, err := d.closeOn(ctx, hp, closeRequest{GraceS: &grace}, grace)
				parts[i] = part{ps, err}
			})
		}
		wg.Wait()
		seen := map[string]bool{} // a helper that was ended reports the others' programs too
		for i, p := range parts {
			if p.err != nil {
				if !errors.Is(p.err, errHelperGone) {
					res.Errors = append(res.Errors, fmt.Sprintf("session %d: %v", hs[i].session, p.err))
				}
				continue
			}
			for _, c := range p.programs {
				if !seen[c.Handle] {
					seen[c.Handle] = true
					res.Programs = append(res.Programs, c)
				}
			}
		}
		return res, nil
	}
	session, tag, local, ok := splitHandle(*req.Handle)
	d.mu.Lock()
	hp := d.helpers[session]
	d.mu.Unlock()
	if !ok || hp == nil || hp.tag != tag {
		return nil, errf(404, "no such program: %s", *req.Handle)
	}
	ps, err := d.closeOn(ctx, hp, closeRequest{Handle: &local, GraceS: &grace}, grace)
	if errors.Is(err, errHelperGone) {
		return nil, errf(404, "no such program: %s (its helper has exited)", *req.Handle)
	}
	if err != nil {
		return nil, err
	}
	res.Programs = ps
	return res, nil
}

// closeOn asks one helper to close programs. A helper that does not answer is
// ended with its task, which ends the helpers of every session: then every
// program the service knows of is reported as killed.
func (d *desktopService) closeOn(ctx context.Context, hp *deskHelper, req closeRequest, grace float64) ([]closedProgram, error) {
	body, _ := json.Marshal(req)
	out, err := d.call(ctx, hp, "close", body, time.Duration(grace*float64(time.Second))+10*time.Second)
	var cr closeResult
	if err == nil && json.Unmarshal(out, &cr) != nil {
		err = errf(500, "the desktop helper sent a bad answer")
	}
	if err != nil {
		var oe *opError
		if ctx.Err() != nil || errors.Is(err, errHelperGone) || (errors.As(err, &oe) && oe.status != 500) {
			// The host went away, or a plain refusal such as 404: the helper is fine.
			return nil, err
		}
		d.a.log.Warn("a desktop helper did not answer close; ending the task", "session", hp.session, "error", err.Error())
		endHelperTask()
		return d.forgetAll(), nil
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	if req.Handle == nil {
		hp.exiting = true // it exits once it has answered
	}
	for i := range cr.Programs {
		delete(hp.handles, cr.Programs[i].Handle)
		cr.Programs[i].Handle = fullHandle(hp, cr.Programs[i].Handle)
	}
	return cr.Programs, nil
}

// forgetAll drops every helper after their task was ended, and reports their
// programs as killed.
func (d *desktopService) forgetAll() []closedProgram {
	d.mu.Lock()
	defer d.mu.Unlock()
	killed := []closedProgram{}
	for _, hp := range d.helpers {
		for local := range hp.handles {
			killed = append(killed, closedProgram{Handle: fullHandle(hp, local), How: "killed", Windows: []string{}})
		}
		hp.handles = map[string]bool{}
		hp.exiting = true
		d.forget(hp)
	}
	return killed
}
