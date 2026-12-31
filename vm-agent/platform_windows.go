package main

import (
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"

	"golang.org/x/sys/windows"
)

var ntResumeProcess = windows.NewLazySystemDLL("ntdll.dll").NewProc("NtResumeProcess")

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

func (windowsPlatform) Start(cmd *exec.Cmd, _ string) (ProcTree, error) {
	job, err := windows.CreateJobObject(nil, nil)
	if err != nil {
		return nil, err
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
	fail := func(err error) (ProcTree, error) {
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

func (windowsPlatform) ExitCode(s *os.ProcessState) int { return s.ExitCode() }

func (windowsPlatform) KeepOwner(string, fs.FileInfo) {}

// Windows decides by the file name, not by a mode.
func (windowsPlatform) Executable(fs.FileInfo) bool { return true }
