package main

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

// A timeout must also kill a background child of the command.
func TestTimeoutKillsJob(t *testing.T) {
	a, _ := testAgent(t)
	file := filepath.Join(t.TempDir(), "alive.txt")
	script := filepath.Join(t.TempDir(), "child.cmd")
	os.WriteFile(script, []byte("@ping -n 4 127.0.0.1 >nul\r\n@echo x > \""+file+"\"\r\n"), 0o644)
	r := mustExec(t, startStream(t, a).call, execJSON(`start "" /b cmd /c "`+script+`" & ping -n 60 127.0.0.1 >nul`, 1))
	if !r.TimedOut {
		t.Fatalf("%+v", r)
	}
	time.Sleep(5 * time.Second)
	if _, err := os.Stat(file); err == nil {
		t.Fatal("the background child survived the timeout")
	}
}

// The same child finishes when nothing times out, so the test above is not
// passing for another reason.
func TestBackgroundChildSurvivesSuccess(t *testing.T) {
	a, _ := testAgent(t)
	file := filepath.Join(t.TempDir(), "alive.txt")
	script := filepath.Join(t.TempDir(), "child.cmd")
	os.WriteFile(script, []byte("@ping -n 4 127.0.0.1 >nul\r\n@echo x > \""+file+"\"\r\n"), 0o644)
	mustExec(t, startStream(t, a).call, execJSON(`start "" /b cmd /c "`+script+`" & echo done`, 20))
	time.Sleep(6 * time.Second)
	if _, err := os.Stat(file); err != nil {
		t.Fatal("the background child did not finish")
	}
}

func TestCmdScript(t *testing.T) {
	a, _ := testAgent(t)
	r := mustExec(t, startStream(t, a).call, execJSON("@echo off\r\nset X=a b\r\necho \"%X%\" & exit /b 4", 20, "interpreter", "cmd"))
	if *r.ExitCode != 4 || r.Stdout != "\"a b\" \r\n" {
		t.Fatalf("%+v", r)
	}
}
