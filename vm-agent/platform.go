package main

import (
	"io"
	"io/fs"
	"os"
	"os/exec"
)

// The core (operations, HTTP, stream frames, config) is portable Go and calls
// the machine only through the two interfaces in this file. README.md says how
// to add an operating system or a CPU architecture.

// Platform is what differs between guest operating systems. Each supported one
// has a platform_GOOS.go file that defines hostPlatform.
type Platform interface {
	// Shell returns the command that runs text in the default shell.
	Shell(command string) *exec.Cmd
	// Start starts cmd so that everything it spawns can be killed later.
	// marker is an environment entry, unique to this run, that cmd carries.
	Start(cmd *exec.Cmd, marker string) (ProcTree, error)
	// ExitCode turns an exit state into the number a shell would report.
	ExitCode(*os.ProcessState) int
	// KeepOwner gives the open file f the owner of the file that it is about to replace.
	KeepOwner(f *os.File, old fs.FileInfo)
	// Executable reports whether the system would run a file with this mode.
	Executable(fs.FileInfo) bool
	// OpenSerial opens a serial port in raw 8N1 mode. Close must release a
	// Read or Write that is waiting.
	OpenSerial(name string, baud int) (io.ReadWriteCloser, error)
	// ListenVsock listens for direct connections from the hypervisor host.
	ListenVsock(port uint32) (VsockListener, error)
}

// VsockListener accepts direct host connections. Close must release a waiting
// Accept, and may be called more than once. cid says who connected.
type VsockListener interface {
	Accept() (conn io.ReadWriteCloser, cid uint32, err error)
	Close() error
}

// ProcTree is a running command with everything it started.
type ProcTree interface {
	Kill()
	// Windows describes the visible windows of the tree's processes, such as a
	// dialog that waits for an answer. nil where the system has no windows.
	Windows() []string
	Close() // frees resources and leaves running processes alone
}

// Arch is what needs instructions that Go cannot express. Nothing the agent
// depends on belongs here: every method has a portable answer in portableArch,
// so a new architecture works before anyone writes assembly for it. An
// architecture that does better embeds portableArch and overrides methods in
// arch_GOARCH.go, with its assembly in arch_GOARCH.s.
type Arch interface {
	// Hypervisor returns the name the hypervisor gives itself, or "".
	Hypervisor() string
}

// portableArch is used as is on every GOARCH but amd64, which overrides all of it for now.
type portableArch struct{} //nolint:unused // see arch_other.go

func (portableArch) Hypervisor() string { return "" } //nolint:unused // see arch_other.go
