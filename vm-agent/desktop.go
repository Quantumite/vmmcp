package main

import (
	"bytes"
	"context"
	"encoding/json"
	"os/exec"
)

// The desktop helper from protocol/PROTOCOL.md: a copy of the agent in a
// signed-in user's session, which runs what the service passes it. Only
// Windows has one (desktop_windows.go, helper_windows.go).

const (
	sessionService = 0  // the agent's own account
	sessionDesktop = -1 // the session of the one signed-in user
)

// parseSession reads exec's "session": absent or "service", "desktop", or a
// Windows session id.
func parseSession(raw json.RawMessage) (int, error) {
	raw = bytes.TrimSpace(raw)
	if len(raw) == 0 || string(raw) == "null" {
		return sessionService, nil
	}
	var name string
	if json.Unmarshal(raw, &name) == nil {
		switch name {
		case "service":
			return sessionService, nil
		case "desktop":
			return sessionDesktop, nil
		}
		return 0, errf(400, `session must be "service", "desktop" or a session id`)
	}
	var id int
	if err := json.Unmarshal(raw, &id); err != nil || id < 0 {
		return 0, errf(400, `session must be "service", "desktop" or a session id`)
	}
	if id == 0 {
		return 0, errf(400, "session 0 is the service's own: leave session out")
	}
	return id, nil
}

// Desktop reaches the helpers, on the service's side.
type Desktop interface {
	// Available reports whether the helper is installed and the pipe is ours.
	Available() bool
	// Exec passes an exec request to the helper of a session (an id, or
	// sessionDesktop) and returns its answer.
	Exec(ctx context.Context, session int, body []byte, timeout float64) (json.RawMessage, error)
	// List answers the desktop operation.
	List(ctx context.Context) (any, error)
	// Close answers the close operation.
	Close(ctx context.Context, req closeRequest) (any, error)
}

// helperSide is what the helper adds to the operations, on the user's side.
type helperSide interface {
	// start starts a command in a job that ends with the helper.
	start(cmd *exec.Cmd, marker string) (ProcTree, error)
	// detach starts a program that stays open; cleanup runs when it has ended.
	detach(cmd *exec.Cmd, cleanup func(), command string, timeout float64) (any, error)
	list() any
	close(req closeRequest) (any, error)
	// activity is called when a request starts and when it has been answered.
	activity(busy bool)
}

type closeRequest struct {
	Handle *string  `json:"handle"`
	GraceS *float64 `json:"grace_s"`
}

func (r *closeRequest) grace() (float64, error) {
	g := 5.0
	if r.GraceS != nil {
		g = *r.GraceS
	}
	if g < 0 || g > 60 {
		return 0, errf(400, "grace_s must be from 0 to 60")
	}
	return g, nil
}

func parseClose(body []byte) (closeRequest, error) {
	var req closeRequest
	if len(bytes.TrimSpace(body)) > 0 {
		if err := json.Unmarshal(body, &req); err != nil {
			return req, errf(400, "bad close JSON: %v", err)
		}
	}
	_, err := req.grace()
	return req, err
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

func (a *Agent) desktopOp(ctx context.Context) (any, error) {
	if a.helper != nil {
		return a.helper.list(), nil
	}
	if a.desktop == nil || !a.desktop.Available() {
		return nil, errf(501, "this guest has no desktop helper")
	}
	return a.desktop.List(ctx)
}

func (a *Agent) closeOp(ctx context.Context, body []byte) (any, error) {
	req, err := parseClose(body)
	if err != nil {
		return nil, err
	}
	if a.helper != nil {
		return a.helper.close(req)
	}
	if a.desktop == nil || !a.desktop.Available() {
		return nil, errf(501, "this guest has no desktop helper")
	}
	return a.desktop.Close(ctx, req)
}
