package main

import (
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"unsafe"

	"golang.org/x/sys/windows"
)

var (
	ntResumeProcess     = windows.NewLazySystemDLL("ntdll.dll").NewProc("NtResumeProcess")
	sendMessageTimeoutW = windows.NewLazySystemDLL("user32.dll").NewProc("SendMessageTimeoutW")
	isProcessInJob      = windows.NewLazySystemDLL("kernel32.dll").NewProc("IsProcessInJob")
	getWindowLongW      = windows.NewLazySystemDLL("user32.dll").NewProc("GetWindowLongW")
	postMessageW        = windows.NewLazySystemDLL("user32.dll").NewProc("PostMessageW")
)

type windowsPlatform struct{}

var hostPlatform Platform = windowsPlatform{}

func (windowsPlatform) Shell(command string) *exec.Cmd {
	sys, err := windows.GetSystemDirectory()
	if err != nil {
		sys = `C:\Windows\System32`
	}
	cmd := exec.Command(filepath.Join(sys, "cmd.exe"))
	// cmd.exe has its own quoting rules: with /s it strips exactly the outer
	// quotes and runs the rest unchanged, so Go must not escape it.
	cmd.SysProcAttr = &syscall.SysProcAttr{CmdLine: `cmd.exe /d /s /c "` + command + `"`}
	return cmd
}

// procTree is a job object: every process the command starts belongs to it.
type procTree struct{ job windows.Handle }

func (windowsPlatform) Start(cmd *exec.Cmd, _ string) (ProcTree, error) { return startJob(cmd, false) }

// startJob starts cmd in a new job. With killOnClose, closing the job's last
// handle (Close, or the end of this process) ends every process in it.
func startJob(cmd *exec.Cmd, killOnClose bool) (*procTree, error) {
	job, err := windows.CreateJobObject(nil, nil)
	if err != nil {
		return nil, err
	}
	if killOnClose {
		var info windows.JOBOBJECT_EXTENDED_LIMIT_INFORMATION
		info.BasicLimitInformation.LimitFlags = windows.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
		if _, err := windows.SetInformationJobObject(job, windows.JobObjectExtendedLimitInformation,
			uintptr(unsafe.Pointer(&info)), uint32(unsafe.Sizeof(info))); err != nil {
			windows.CloseHandle(job)
			return nil, err
		}
	}
	if cmd.SysProcAttr == nil {
		cmd.SysProcAttr = &syscall.SysProcAttr{}
	}
	// Start suspended, so that nothing is spawned before the job owns it.
	cmd.SysProcAttr.CreationFlags = windows.CREATE_SUSPENDED | windows.CREATE_NO_WINDOW
	if err := cmd.Start(); err != nil {
		windows.CloseHandle(job)
		return nil, err
	}
	fail := func(err error) (*procTree, error) {
		_ = cmd.Process.Kill()
		go func() { _ = cmd.Wait() }()
		windows.CloseHandle(job)
		return nil, err
	}
	h, err := windows.OpenProcess(windows.PROCESS_SET_QUOTA|windows.PROCESS_TERMINATE|windows.PROCESS_SUSPEND_RESUME,
		false, uint32(cmd.Process.Pid)) //nolint:gosec // Windows process IDs are 32-bit
	if err != nil {
		return fail(err)
	}
	defer windows.CloseHandle(h)
	if err := windows.AssignProcessToJobObject(job, h); err != nil {
		return fail(err)
	}
	if st, _, _ := ntResumeProcess.Call(uintptr(h)); st != 0 {
		return fail(windows.NTStatus(st)) //nolint:gosec // an NTSTATUS is 32-bit
	}
	return &procTree{job}, nil
}

func (t *procTree) Kill()  { _ = windows.TerminateJobObject(t.job, 1) } // it may have ended already
func (t *procTree) Close() { windows.CloseHandle(t.job) }

// active counts the processes still running in the job.
func (t *procTree) active() int {
	var info struct { // JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
		times                                 [4]int64
		pageFaults, total, active, terminated uint32
	}
	const jobObjectBasicAccountingInformation = 1
	if windows.QueryInformationJobObject(t.job, jobObjectBasicAccountingInformation,
		uintptr(unsafe.Pointer(&info)), uint32(unsafe.Sizeof(info)), nil) != nil {
		return 0
	}
	return int(info.active)
}

// askToClose sends WM_CLOSE to the job's shown top-level windows, as if their
// X were clicked, and reports how many it asked.
func (t *procTree) askToClose() int {
	const wmClose = 0x0010
	asked := 0
	inJob := map[uint32]bool{}
	for _, h := range listWindows(0) {
		var pid uint32
		if _, err := windows.GetWindowThreadProcessId(h, &pid); err != nil || !shown(h) {
			continue
		}
		in, seen := inJob[pid]
		if !seen {
			in = t.member(pid) != ""
			inJob[pid] = in
		}
		if in {
			if r, _, _ := postMessageW.Call(uintptr(h), wmClose, 0, 0); r != 0 {
				asked++
			}
		}
	}
	return asked
}

// A program that shows a dialog waits until someone answers it. When the agent
// runs as a service, its desktop is invisible and nobody can, so the command
// runs until its timeout. Windows tells the caller what it was waiting on.
const (
	maxWindows    = 10
	maxWindowText = 500
)

// The callback is made once: Windows allows a process a limited number.
var (
	enumMu    sync.Mutex
	enumFound []windows.HWND
	enumCb    = windows.NewCallback(func(h windows.HWND, _ uintptr) uintptr { enumFound = append(enumFound, h); return 1 })
)

// listWindows returns the top-level windows of this desktop, or the child
// windows of parent if it is not 0.
func listWindows(parent windows.HWND) []windows.HWND {
	enumMu.Lock()
	defer enumMu.Unlock()
	enumFound = nil
	if parent == 0 {
		_ = windows.EnumWindows(enumCb, nil) // fails only if nothing was listed
	} else {
		windows.EnumChildWindows(parent, enumCb, nil)
	}
	found := enumFound
	enumFound = nil
	return found
}

// windowText asks the window for its text, giving up after 200 ms so that a
// hung program cannot stall the agent.
func windowText(h windows.HWND) string {
	const wmGetText, smtoAbortIfHung = 0x000D, 0x0002
	buf := make([]uint16, maxWindowText+1)
	var n uintptr
	r, _, _ := sendMessageTimeoutW.Call(uintptr(h), wmGetText, uintptr(len(buf)), uintptr(unsafe.Pointer(&buf[0])),
		smtoAbortIfHung, 200, uintptr(unsafe.Pointer(&n)))
	if r == 0 {
		return ""
	}
	return strings.Join(strings.Fields(windows.UTF16ToString(buf[:min(int(n), len(buf))])), " ") //nolint:gosec // n is at most len(buf)
}

// shown reports whether the window itself is shown. IsWindowVisible cannot
// tell: it also needs the desktop to be visible, and a service's never is.
func shown(h windows.HWND) bool {
	const gwlStyle, wsVisible = ^uintptr(15), 0x10000000 // GWL_STYLE is -16
	style, _, _ := getWindowLongW.Call(uintptr(h), gwlStyle)
	return style&wsVisible != 0
}

func className(h windows.HWND) string {
	var buf [64]uint16
	n, err := windows.GetClassName(h, &buf[0], int32(len(buf)))
	if err != nil {
		return ""
	}
	return windows.UTF16ToString(buf[:n])
}

func (t *procTree) Windows() []string {
	var out []string
	inJob := map[uint32]string{} // process ID to program name, "" if not in the job
	for _, h := range listWindows(0) {
		if len(out) == maxWindows {
			break
		}
		var pid uint32
		if _, err := windows.GetWindowThreadProcessId(h, &pid); err != nil || !shown(h) {
			continue
		}
		name, seen := inJob[pid]
		if !seen {
			name = t.member(pid)
			inJob[pid] = name
		}
		if name == "" {
			continue
		}
		// A task dialog draws its message in a DirectUIHWND, which only UI
		// Automation can read, so it shows here as its title and buttons.
		parts := []string{windowText(h)}
		for _, c := range listWindows(h) {
			switch className(c) {
			case "Static":
				parts = append(parts, windowText(c))
			case "Button":
				if b := strings.ReplaceAll(windowText(c), "&", ""); b != "" {
					parts = append(parts, "["+b+"]")
				}
			}
		}
		text := strings.Join(strings.Fields(strings.Join(parts, " ")), " ")
		if r := []rune(text); len(r) > maxWindowText {
			text = string(r[:maxWindowText]) + "..."
		}
		out = append(out, name+": "+text)
	}
	return out
}

// member returns the program name of pid if it belongs to the job, otherwise "".
func (t *procTree) member(pid uint32) string {
	h, err := windows.OpenProcess(windows.PROCESS_QUERY_LIMITED_INFORMATION, false, pid)
	if err != nil {
		return ""
	}
	defer windows.CloseHandle(h)
	var in int32 // a BOOL
	if r, _, _ := isProcessInJob.Call(uintptr(h), uintptr(t.job), uintptr(unsafe.Pointer(&in))); r == 0 || in == 0 {
		return ""
	}
	var buf [1024]uint16
	size := uint32(len(buf))
	if windows.QueryFullProcessImageName(h, 0, &buf[0], &size) != nil {
		return "?"
	}
	return filepath.Base(windows.UTF16ToString(buf[:size]))
}

func (windowsPlatform) ExitCode(s *os.ProcessState) int { return s.ExitCode() }

func (windowsPlatform) KeepOwner(*os.File, fs.FileInfo) {}

// Windows decides by the file name, not by a mode.
func (windowsPlatform) Executable(fs.FileInfo) bool { return true }
