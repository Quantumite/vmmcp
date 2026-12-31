package main

import (
	"bufio"
	"bytes"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"os"
	"path/filepath"
)

// oneshot answers one HTTP request from a file, for hosts that reach the VM
// through the platform's guest tools. The token is still required. A nil error
// means that the response file was written, whatever its HTTP status.
func oneshot(cfgPath, in, out string, rmIn, b64 bool) error {
	if in == "" || out == "" {
		return errors.New("oneshot needs -in and -out")
	}
	removed := !rmIn
	remove := func() {
		if !removed {
			removed = os.Remove(in) == nil
		}
	}
	defer remove() // also when the config or the request is bad
	cfg, err := loadConfig(cfgPath)
	if err != nil {
		return err
	}
	req, err := os.Open(in)
	if err != nil {
		return err
	}
	defer remove() // Windows cannot delete an open file, so this runs after Close
	defer req.Close()
	var src io.Reader = req
	// Take a small request into memory, so that the file holding the token is
	// gone before a long command starts. Only a large put stays on disk.
	if st, err := req.Stat(); err == nil && st.Size() <= 2*maxJSONBody {
		b, err := io.ReadAll(req)
		if err != nil {
			return err
		}
		req.Close()
		remove()
		src = bytes.NewReader(b)
	}
	if b64 {
		src = base64.NewDecoder(base64.StdEncoding, src)
	}

	tmp, err := os.CreateTemp(filepath.Dir(out), ".vm-agent-*.tmp") // mode 0600
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	defer tmp.Close()
	var dst io.Writer = tmp
	finish := func() error { return nil }
	if b64 {
		enc := base64.NewEncoder(base64.StdEncoding, tmp)
		dst, finish = enc, enc.Close
	}
	w := &fileResponse{w: dst, h: http.Header{"Connection": {"close"}}}

	r, err := http.ReadRequest(bufio.NewReader(src))
	if err != nil {
		b := errBody(errf(400, "cannot parse the HTTP request"))
		w.h.Set("Content-Type", "application/json")
		w.h.Set("Content-Length", fmt.Sprint(len(b)))
		w.WriteHeader(400)
		_, _ = w.Write(b)
	} else {
		r.RemoteAddr = "guest-tools"
		log := slog.New(slog.DiscardHandler)
		if cfg.LogFile != "" {
			if f, err := os.OpenFile(cfg.LogFile, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600); err == nil {
				defer f.Close()
				log = slog.New(slog.NewJSONHandler(f, nil))
			}
		}
		func() {
			defer func() {
				if recover() != nil { // the handler gave up on a file that changed
					w.err = errors.Join(w.err, errors.New("the file could not be read completely"))
				}
			}()
			newAgent(cfg, log).httpHandler().ServeHTTP(w, r)
		}()
	}
	if err := errors.Join(w.err, finish(), tmp.Close()); err != nil {
		return err
	}
	return os.Rename(tmp.Name(), out)
}

// fileResponse writes a raw HTTP/1.1 response.
type fileResponse struct {
	w     io.Writer
	h     http.Header
	wrote bool
	err   error
}

func (f *fileResponse) Header() http.Header { return f.h }

func (f *fileResponse) WriteHeader(status int) {
	if f.wrote {
		return
	}
	f.wrote = true
	_, err := fmt.Fprintf(f.w, "HTTP/1.1 %d %s\r\n", status, http.StatusText(status))
	f.err = errors.Join(err, f.h.Write(f.w))
	_, err = io.WriteString(f.w, "\r\n")
	f.err = errors.Join(f.err, err)
}

func (f *fileResponse) Write(b []byte) (int, error) {
	f.WriteHeader(200)
	n, err := f.w.Write(b)
	f.err = errors.Join(f.err, err)
	return n, err
}
