// vm-agent runs inside a virtual machine and lets an authenticated host run
// commands and move files, over the network or a serial port. See README.md.
package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"errors"
	"flag"
	"fmt"
	"io"
	"log/slog"
	"math"
	"math/big"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"sync"
	"time"
)

const usage = `vm-agent: run commands and move files on this machine for an authenticated host

  vm-agent init  -dir DIR [-listen IP:PORT] [-serial PORT[,PORT]] [-vsock PORT]
                [-tls-names NAME[,NAME]] [-no-tls]
                 create config.json, a random token and a TLS certificate
  vm-agent check -config FILE    check the config and exit
  vm-agent run   -config FILE    run the agent
  vm-agent oneshot -in REQ -out RESP [-rm-in] [-b64]
                 answer one HTTP request held in a file, for guest tools
  vm-agent desktop-helper
                 Windows: run programs on a signed-in user's desktop for the service;
                 started by the task that install.ps1 -Desktop registers
  vm-agent version

-config defaults to /etc/vm-agent/config.json, or %ProgramData%\vm-agent\config.json.
`

func main() {
	if len(os.Args) < 2 {
		fmt.Fprint(os.Stderr, usage)
		os.Exit(2)
	}
	fl := flag.NewFlagSet(os.Args[1], flag.ExitOnError)
	var err error
	switch os.Args[1] {
	case "init":
		dir := fl.String("dir", "", "folder for the new files")
		listen := fl.String("listen", "", "IP:port for the network channel")
		serial := fl.String("serial", "", "serial ports, separated by commas")
		vsock := fl.Uint("vsock", 0, "vsock port for direct connections from the host, such as 8765")
		tlsNames := fl.String("tls-names", "", "more addresses or names that the host reaches this machine by, separated by commas")
		noTLS := fl.Bool("no-tls", false, "plain HTTP: the token crosses the network in the clear")
		_ = fl.Parse(os.Args[2:]) // ExitOnError: it exits instead of returning an error
		if *vsock > math.MaxUint32 {
			err = fmt.Errorf("-vsock %d is not a port number", *vsock)
			break
		}
		err = initConfig(*dir, *listen, *serial, *tlsNames, uint32(*vsock), *noTLS)
	case "oneshot":
		path := fl.String("config", defaultConfig(), "config file")
		in := fl.String("in", "", "file with one raw HTTP request")
		out := fl.String("out", "", "file for the raw HTTP response")
		rmIn := fl.Bool("rm-in", false, "delete the request file once read; it holds the token")
		b64 := fl.Bool("b64", false, "both files are base64")
		_ = fl.Parse(os.Args[2:]) // ExitOnError: it exits instead of returning an error
		err = oneshot(*path, *in, *out, *rmIn, *b64)
	case "check", "run":
		path := fl.String("config", defaultConfig(), "config file")
		_ = fl.Parse(os.Args[2:]) // ExitOnError: it exits instead of returning an error
		var cfg *Config
		if cfg, err = loadConfig(*path); err != nil {
			break
		}
		if os.Args[1] == "check" {
			fmt.Println("config is good")
			return
		}
		err = runService(func(ctx context.Context) error { return run(ctx, cfg) })
	case "desktop-helper":
		err = runDesktopHelper()
	case "version":
		fmt.Println("vm-agent", version)
	default:
		fmt.Fprint(os.Stderr, usage)
		os.Exit(2)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "vm-agent:", err)
		os.Exit(1)
	}
}

func defaultConfig() string {
	if runtime.GOOS == "windows" {
		return filepath.Join(os.Getenv("ProgramData"), "vm-agent", "config.json")
	}
	return "/etc/vm-agent/config.json"
}

// run serves every configured channel until ctx ends.
func run(ctx context.Context, cfg *Config) error {
	if cfg.Listen == "" && len(cfg.Serial) == 0 && cfg.Vsock == 0 {
		return errors.New("no channel: set listen, serial or vsock (guest tools use oneshot and need no running agent)")
	}
	out := os.Stderr
	if cfg.LogFile != "" {
		if st, err := os.Stat(cfg.LogFile); err == nil && st.Size() > 10<<20 {
			_ = os.Rename(cfg.LogFile, cfg.LogFile+".old") // best effort; checked at each start only
		}
		f, err := os.OpenFile(cfg.LogFile, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
		if err != nil {
			return err
		}
		defer f.Close()
		out = f
	}
	level := slog.LevelInfo
	if os.Getenv("VM_AGENT_DEBUG") != "" {
		level = slog.LevelDebug
	}
	log := slog.New(slog.NewJSONHandler(out, &slog.HandlerOptions{Level: level}))
	a := newAgent(cfg, log)
	ctx, cancel := context.WithCancel(ctx)
	var wg sync.WaitGroup
	defer wg.Wait()
	defer cancel()

	a.desktop = startDesktop(ctx, a, &wg)
	failed := make(chan error, 1)
	if cfg.Listen != "" {
		srv := &http.Server{
			Handler: a.httpHandler(), ReadHeaderTimeout: 10 * time.Second, IdleTimeout: 2 * time.Minute,
			MaxHeaderBytes: 64 << 10, BaseContext: func(net.Listener) context.Context { return ctx },
			ErrorLog: slog.NewLogLogger(log.Handler(), slog.LevelWarn),
		}
		ln, err := net.Listen("tcp", cfg.Listen)
		if err != nil {
			log.Error("cannot listen", "error", err.Error())
			return err
		}
		if cfg.TLSCert != "" {
			cert, err := tls.LoadX509KeyPair(cfg.TLSCert, cfg.TLSKey)
			if err != nil {
				ln.Close()
				return err
			}
			ln = tls.NewListener(ln, &tls.Config{Certificates: []tls.Certificate{cert}, MinVersion: tls.VersionTLS12})
		} else {
			log.Warn("TLS is off: the token is readable on this network path")
		}
		log.Info("listening", "address", ln.Addr().String(), "tls", cfg.TLSCert != "")
		wg.Add(1)
		go func() {
			defer wg.Done()
			if err := srv.Serve(ln); !errors.Is(err, http.ErrServerClosed) {
				failed <- err
			}
		}()
		defer func() {
			cancel() // kills running commands, so Shutdown is quick
			sctx, done := context.WithTimeout(context.Background(), 5*time.Second)
			defer done()
			if srv.Shutdown(sctx) != nil {
				srv.Close()
			}
		}()
	}
	for _, name := range cfg.Serial {
		wg.Add(1)
		go func() {
			defer wg.Done()
			a.serveSerial(ctx, name)
		}()
	}
	if cfg.Vsock != 0 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			a.serveVsock(ctx, cfg.Vsock)
		}()
	}
	select {
	case <-ctx.Done():
		log.Info("stopping")
		return nil
	case err := <-failed:
		return err
	}
}

// openPort opens a serial port. "unix:/path" instead waits for one client on a
// Unix socket, which is for testing a host without a VM.
func (a *Agent) openPort(ctx context.Context, name string) (io.ReadWriteCloser, error) {
	path, ok := strings.CutPrefix(name, "unix:")
	if !ok {
		return a.platform.OpenSerial(name, a.cfg.SerialBaud)
	}
	ln, err := net.Listen("unix", path)
	if err != nil {
		return nil, err
	}
	defer ln.Close() // also removes the socket file
	if err := os.Chmod(path, 0o600); err != nil {
		return nil, err
	}
	defer context.AfterFunc(ctx, func() { ln.Close() })()
	return ln.Accept()
}

// serveSerial keeps one port open, reopening it when the host end goes away.
func (a *Agent) serveSerial(ctx context.Context, name string) {
	last := ""
	for ctx.Err() == nil {
		port, err := a.openPort(ctx, name)
		if err == nil {
			if last != "open" {
				a.log.Info("serial port open", "port", name)
				last = "open"
			}
			err = a.serveStream(ctx, name, port)
			a.log.Debug("serial port closed", "port", name, "reason", fmt.Sprint(err))
		} else if ctx.Err() == nil && last != err.Error() { // log a lasting problem once
			last = err.Error()
			a.log.Error("cannot open the serial port, will keep trying", "error", last)
		}
		select {
		case <-ctx.Done():
		case <-time.After(500 * time.Millisecond):
		}
	}
}

func initConfig(dir, listen, serial, tlsNames string, vsock uint32, noTLS bool) error {
	if dir == "" {
		return errors.New("init needs -dir")
	}
	if tlsNames != "" && (listen == "" || noTLS) {
		return errors.New("-tls-names needs -listen, and no -no-tls: only the network channel has a certificate")
	}
	dir, err := filepath.Abs(dir)
	if err != nil {
		return err
	}
	cfgPath := filepath.Join(dir, "config.json")
	if _, err := os.Stat(cfgPath); err == nil {
		return fmt.Errorf("%s already exists; it was not changed", cfgPath)
	}
	if err := os.MkdirAll(dir, 0o750); err != nil {
		return err
	}
	cfg := Config{Listen: listen, Vsock: vsock, TokenFile: "token"}
	if runtime.GOOS == "windows" { // a Windows service has no console to log to
		cfg.LogFile = filepath.Join("logs", "vm-agent.log")
		if err := os.MkdirAll(filepath.Join(dir, "logs"), 0o750); err != nil {
			return err
		}
	}
	if serial != "" {
		cfg.Serial = strings.Split(serial, ",")
	}
	raw := make([]byte, 32)
	rand.Read(raw)
	cfg.token = hex.EncodeToString(raw)
	if listen != "" && noTLS {
		cfg.AllowPlaintext = true
	} else if listen != "" {
		host, _, err := net.SplitHostPort(listen)
		if err != nil {
			return err
		}
		names := []string{host}
		if tlsNames != "" {
			names = append(names, strings.Split(tlsNames, ",")...)
		}
		cert, key, err := selfSigned(names, time.Now())
		if err != nil {
			return err
		}
		if err := writeFileSync(filepath.Join(dir, "cert.pem"), cert, 0o644); err != nil {
			return err
		}
		if err := writeFileSync(filepath.Join(dir, "key.pem"), key, 0o600); err != nil {
			return err
		}
		cfg.TLSCert, cfg.TLSKey = "cert.pem", "key.pem"
	}
	if err := writeFileSync(filepath.Join(dir, "token"), []byte(cfg.token+"\n"), 0o600); err != nil {
		return err
	}
	b, _ := json.MarshalIndent(cfg, "", "  ")
	if err := writeFileSync(cfgPath, append(b, '\n'), 0o640); err != nil {
		return err
	}
	syncDir(dir)
	fmt.Println("created", cfgPath)
	fmt.Println("token for the host is in", filepath.Join(dir, "token"))
	if cfg.TLSCert != "" {
		fmt.Println("certificate for the host to trust is", filepath.Join(dir, "cert.pem"))
	}
	return nil
}

var hostName = regexp.MustCompile(`^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$`)

// notAfter is the last day of a certificate made now: in five years. A clock from before this code was
// written is wrong, since devices without a battery start in 1970 or at the date of their firmware.
// Nobody can tell how far off it is, so that certificate lasts long enough for any real date.
func notAfter(now time.Time) time.Time {
	if written := time.Date(2027, 1, 1, 0, 0, 0, 0, time.UTC); now.Before(written) {
		return written.AddDate(20, 0, 0)
	}
	return now.AddDate(5, 0, 0)
}

// selfSigned makes a certificate the host can trust directly as its CA file. names holds the
// addresses and host names that it is valid for, the one that the agent listens on first.
func selfSigned(names []string, now time.Time) (certPEM, keyPEM []byte, err error) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, nil, err
	}
	serial, err := rand.Int(rand.Reader, new(big.Int).Lsh(big.NewInt(1), 120))
	if err != nil {
		return nil, nil, err
	}
	name, _ := os.Hostname()
	t := &x509.Certificate{
		SerialNumber: serial, Subject: pkix.Name{CommonName: "vm-agent " + name},
		NotBefore: now.Add(-24 * time.Hour), NotAfter: notAfter(now),
		KeyUsage:    x509.KeyUsageDigitalSignature | x509.KeyUsageCertSign,
		ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
		IsCA:        true, BasicConstraintsValid: true, DNSNames: []string{"vm-agent"},
	}
	for i, n := range names {
		if a := net.ParseIP(n); a != nil {
			t.IPAddresses = append(t.IPAddresses, a)
		} else if i > 0 {
			if !hostName.MatchString(n) {
				return nil, nil, fmt.Errorf("-tls-names: %q is not an address or a host name", n)
			}
			t.DNSNames = append(t.DNSNames, n)
		}
	}
	der, err := x509.CreateCertificate(rand.Reader, t, t, &key.PublicKey, key)
	if err != nil {
		return nil, nil, err
	}
	kb, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		return nil, nil, err
	}
	return pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}),
		pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: kb}), nil
}
