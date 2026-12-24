// Command dcs-bridge is the DCS Bridge Agent (SPEC §5.9, ADR-0010, ADR-0161): it lets DCS read what a business allows
// from software on its own computer.
package main

import (
	"context"
	"crypto/x509"
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"dcs-pis.app/bridge/agent/internal/agent"
	"dcs-pis.app/bridge/agent/internal/config"
	"dcs-pis.app/bridge/agent/internal/link"
	"dcs-pis.app/bridge/agent/internal/logfile"
	"dcs-pis.app/bridge/agent/internal/machine"
	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/spool"
	"dcs-pis.app/bridge/agent/internal/vault"
	"dcs-pis.app/bridge/agent/internal/work"
	"dcs-pis.app/bridge/protocol/jsonlog"
)

// version is the release's, set by its build.
var version = "0.0.0-dev"

const (
	service   = "bridge-agent"
	logBytes  = 10 << 20
	logFiles  = 4
	codeFile  = "pairing-code"
	spoolRoom = 2 << 30 // until the relay's policy says
	codeTries = 5
)

const usage = `usage: dcs-bridge <command> [--config file]
  run      work until stopped
  version  print the version
`

func main() {
	if len(os.Args) < 2 {
		fmt.Fprint(os.Stderr, usage)
		os.Exit(2)
	}
	flags := flag.NewFlagSet("dcs-bridge", flag.ExitOnError)
	path := flags.String("config", config.DefaultPath(), "the agent's configuration file")
	_ = flags.Parse(os.Args[2:]) // ExitOnError
	var err error
	switch os.Args[1] {
	case "run":
		ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
		err = run(ctx, *path)
		stop()
	case "version":
		fmt.Println(version)
	default:
		fmt.Fprint(os.Stderr, usage)
		os.Exit(2)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "dcs-bridge:", err)
		os.Exit(1)
	}
}

func run(ctx context.Context, path string) error {
	given, err := config.Read(path)
	if err != nil {
		return err
	}
	file, err := logfile.Open(given.LogDir, logBytes, logFiles)
	if err != nil {
		return fmt.Errorf("the log cannot be written: %w", err)
	}
	defer file.Close() //nolint:errcheck // the last thing it does
	log := jsonlog.New(io.MultiWriter(file, os.Stderr), service, slog.LevelInfo)

	files, err := openVault(ctx, given.DataDir, log)
	if err != nil {
		return err
	}
	owner, err := settings.Open(files)
	if err != nil {
		return err
	}
	roots, err := trusted(given.CAFile)
	if err != nil {
		return err
	}
	relay, err := link.New(given.Relay, roots, func() string { values, _ := owner.Now(); return values.Proxy })
	if err != nil {
		return err
	}
	clock := &agent.Clock{}
	var adapters []work.Adapter // Tally's comes with P5-T5a
	offers := func(id string) (settings.Resource, bool) { values, _ := owner.Now(); return values.Find(id) }
	//nolint:contextcheck // its jobs end with Stop, after the connection has
	engine, err := work.NewEngine(spool.NewMemory(spoolRoom), adapters, offers, nil, clock.Now, log)
	if err != nil {
		return err
	}
	defer engine.Stop()
	it, err := agent.New(agent.Options{
		Relay: relay, Files: files, Settings: owner, Engine: engine, Adapters: adapters, Clock: clock,
		Host: machine.Host(), Version: version, Log: log,
	})
	if err != nil {
		return err
	}
	log.InfoContext(ctx, "started", slog.String("version", version), slog.String("relay", given.Relay))
	go pairOnce(ctx, it, filepath.Join(given.DataDir, codeFile), log)
	it.Run(ctx)
	log.InfoContext(context.WithoutCancel(ctx), "stopped")
	return nil
}

func openVault(ctx context.Context, dir string, log *slog.Logger) (*vault.Vault, error) {
	files, err := vault.Open(dir)
	if !errors.Is(err, vault.ErrNotOurs) {
		return files, err
	}
	aside, err := vault.SetAside(dir, time.Now())
	if err != nil {
		return nil, err
	}
	log.WarnContext(ctx, "the vault was made on another machine or for another account: this machine must be paired again",
		slog.String("set_aside", aside))
	return vault.Open(dir)
}

// trusted is who may sign the relay's certificate: the public CAs this system knows, or a development stack's own.
func trusted(path string) (*x509.CertPool, error) {
	if path == "" {
		return nil, nil //nolint:nilnil // the system's
	}
	text, err := os.ReadFile(path) //nolint:gosec // the installer's setting
	if err != nil {
		return nil, err
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(text) {
		return nil, fmt.Errorf("%s holds no certificate", path)
	}
	return pool, nil
}

// pairOnce uses a code the installer left (a silent install's PAIRING_CODE): once, and then it is gone.
func pairOnce(ctx context.Context, it *agent.Agent, path string, log *slog.Logger) {
	code, err := os.ReadFile(path) //nolint:gosec // in the agent's own folder
	if errors.Is(err, fs.ErrNotExist) {
		return
	}
	if err := errors.Join(err, os.Remove(path)); err != nil {
		log.ErrorContext(ctx, "the installer's pairing code cannot be used", slog.Any("error", err))
		return
	}
	if it.Status().AgentID != "" {
		log.WarnContext(ctx, "a pairing code was left for a machine that is paired: ignored")
		return
	}
	for try := range codeTries { // the network may come up after the agent
		err := it.Pair(ctx, string(code))
		if err == nil || link.Answered(err) || errors.Is(err, agent.ErrCode) || ctx.Err() != nil {
			return
		}
		select {
		case <-time.After(time.Second << (2 * try)):
		case <-ctx.Done():
			return
		}
	}
}
