package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"strings"
)

const minTokenLen = 32

// Config is the agent's JSON config file. Unknown fields are refused so that a
// misspelled safety setting cannot be silently ignored.
type Config struct {
	Listen         string   `json:"listen,omitempty"`          // "IP:port"; empty turns the network channel off
	TLSCert        string   `json:"tls_cert,omitempty"`        // PEM file
	TLSKey         string   `json:"tls_key,omitempty"`         // PEM file
	AllowPlaintext bool     `json:"allow_plaintext,omitempty"` // permit HTTP without TLS beyond loopback
	Serial         []string `json:"serial,omitempty"`          // e.g. "/dev/ttyS1", "COM2"
	Vsock          uint32   `json:"vsock,omitempty"`           // vsock port for the host to connect to; 0 is off
	SerialBaud     int      `json:"serial_baud,omitempty"`
	TokenFile      string   `json:"token_file,omitempty"` // or the VM_AGENT_TOKEN environment variable
	LogFile        string   `json:"log_file,omitempty"`   // empty logs to stderr
	DefaultCwd     string   `json:"default_cwd,omitempty"`

	DefaultTimeoutS float64 `json:"default_timeout_s,omitempty"`
	MaxTimeoutS     float64 `json:"max_timeout_s,omitempty"`
	MaxOutputBytes  int     `json:"max_output_bytes,omitempty"` // for each of stdout and stderr
	MaxFileBytes    int64   `json:"max_file_bytes,omitempty"`
	MaxExecs        int     `json:"max_concurrent_execs,omitempty"`

	token string
}

func (c *Config) setDefaults() {
	if c.SerialBaud == 0 {
		c.SerialBaud = 115200
	}
	if c.DefaultTimeoutS == 0 {
		c.DefaultTimeoutS = 60
	}
	if c.MaxTimeoutS == 0 {
		c.MaxTimeoutS = 3600
	}
	if c.MaxOutputBytes == 0 {
		c.MaxOutputBytes = 1 << 20
	}
	if c.MaxFileBytes == 0 {
		c.MaxFileBytes = 1 << 30
	}
	if c.MaxExecs == 0 {
		c.MaxExecs = 8
	}
	if c.DefaultCwd == "" {
		if h, err := os.UserHomeDir(); err == nil && isDir(h) {
			c.DefaultCwd = h
		} else {
			c.DefaultCwd = os.TempDir()
		}
	}
}

func loadConfig(path string) (*Config, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	var c Config
	d := json.NewDecoder(f)
	d.DisallowUnknownFields()
	if err := d.Decode(&c); err != nil {
		return nil, fmt.Errorf("%s: %w", path, err)
	}
	// Relative file names are relative to the config file.
	for _, p := range []*string{&c.TLSCert, &c.TLSKey, &c.TokenFile, &c.LogFile} {
		if *p != "" && !filepath.IsAbs(*p) {
			*p = filepath.Join(filepath.Dir(path), *p)
		}
	}
	c.token = os.Getenv("VM_AGENT_TOKEN")
	os.Unsetenv("VM_AGENT_TOKEN") // commands must not inherit it
	if c.token == "" && c.TokenFile != "" {
		if err := checkSecretFile(c.TokenFile); err != nil {
			return nil, err
		}
		b, err := os.ReadFile(c.TokenFile)
		if err != nil {
			return nil, err
		}
		c.token = strings.TrimSpace(string(b))
	}
	c.setDefaults()
	return &c, c.validate()
}

// checkSecretFile refuses a file every local user can read. Windows access is
// set by the installer and is not checked here.
func checkSecretFile(path string) error {
	st, err := os.Stat(path)
	if err != nil {
		return err
	}
	if runtime.GOOS != "windows" && st.Mode().Perm()&0o007 != 0 {
		return fmt.Errorf("%s is open to every user; run: chmod o-rwx %s", path, path)
	}
	return nil
}

func (c *Config) validate() error {
	if c.token == "" {
		return errors.New("no token: set token_file or VM_AGENT_TOKEN; the agent does not start without one")
	}
	if len(c.token) < minTokenLen {
		return fmt.Errorf("the token is shorter than %d characters", minTokenLen)
	}
	if (c.TLSCert == "") != (c.TLSKey == "") {
		return errors.New("tls_cert and tls_key must be set together")
	}
	if c.TLSKey != "" {
		if err := checkSecretFile(c.TLSKey); err != nil {
			return err
		}
	}
	if c.Listen != "" {
		host, _, err := net.SplitHostPort(c.Listen)
		if err != nil {
			return fmt.Errorf("listen: %w", err)
		}
		ip := net.ParseIP(host)
		if ip == nil {
			return fmt.Errorf("listen %q: name one IP address to bind to, for example 192.168.56.10:8765", c.Listen)
		}
		if c.TLSCert == "" && !ip.IsLoopback() && !c.AllowPlaintext {
			return errors.New("listen is not loopback and TLS is off: set tls_cert and tls_key, or allow_plaintext to accept the token crossing the network in the clear")
		}
	}
	if c.DefaultTimeoutS < 0 || c.MaxTimeoutS < c.DefaultTimeoutS || c.MaxOutputBytes < 0 || c.MaxFileBytes < 0 || c.MaxExecs < 0 {
		return errors.New("limits must be positive, and max_timeout_s at least default_timeout_s")
	}
	return nil
}

func isDir(p string) bool {
	st, err := os.Stat(p)
	return err == nil && st.IsDir()
}
