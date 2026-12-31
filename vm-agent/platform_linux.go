package main

import (
	"bytes"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"syscall"
	"time"
)

type linuxPlatform struct{}

var hostPlatform Platform = linuxPlatform{}

func (linuxPlatform) Shell(command string) *exec.Cmd { return exec.Command("/bin/sh", "-c", command) }

// procTree finds everything a command started: its process group, its
// descendants, and any process that detached but still carries the marker
// environment variable. A process that detaches AND clears its environment
// escapes; only a cgroup or the VM's own reset stops that.
type procTree struct {
	pid    int
	marker []byte
}

func (linuxPlatform) Start(cmd *exec.Cmd, marker string) (ProcTree, error) {
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	return &procTree{cmd.Process.Pid, []byte(marker)}, nil
}

func (t *procTree) Kill() {
	// Collect before killing, while parent links are intact, and repeat in case
	// something forked in between.
	for range 20 {
		pids := t.members()
		_ = syscall.Kill(-t.pid, syscall.SIGKILL) // some may have exited already
		for _, p := range pids {
			_ = syscall.Kill(p, syscall.SIGKILL)
		}
		if len(pids) == 0 {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func (t *procTree) Close() {}

func (t *procTree) Windows() []string { return nil }

// members lists the live (not zombie) processes of the tree.
func (t *procTree) members() []int {
	stats, _ := filepath.Glob("/proc/[0-9]*/stat")
	children, live := map[int][]int{}, map[int]bool{}
	for _, s := range stats {
		pid, _ := strconv.Atoi(filepath.Base(filepath.Dir(s)))
		b, err := os.ReadFile(s)
		// The name field may hold spaces, so parse after its closing bracket.
		i := bytes.LastIndexByte(b, ')')
		if err != nil || i < 0 {
			continue
		}
		f := bytes.Fields(b[i+1:])
		if len(f) < 2 {
			continue
		}
		ppid, _ := strconv.Atoi(string(f[1]))
		children[ppid] = append(children[ppid], pid)
		live[pid] = f[0][0] != 'Z' && f[0][0] != 'X'
	}
	found := map[int]bool{t.pid: true}
	queue := []int{t.pid}
	for pid := range live {
		env, _ := os.ReadFile("/proc/" + strconv.Itoa(pid) + "/environ")
		if !found[pid] && pid != os.Getpid() && bytes.Contains(env, t.marker) {
			found[pid] = true
			queue = append(queue, pid)
		}
	}
	for len(queue) > 0 {
		for _, c := range children[queue[0]] {
			if !found[c] {
				found[c] = true
				queue = append(queue, c)
			}
		}
		queue = queue[1:]
	}
	var out []int
	for pid := range found {
		if live[pid] {
			out = append(out, pid)
		}
	}
	return out
}

func (linuxPlatform) ExitCode(s *os.ProcessState) int {
	if ws, ok := s.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
		return 128 + int(ws.Signal()) // what a shell reports
	}
	return s.ExitCode()
}

// keepOwner stops a put by root from taking over another user's file.
func (linuxPlatform) KeepOwner(path string, old fs.FileInfo) {
	if st, ok := old.Sys().(*syscall.Stat_t); ok {
		_ = os.Chown(path, int(st.Uid), int(st.Gid)) // only root can, and only root needs to
	}
}

func (linuxPlatform) Executable(st fs.FileInfo) bool { return st.Mode()&0o111 != 0 }
