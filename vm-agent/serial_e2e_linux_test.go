package main

import (
	"fmt"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"

	"golang.org/x/sys/unix"
)

// Runs a command that serves a serial port wired to a pseudo-terminal, and
// drives it as the host. VM_AGENT_PTY_LINK is a symlink to point at the
// terminal, VM_AGENT_PTY_CMD the command. It is how the Windows build's COM
// port code is tested under Wine.
func TestExternalSerial(t *testing.T) {
	link, command := os.Getenv("VM_AGENT_PTY_LINK"), os.Getenv("VM_AGENT_PTY_CMD")
	if link == "" || command == "" {
		t.Skip("VM_AGENT_PTY_LINK and VM_AGENT_PTY_CMD are not set")
	}
	m, err := os.OpenFile("/dev/ptmx", os.O_RDWR|unix.O_NOCTTY, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer m.Close()
	n, _ := unix.IoctlGetUint32(int(m.Fd()), unix.TIOCGPTN)
	unix.IoctlSetPointerInt(int(m.Fd()), unix.TIOCSPTLCK, 0)
	name := fmt.Sprintf("/dev/pts/%d", n)
	keep, err := os.OpenFile(name, os.O_RDWR|unix.O_NOCTTY, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer keep.Close()
	os.Remove(link)
	if err := os.Symlink(name, link); err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command("/bin/sh", "-c", "exec "+command)
	cmd.Stderr = os.Stderr
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	defer cmd.Process.Kill()
	time.Sleep(6 * time.Second)
	c := newStreamHost(t, m).call
	if st, b := c("health", "", testToken, nil); st != 200 {
		t.Fatalf("%d %s", st, b)
	} else {
		t.Logf("%s", b)
	}
	r := mustExec(t, c, execJSON("echo out& exit /b 7", 20))
	if *r.ExitCode != 7 || strings.TrimSpace(r.Stdout) != "out" {
		t.Fatalf("%+v", r)
	}
	data := make([]byte, 300_000)
	for i := range data {
		data[i] = byte(i * 7 >> 3)
	}
	start := time.Now()
	if st, b := c("put", `C:\serial.bin`, testToken, data); st != 200 || !strings.Contains(string(b), sha(data)) {
		t.Fatalf("%d %s", st, b)
	}
	if st, b := c("get", `C:\serial.bin`, testToken, nil); st != 200 || sha(b) != sha(data) {
		t.Fatalf("%d, %d bytes", st, len(b))
	}
	t.Logf("300 kB put and get: %v", time.Since(start))
	if st, _ := c("health", "", "wrong", nil); st != 401 {
		t.Fatal(st)
	}
}
