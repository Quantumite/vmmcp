package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"
)

func (a *Agent) httpHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start, op, attrs := time.Now(), r.Method+" "+r.URL.Path, []any(nil)
		status := 200
		defer func() { a.logRequest("http", r.RemoteAddr, op, status, start, attrs) }()
		reply := func(v any, err error) {
			var b []byte
			if err != nil {
				status, b = errStatus(err), errBody(err)
			} else {
				b, _ = json.Marshal(v)
			}
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Content-Length", strconv.Itoa(len(b)))
			w.WriteHeader(status)
			_, _ = w.Write(b) // the caller has gone; nobody to tell
		}

		token, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
		if !ok || !a.authorized(token) {
			op = "unauthorized"
			// The server reads what is left of a request body before it answers and
			// again before it closes, with no time limit. A caller with no token
			// could announce a body, never send it, and hold the connection for as
			// long as it liked. So: answer at once, and give the rest two seconds.
			w.Header().Set("Connection", "close")
			_ = http.NewResponseController(w).SetReadDeadline(time.Now().Add(2 * time.Second)) // oneshot has no connection
			reply(nil, errf(401, "bad token"))
			return
		}
		path := r.URL.Query().Get("path")
		switch op {
		case "GET /health":
			reply(json.RawMessage(a.health()), nil)
		case "POST /exec", "POST /files/copy":
			body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxJSONBody))
			if err != nil {
				reply(nil, errf(413, "cannot read the request body: %v", err))
				return
			}
			if op == "POST /exec" {
				res, err := a.exec(r.Context(), body, &attrs)
				reply(res, err)
			} else {
				res, err := a.copy(body, &attrs)
				reply(res, err)
			}
		case "GET /desktop":
			res, err := a.desktopOp(r.Context())
			reply(res, err)
		case "POST /desktop/close":
			body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxJSONBody))
			if err != nil {
				reply(nil, errf(413, "cannot read the request body: %v", err))
				return
			}
			res, err := a.closeOp(r.Context(), body)
			reply(res, err)
		case "PUT /files":
			attrs = append(attrs, "path", path)
			if r.ContentLength > a.cfg.MaxFileBytes {
				reply(nil, errf(413, "file is larger than %d bytes", a.cfg.MaxFileBytes))
				return
			}
			var executable bool
			if v := r.URL.Query().Get("executable"); v != "" {
				var err error
				if executable, err = strconv.ParseBool(v); err != nil {
					reply(nil, errf(400, "executable must be true or false"))
					return
				}
			}
			res, err := a.put(path, r.Body, executable)
			reply(res, err)
		case "GET /files":
			attrs = append(attrs, "path", path)
			f, size, err := a.get(path)
			if err != nil {
				reply(nil, err)
				return
			}
			defer f.Close()
			h := sha256.New()
			if _, err := io.Copy(h, f); err != nil {
				reply(nil, err)
				return
			}
			if _, err := f.Seek(0, io.SeekStart); err != nil {
				reply(nil, err)
				return
			}
			w.Header().Set("X-Content-SHA256", hex.EncodeToString(h.Sum(nil)))
			w.Header().Set("Content-Type", "application/octet-stream")
			w.Header().Set("Content-Length", strconv.FormatInt(size, 10))
			w.WriteHeader(200) // an empty file never calls Write
			// A short copy breaks the connection, so the host sees a failed pull.
			if n, err := io.Copy(w, f); err != nil || n != size {
				attrs = append(attrs, "aborted", true)
				panic(http.ErrAbortHandler)
			}
		default:
			reply(nil, errf(400, "no such operation: %s", op))
		}
	})
}
