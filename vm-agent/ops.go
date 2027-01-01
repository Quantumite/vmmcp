package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"syscall"
	"time"
)

// version is what health and "vm-agent version" report. A release build sets it from the tag:
// -ldflags "-X main.version=..." (see build.sh).
var version = "0.2.0"

const (
	maxJSONBody  = 4 << 20
	execIDEnvVar = "VM_AGENT_EXEC_ID"
)

// opError is a failure with the status number both encodings report.
type opError struct {
	status int
	msg    string
}

func (e *opError) Error() string { return e.msg }

func errf(status int, format string, a ...any) error {
	return &opError{status, fmt.Sprintf(format, a...)}
}

func errStatus(err error) int {
	var oe *opError
	switch {
	case errors.As(err, &oe):
		return oe.status
	case errors.Is(err, fs.ErrNotExist):
		return 404
	case errors.Is(err, fs.ErrPermission):
		return 403
	}
	return 500
}

func errBody(err error) []byte {
	b, _ := json.Marshal(map[string]string{"error": err.Error()})
	return b
}

// Agent holds the operations. The HTTP and stream channels are thin wrappers.
type Agent struct {
	cfg       *Config
	log       *slog.Logger
	tokenHash [32]byte
	slots     chan struct{}
	platform  Platform
	arch      Arch

	// desktop reaches the helpers in users' sessions; nil where there are none.
	desktop Desktop
	// helper is set only in the desktop helper, which takes requests from the
	// service over its pipe and has no token.
	helper helperSide
}

func newAgent(cfg *Config, log *slog.Logger) *Agent {
	return &Agent{cfg: cfg, log: log, tokenHash: sha256.Sum256([]byte(cfg.token)), slots: make(chan struct{}, cfg.MaxExecs),
		platform: hostPlatform, arch: hostArch}
}

func (a *Agent) authorized(token string) bool {
	h := sha256.Sum256([]byte(token))
	return subtle.ConstantTimeCompare(h[:], a.tokenHash[:]) == 1
}

func (a *Agent) health() []byte {
	host, _ := os.Hostname()
	h := map[string]any{
		"status": "ok", "version": version, "os": runtime.GOOS, "arch": runtime.GOARCH, "hostname": host,
		"hypervisor": a.arch.Hypervisor(),
	}
	if a.desktop != nil && a.desktop.Available() {
		h["desktop"] = true
	}
	b, _ := json.Marshal(h)
	return b
}

type execRequest struct {
	Command     string          `json:"command"`
	Cwd         *string         `json:"cwd"`
	TimeoutS    *float64        `json:"timeout_s"`
	Interpreter string          `json:"interpreter"`
	Session     json.RawMessage `json:"session"` // see parseSession
	Detach      bool            `json:"detach"`
}

type execResult struct {
	ExitCode  *int   `json:"exit_code"`
	Stdout    string `json:"stdout"`
	Stderr    string `json:"stderr"`
	TimedOut  bool   `json:"timed_out"`
	Truncated bool   `json:"truncated"`
	// OpenWindows is set on a timeout: what the command may have been waiting on.
	OpenWindows []string `json:"open_windows,omitempty"`
}

// capBuffer keeps the first max bytes and drains the rest, so a chatty command
// neither fills memory nor blocks.
type capBuffer struct {
	mu        sync.Mutex
	buf       bytes.Buffer
	max       int
	truncated bool
}

func (b *capBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	keep := min(len(p), b.max-b.buf.Len())
	b.buf.Write(p[:keep])
	b.truncated = b.truncated || keep < len(p)
	return len(p), nil
}

func (b *capBuffer) result() (string, bool) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return strings.ToValidUTF8(b.buf.String(), "\uFFFD"), b.truncated
}

// exec runs one command. Cancelling ctx (the host went away, or the agent is
// stopping) kills the command like a timeout does. The result is an
// *execResult, or the JSON a desktop helper answered.
func (a *Agent) exec(ctx context.Context, body []byte, attrs *[]any) (any, error) {
	var req execRequest
	if err := json.Unmarshal(body, &req); err != nil {
		return nil, errf(400, "bad exec JSON: %v", err)
	}
	if strings.TrimSpace(req.Command) == "" {
		return nil, errf(400, "command is empty")
	}
	if strings.ContainsRune(req.Command, 0) {
		return nil, errf(400, "command contains a NUL character")
	}
	// The command may hold secrets, so the log gets only its length and a hash.
	sum := sha256.Sum256([]byte(req.Command))
	*attrs = append(*attrs, "command_len", len(req.Command), "command_sha256", hex.EncodeToString(sum[:6]))

	timeout := a.cfg.DefaultTimeoutS
	if req.TimeoutS != nil {
		timeout = *req.TimeoutS
	}
	if timeout <= 0 || timeout > a.cfg.MaxTimeoutS {
		return nil, errf(400, "timeout_s must be above 0 and at most %g", a.cfg.MaxTimeoutS)
	}
	// In the helper every command is its own: the service already chose the session.
	if a.helper == nil {
		session, err := parseSession(req.Session)
		if err != nil {
			return nil, err
		}
		if session != sessionService {
			if a.desktop == nil || !a.desktop.Available() {
				return nil, errf(501, "this guest has no desktop helper: it is not Windows, or install.ps1 -Desktop was not run")
			}
			*attrs = append(*attrs, "session", session, "detach", req.Detach)
			release, err := a.takeSlot()
			if err != nil {
				return nil, err
			}
			defer release()
			return a.desktop.Exec(ctx, session, body, timeout)
		}
		if req.Detach {
			return nil, errf(400, "detach needs a desktop session")
		}
	}
	cwd := a.cfg.DefaultCwd
	if req.Cwd != nil && *req.Cwd != "" {
		cwd = *req.Cwd
		if !filepath.IsAbs(cwd) {
			return nil, errf(400, "cwd must be an absolute path")
		}
	}
	if !isDir(cwd) {
		return nil, errf(400, "cwd is not a folder: %s", cwd)
	}

	release, err := a.takeSlot()
	if err != nil {
		return nil, err
	}
	defer release()

	var cmd *exec.Cmd
	cleanup := func() {}
	if req.Interpreter == "" {
		cmd = a.platform.Shell(req.Command)
	} else {
		c, done, err := scriptCommand(req.Interpreter, req.Command)
		if err != nil {
			return nil, err
		}
		cmd, cleanup = c, done
	}
	id := make([]byte, 16)
	rand.Read(id)
	marker := execIDEnvVar + "=" + hex.EncodeToString(id)
	cmd.Dir, cmd.Env = cwd, append(os.Environ(), marker)
	if req.Detach { // only the helper gets here
		return a.helper.detach(cmd, cleanup, req.Command, timeout)
	}
	defer cleanup()
	stdout := &capBuffer{max: a.cfg.MaxOutputBytes}
	stderr := &capBuffer{max: a.cfg.MaxOutputBytes}
	cmd.Stdout, cmd.Stderr = stdout, stderr
	// Do not wait for ever on a background process that kept the output open.
	cmd.WaitDelay = 500 * time.Millisecond

	start := a.platform.Start
	if a.helper != nil {
		start = a.helper.start // nothing it starts may outlive the helper
	}
	tree, err := start(cmd, marker)
	if err != nil {
		return nil, errf(500, "could not start the command: %v", err)
	}
	defer tree.Close()
	done := make(chan struct{})
	go func() { _ = cmd.Wait(); close(done) }() // the exit code is read from cmd.ProcessState

	res := &execResult{}
	timer := time.NewTimer(time.Duration(timeout * float64(time.Second)))
	defer timer.Stop()
	killed := true
	select {
	case <-done:
		killed = false
	case <-timer.C:
		res.TimedOut = true
	case <-ctx.Done():
	}
	if killed {
		if res.TimedOut {
			res.OpenWindows = tree.Windows() // before the kill closes them
		}
		tree.Kill()
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			a.log.Warn("a killed command has not exited", "pid", cmd.Process.Pid)
		}
		if !res.TimedOut {
			return nil, errf(500, "the command was killed because the host disconnected or the agent is stopping")
		}
	} else {
		code := a.platform.ExitCode(cmd.ProcessState)
		res.ExitCode = &code
		*attrs = append(*attrs, "exit_code", code)
	}
	var t1, t2 bool
	res.Stdout, t1 = stdout.result()
	res.Stderr, t2 = stderr.result()
	res.Truncated = t1 || t2
	*attrs = append(*attrs, "timed_out", res.TimedOut, "truncated", res.Truncated)
	return res, nil
}

// takeSlot counts a command against max_concurrent_execs.
func (a *Agent) takeSlot() (release func(), err error) {
	select {
	case a.slots <- struct{}{}:
		return func() { <-a.slots }, nil
	default:
		return nil, errf(429, "%d commands are already running", a.cfg.MaxExecs)
	}
}

// scriptCommand writes source code to a private temporary folder and returns
// the command that runs it. cleanup deletes the folder.
func scriptCommand(interpreter, code string) (*exec.Cmd, func(), error) {
	bin, err := exec.LookPath(interpreter)
	if err != nil {
		return nil, nil, errf(400, "interpreter not found: %s", interpreter)
	}
	dir, err := os.MkdirTemp("", "vm-agent-")
	if err != nil {
		return nil, nil, err
	}
	cleanup := func() { os.RemoveAll(dir) }
	name, args := "script", []string(nil)
	switch strings.TrimSuffix(strings.ToLower(filepath.Base(bin)), ".exe") {
	case "powershell", "pwsh":
		// The BOM makes Windows PowerShell 5.1 read the file as UTF-8.
		name = "script.ps1"
		code = "\uFEFF[Console]::OutputEncoding = [Text.Encoding]::UTF8\r\n" + code + "\r\nexit $LASTEXITCODE\r\n"
		args = []string{"-NoProfile", "-NonInteractive"}
		if runtime.GOOS == "windows" {
			args = append(args, "-ExecutionPolicy", "Bypass")
		}
		args = append(args, "-File")
	case "cmd":
		name, args = "script.cmd", []string{"/d", "/c"}
	}
	file := filepath.Join(dir, name)
	if err := os.WriteFile(file, []byte(code), 0o600); err != nil {
		cleanup()
		return nil, nil, err
	}
	return exec.Command(bin, append(args, file)...), cleanup, nil
}

func checkPath(p string) error {
	if p == "" {
		return errf(400, "path is missing")
	}
	if !filepath.IsAbs(p) || strings.ContainsRune(p, 0) {
		return errf(400, "path must be absolute")
	}
	return nil
}

// syncFile flushes a file to disk. A file system that cannot do that, such as
// some shared folders, is not an error; a failed write is.
func syncFile(f *os.File) error {
	err := f.Sync()
	if errors.Is(err, errors.ErrUnsupported) || errors.Is(err, syscall.EINVAL) {
		return nil
	}
	return err
}

// syncDir makes a rename or a new name durable, where the system allows it.
// Windows does not let a folder be flushed this way.
func syncDir(dir string) {
	if d, err := os.Open(dir); err == nil {
		_ = d.Sync() // best effort
		d.Close()
	}
}

// writeFileSync is os.WriteFile that also flushes to disk.
func writeFileSync(path string, data []byte, mode fs.FileMode) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, mode)
	if err != nil {
		return err
	}
	defer f.Close()
	if _, err := f.Write(data); err != nil {
		return err
	}
	if err := syncFile(f); err != nil {
		return err
	}
	return f.Close()
}

// chmod sets the mode of an open file. Replaced in tests.
var chmod = (*os.File).Chmod

type putResult struct {
	Bytes  int64  `json:"bytes"`
	SHA256 string `json:"sha256"`
}

// put writes beside the target and renames, so an interrupted put leaves
// neither a partial file nor a damaged original. executable marks the file as a
// program for everyone who may read it, and fails if that cannot be done.
func (a *Agent) put(path string, r io.Reader, executable bool) (*putResult, error) {
	if err := checkPath(path); err != nil {
		return nil, err
	}
	if real, err := filepath.EvalSymlinks(path); err == nil {
		path = real // write through a link instead of replacing it
	}
	old, err := os.Stat(path)
	if err == nil && !old.Mode().IsRegular() {
		return nil, errf(400, "not a regular file: %s", path)
	}
	if !isDir(filepath.Dir(path)) {
		return nil, errf(404, "no such folder: %s", filepath.Dir(path))
	}
	tmp, err := os.CreateTemp(filepath.Dir(path), ".vm-agent-*.tmp")
	if err != nil {
		return nil, err
	}
	defer os.Remove(tmp.Name()) // does nothing after the rename
	defer tmp.Close()
	h := sha256.New()
	n, err := io.Copy(io.MultiWriter(tmp, h), io.LimitReader(r, a.cfg.MaxFileBytes+1))
	if err != nil {
		return nil, err
	}
	if n > a.cfg.MaxFileBytes {
		return nil, errf(413, "file is larger than %d bytes", a.cfg.MaxFileBytes)
	}
	mode := fs.FileMode(0o644)
	if old != nil {
		mode = old.Mode().Perm()
		a.platform.KeepOwner(tmp, old)
	}
	if executable {
		mode |= mode & 0o444 >> 2
	}
	// Shared folders often refuse this. The file then keeps the private mode it
	// was created with, or whatever the share imposes, so nothing is opened up.
	// Owner and mode are set on the open file, never by name: whoever owns the
	// folder can put a link to another file under the temporary name meanwhile.
	if err := chmod(tmp, mode); err != nil {
		// Some shares mark every file executable by themselves.
		if st, serr := tmp.Stat(); executable && (serr != nil || !a.platform.Executable(st)) {
			return nil, errf(403, "cannot make the file executable: %v", err)
		}
		a.log.Warn("could not set the file mode", "path", path, "error", err.Error())
	}
	// Flush before the rename: otherwise a power cut can leave an empty file
	// under the final name after the put was reported as done.
	if err := syncFile(tmp); err != nil {
		return nil, err
	}
	if err := tmp.Close(); err != nil {
		return nil, err
	}
	if err := os.Rename(tmp.Name(), path); err != nil {
		return nil, err
	}
	syncDir(filepath.Dir(path))
	return &putResult{n, hex.EncodeToString(h.Sum(nil))}, nil
}

type openFile struct {
	*io.SectionReader
	io.Closer
}

// get opens a file and returns a reader of exactly size bytes.
func (a *Agent) get(path string) (*openFile, int64, error) {
	if err := checkPath(path); err != nil {
		return nil, 0, err
	}
	st, err := os.Stat(path) // before opening: opening a FIFO would hang
	if err != nil {
		return nil, 0, err
	}
	if !st.Mode().IsRegular() {
		return nil, 0, errf(400, "not a regular file: %s", path)
	}
	if st.Size() > a.cfg.MaxFileBytes {
		return nil, 0, errf(413, "file is larger than %d bytes", a.cfg.MaxFileBytes)
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, 0, err
	}
	if st.Size() == 0 { // files in /proc claim to be empty
		defer f.Close()
		b, err := io.ReadAll(io.LimitReader(f, 1<<20))
		n := int64(len(b))
		return &openFile{io.NewSectionReader(bytes.NewReader(b), 0, n), io.NopCloser(nil)}, n, err
	}
	return &openFile{io.NewSectionReader(f, 0, st.Size()), f}, st.Size(), nil
}

// copy moves data between two paths in the VM, such as a shared folder and the
// real target.
func (a *Agent) copy(body []byte, attrs *[]any) (*putResult, error) {
	var req struct {
		Src, Dst   string
		Executable bool
	}
	if err := json.Unmarshal(body, &req); err != nil {
		return nil, errf(400, "bad copy JSON: %v", err)
	}
	*attrs = append(*attrs, "src", req.Src, "dst", req.Dst)
	f, size, err := a.get(req.Src)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	res, err := a.put(req.Dst, f, req.Executable)
	if err == nil && res.Bytes != size {
		return nil, errf(500, "%s changed while it was copied", req.Src)
	}
	return res, err
}

// logRequest writes one line for each request. Tokens and commands never reach it.
func (a *Agent) logRequest(channel, remote, op string, status int, start time.Time, attrs []any) {
	a.log.Info("request", append([]any{"channel", channel, "remote", remote, "op", op,
		"status", status, "ms", time.Since(start).Milliseconds()}, attrs...)...)
}
