package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"os/exec"
	"os/signal"
	"slices"
	"strconv"
	"sync"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

// The desktop helper: "vm-agent desktop-helper", started by the scheduled task
// in a signed-in user's session. It takes requests only from the service, over
// the pipe, and nothing it starts outlives it.

// Replaced in tests, where the pipe belongs to the test's own account and session.
var (
	// The service runs as LocalService, or as LocalSystem after install.ps1 -FullControl.
	serviceOwners         = []string{"S-1-5-19", "S-1-5-18"}
	serviceSession uint32 = 0
	// servicePID is the process id of the running vm-agent service. Other services share its
	// account, so only this tells the agent's pipe from one that another service made.
	servicePID = runningServicePID
)

var (
	getNamedPipeServerProcessID = kernel32.NewProc("GetNamedPipeServerProcessId")
	freeConsole                 = kernel32.NewProc("FreeConsole")
	getConsoleWindow            = kernel32.NewProc("GetConsoleWindow")
	showWindow                  = windows.NewLazySystemDLL("user32.dll").NewProc("ShowWindow")
)

// runningServicePID asks the service manager, which lets any signed-in user read
// a service's status, for the agent's process id.
func runningServicePID() (uint32, error) {
	m, err := windows.OpenSCManager(nil, nil, windows.SC_MANAGER_CONNECT)
	if err != nil {
		return 0, err
	}
	defer windows.CloseServiceHandle(m)
	name, _ := windows.UTF16PtrFromString(serviceName)
	s, err := windows.OpenService(m, name, windows.SERVICE_QUERY_STATUS)
	if err != nil {
		return 0, err
	}
	defer windows.CloseServiceHandle(s)
	var st windows.SERVICE_STATUS_PROCESS
	var n uint32
	if err := windows.QueryServiceStatusEx(s, windows.SC_STATUS_PROCESS_INFO, (*byte)(unsafe.Pointer(&st)),
		uint32(unsafe.Sizeof(st)), &n); err != nil {
		return 0, err
	}
	if st.CurrentState != windows.SERVICE_RUNNING || st.ProcessId == 0 {
		return 0, errors.New("the service is not running")
	}
	return st.ProcessId, nil
}

// hideConsole drops the console window that Windows makes for a console program
// started in a user's session. Nothing reads it, and closing it would end the
// helper and every program it started.
func hideConsole() {
	if w, _, _ := getConsoleWindow.Call(); w != 0 {
		_, _, _ = showWindow.Call(w, 0) // SW_HIDE
	}
	_, _, _ = freeConsole.Call()
}

func runDesktopHelper() error {
	hideConsole()
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt)
	defer stop()
	return runHelper(ctx, desktopPipe, slog.New(slog.DiscardHandler))
}

type desktopHelper struct {
	a    *Agent
	pipe string
	log  *slog.Logger
	ctx  context.Context
	quit context.CancelFunc
	wg   sync.WaitGroup

	mu        sync.Mutex
	conns     int
	busy      int
	maxConns  int
	dialing   bool
	last      time.Time
	idle      time.Duration
	exitAfter bool
	programs  map[string]*program
	next      int
}

// program is a detached command and its job.
type program struct {
	handle, command string
	cmd             *exec.Cmd
	tree            *procTree
	done            chan struct{} // closed when the first process has exited
	cleanup         func()
}

// runHelper serves the service until it is told to stop, has been idle for
// idle_s, or the service has gone.
func runHelper(ctx context.Context, pipe string, log *slog.Logger) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	h := &desktopHelper{pipe: pipe, log: log, ctx: ctx, quit: cancel, programs: map[string]*program{}, last: time.Now()}
	conn, limits, err := h.dial()
	if err != nil {
		return err
	}
	cfg := &Config{MaxTimeoutS: limits.MaxTimeoutS, MaxOutputBytes: limits.MaxOutputBytes, MaxExecs: limits.MaxExecs}
	cfg.setDefaults() // DefaultCwd: the user's profile folder
	h.a = newAgent(cfg, log)
	h.a.helper = h
	h.maxConns = cfg.MaxExecs + 1 // room for a close while every command slot runs
	h.idle = time.Duration(limits.IdleS * float64(time.Second))
	h.serve(conn)

	tick := time.NewTicker(5 * time.Second)
	defer tick.Stop()
	for done := false; !done; {
		select {
		case <-ctx.Done():
			done = true
		case <-tick.C:
			h.mu.Lock()
			idle := h.busy == 0 && h.live() == 0 && time.Since(h.last) > h.idle
			h.mu.Unlock()
			if idle {
				log.Info("idle; exiting")
				cancel()
			}
		}
	}
	h.mu.Lock()
	for _, p := range h.programs {
		p.end()
	}
	h.programs = map[string]*program{}
	h.mu.Unlock()
	h.wg.Wait()
	return nil
}

// live counts the programs still running. Call it with mu held.
func (h *desktopHelper) live() int {
	n := 0
	for _, p := range h.programs {
		if p.tree.active() > 0 {
			n++
		}
	}
	return n
}

// dial opens a connection to the service, checks that it is the service, and
// says hello.
func (h *desktopHelper) dial() (io.ReadWriteCloser, helloAnswer, error) {
	var ans helloAnswer
	name, err := windows.UTF16PtrFromString(h.pipe)
	if err != nil {
		return nil, ans, err
	}
	var pipe windows.Handle
	for try := 0; ; try++ {
		// Not GENERIC_WRITE: it includes FILE_CREATE_PIPE_INSTANCE, which the pipe does not grant users.
		pipe, err = windows.CreateFile(name, windows.FILE_GENERIC_READ|windows.FILE_WRITE_DATA|windows.FILE_WRITE_ATTRIBUTES,
			0, nil, windows.OPEN_EXISTING, windows.FILE_FLAG_OVERLAPPED, 0)
		if !errors.Is(err, windows.ERROR_PIPE_BUSY) || try == 5 {
			break
		}
		_, _, _ = waitNamedPipeW.Call(uintptr(unsafe.Pointer(name)), 2000)
	}
	if err != nil {
		return nil, ans, fmt.Errorf("cannot open %s: %w", h.pipe, err)
	}
	if err := checkServer(pipe); err != nil {
		windows.CloseHandle(pipe)
		return nil, ans, err
	}
	conn, err := newHandleConn(pipe)
	if err != nil {
		return nil, ans, err
	}
	hello, err := selfHello()
	if err != nil {
		conn.Close()
		return nil, ans, err
	}
	rest, status, body, err := helloRoundTrip(conn, hello)
	if err != nil {
		conn.Close()
		return nil, ans, err
	}
	if status != 200 {
		conn.Close()
		return nil, ans, fmt.Errorf("the service refused the helper: %s", body)
	}
	if err := json.Unmarshal(body, &ans); err != nil {
		conn.Close()
		return nil, ans, err
	}
	return &prefixConn{rest: rest, handleConn: conn}, ans, nil
}

// checkServer refuses a pipe that is not the service's: someone else could
// have made one of that name to feed the helper commands.
func checkServer(pipe windows.Handle) error {
	sd, err := windows.GetSecurityInfo(pipe, windows.SE_KERNEL_OBJECT, windows.OWNER_SECURITY_INFORMATION)
	if err != nil {
		return fmt.Errorf("cannot read the pipe's owner: %w", err)
	}
	owner, _, err := sd.Owner()
	if err != nil {
		return fmt.Errorf("cannot read the pipe's owner: %w", err)
	}
	if !slices.Contains(serviceOwners, owner.String()) {
		return fmt.Errorf("the pipe belongs to %s, not to the service", owner.String())
	}
	var session uint32
	if r, _, err := getNamedPipeServerSessionID.Call(uintptr(pipe), uintptr(unsafe.Pointer(&session))); r == 0 {
		return fmt.Errorf("cannot read the pipe server's session: %w", err)
	}
	if session != serviceSession {
		return fmt.Errorf("the pipe server runs in session %d, not the service's", session)
	}
	var pid uint32
	if r, _, err := getNamedPipeServerProcessID.Call(uintptr(pipe), uintptr(unsafe.Pointer(&pid))); r == 0 {
		return fmt.Errorf("cannot read the pipe server's process id: %w", err)
	}
	want, err := servicePID()
	if err != nil {
		return fmt.Errorf("cannot find the %s service: %w", serviceName, err)
	}
	if pid != want {
		return fmt.Errorf("the pipe server is process %d, not the %s service (%d)", pid, serviceName, want)
	}
	return nil
}

func selfHello() (helloRequest, error) {
	var hello helloRequest
	hello.PID, hello.Version = windows.GetCurrentProcessId(), version
	if err := windows.ProcessIdToSessionId(hello.PID, &hello.Session); err != nil {
		return hello, err
	}
	tu, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		return hello, err
	}
	account, domain, _, err := tu.User.Sid.LookupAccount("")
	if err != nil {
		return hello, err
	}
	hello.User = domain + `\` + account
	return hello, nil
}

// helloRoundTrip sends the hello and reads the answer. It returns any bytes
// read past the answer, which belong to the next request.
func helloRoundTrip(conn io.ReadWriteCloser, hello helloRequest) (rest []byte, status int, body []byte, err error) {
	b, _ := json.Marshal(hello)
	id := strconv.FormatInt(time.Now().UnixNano(), 16)
	zero, last := 0, false
	if _, err := conn.Write(encodeFrame(frameHeader{V: 1, ID: id, Op: "hello", Seq: &zero, More: &last}, b)); err != nil {
		return nil, 0, nil, err
	}
	timer := time.AfterFunc(10*time.Second, func() { conn.Close() })
	defer timer.Stop()
	var d decoder
	buf := make([]byte, 4096)
	for {
		n, err := conn.Read(buf)
		d.buf = append(d.buf, buf[:n]...)
		for f := d.next(); f != nil; f = d.next() {
			if f.h.ID == id && f.h.Status != 0 {
				return d.buf, f.h.Status, f.body, nil
			}
		}
		if err != nil {
			return nil, 0, nil, fmt.Errorf("no answer to the hello: %w", err)
		}
	}
}

// prefixConn returns bytes already read before reading more.
type prefixConn struct {
	rest []byte
	*handleConn
}

func (p *prefixConn) Read(b []byte) (int, error) {
	if len(p.rest) > 0 {
		n := copy(b, p.rest)
		p.rest = p.rest[n:]
		return n, nil
	}
	return p.handleConn.Read(b)
}

func (h *desktopHelper) serve(conn io.ReadWriteCloser) {
	h.mu.Lock()
	h.conns++
	h.mu.Unlock()
	h.wg.Add(1)
	go func() {
		defer h.wg.Done()
		_ = h.a.serveStream(h.ctx, "pipe", conn) // returns when the pipe closes
		h.mu.Lock()
		h.conns--
		need := h.conns-h.busy < 1
		h.mu.Unlock()
		if need && h.ctx.Err() == nil {
			h.spare()
		}
	}()
}

// spare opens another connection, so that one is always free for the next
// request. If the service cannot be reached and no connection is left, the
// service has gone, and so does the helper.
func (h *desktopHelper) spare() {
	h.mu.Lock()
	// Once it has answered a close of everything it is leaving, and the service
	// takes a new hello for a new helper.
	if h.dialing || h.exitAfter || h.conns >= h.maxConns {
		h.mu.Unlock()
		return
	}
	h.dialing = true
	h.mu.Unlock()
	conn, _, err := h.dial()
	h.mu.Lock()
	h.dialing = false
	alone := h.conns == 0
	h.mu.Unlock()
	if err != nil {
		h.log.Warn("cannot open another connection to the service", "error", err.Error())
		if alone {
			h.quit()
		}
		return
	}
	h.serve(conn)
}

func (h *desktopHelper) start(cmd *exec.Cmd, _ string) (ProcTree, error) { return startJob(cmd, true) }

func (h *desktopHelper) activity(busy bool) {
	h.mu.Lock()
	if busy {
		h.busy++
	} else {
		h.busy--
	}
	h.last = time.Now()
	need := busy && h.conns-h.busy < 1
	exit := !busy && h.exitAfter
	h.mu.Unlock()
	if need {
		go h.spare()
	}
	if exit {
		h.quit()
	}
}

// detachResult is exec's answer for a program that stays open.
type detachResult struct {
	execResult
	Handle  string   `json:"handle"`
	PID     int      `json:"pid"`
	Windows []string `json:"windows"`
}

func (h *desktopHelper) detach(cmd *exec.Cmd, cleanup func(), command string, timeout float64) (any, error) {
	cmd.Stdout, cmd.Stderr = nil, nil // NUL: nobody would read it
	tree, err := startJob(cmd, true)
	if err != nil {
		cleanup()
		return nil, errf(500, "could not start the command: %v", err)
	}
	p := &program{command: command, cmd: cmd, tree: tree, done: make(chan struct{}), cleanup: cleanup}
	go func() { _ = cmd.Wait(); close(p.done) }() // the exit code is read from cmd.ProcessState
	deadline := time.Now().Add(time.Duration(timeout * float64(time.Second)))
	var wins []string
	for {
		if wins = tree.Windows(); len(wins) > 0 || time.Now().After(deadline) {
			break
		}
		if tree.active() == 0 { // it has ended: answer as without detach
			select {
			case <-p.done:
			case <-time.After(5 * time.Second):
			}
			res := &execResult{}
			if cmd.ProcessState != nil {
				code := cmd.ProcessState.ExitCode()
				res.ExitCode = &code
			}
			p.end()
			return res, nil
		}
		time.Sleep(200 * time.Millisecond)
	}
	h.mu.Lock()
	h.next++
	p.handle = strconv.Itoa(h.next)
	h.programs[p.handle] = p
	h.mu.Unlock()
	if wins == nil {
		wins = []string{}
	}
	return &detachResult{Handle: p.handle, PID: cmd.Process.Pid, Windows: wins}, nil
}

// end kills what is left of the program and frees it.
func (p *program) end() {
	p.tree.Kill()
	p.tree.Close()
	p.cleanup()
}

func (p *program) exitCode() *int {
	select {
	case <-p.done:
		if p.cmd.ProcessState != nil {
			code := p.cmd.ProcessState.ExitCode()
			return &code
		}
	case <-time.After(2 * time.Second):
	}
	return nil
}

func (h *desktopHelper) list() any {
	h.mu.Lock()
	defer h.mu.Unlock()
	res := helperList{Programs: []programInfo{}}
	for _, p := range h.programs {
		if p.tree.active() == 0 {
			continue
		}
		wins := p.tree.Windows()
		if wins == nil {
			wins = []string{}
		}
		cmd := []rune(p.command)
		if len(cmd) > 200 {
			cmd = append(cmd[:200], []rune("...")...)
		}
		res.Programs = append(res.Programs, programInfo{Handle: p.handle, PID: p.cmd.Process.Pid, Command: string(cmd), Windows: wins})
	}
	slices.SortFunc(res.Programs, func(a, b programInfo) int {
		x, _ := strconv.Atoi(a.Handle)
		y, _ := strconv.Atoi(b.Handle)
		return x - y
	})
	return res
}

func (h *desktopHelper) close(req closeRequest) (any, error) {
	grace, err := req.grace()
	if err != nil {
		return nil, err
	}
	h.mu.Lock()
	var targets []*program
	if req.Handle == nil {
		for _, p := range h.programs {
			targets = append(targets, p)
		}
		h.programs = map[string]*program{}
		h.exitAfter = true // once this answer is sent
	} else if p := h.programs[*req.Handle]; p != nil {
		targets = []*program{p}
		delete(h.programs, *req.Handle)
	} else {
		h.mu.Unlock()
		return nil, errf(404, "no such program: %s", *req.Handle)
	}
	h.mu.Unlock()
	res := closeResult{Programs: make([]closedProgram, len(targets))}
	var wg sync.WaitGroup
	for i, p := range targets {
		wg.Go(func() { res.Programs[i] = closeProgram(p, grace) })
	}
	wg.Wait()
	return res, nil
}

// closeProgram asks the program's windows to close, and kills whatever still
// runs after grace seconds.
func closeProgram(p *program, grace float64) closedProgram {
	r := closedProgram{Handle: p.handle, How: "gone", Windows: []string{}}
	waitEmpty := func(d time.Duration) bool {
		for end := time.Now().Add(d); p.tree.active() > 0; time.Sleep(100 * time.Millisecond) {
			if time.Now().After(end) {
				return false
			}
		}
		return true
	}
	if p.tree.active() > 0 {
		r.How = "killed"
		if grace > 0 && p.tree.askToClose() > 0 && waitEmpty(time.Duration(grace*float64(time.Second))) {
			r.How = "exited"
		}
		if r.How == "killed" {
			if w := p.tree.Windows(); w != nil {
				r.Windows = w
			}
			p.tree.Kill()
			waitEmpty(5 * time.Second)
		}
	}
	r.ExitCode = p.exitCode()
	p.tree.Close()
	p.cleanup()
	return r
}
