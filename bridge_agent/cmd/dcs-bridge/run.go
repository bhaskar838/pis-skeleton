package main

import (
	"context"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"
	"runtime"
	"sync"
	"time"

	"dcs-pis.app/bridge/agent/internal/agent"
	"dcs-pis.app/bridge/agent/internal/config"
	"dcs-pis.app/bridge/agent/internal/database"
	"dcs-pis.app/bridge/agent/internal/folder"
	"dcs-pis.app/bridge/agent/internal/link"
	"dcs-pis.app/bridge/agent/internal/logfile"
	"dcs-pis.app/bridge/agent/internal/machine"
	"dcs-pis.app/bridge/agent/internal/page"
	"dcs-pis.app/bridge/agent/internal/policy"
	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/spool"
	"dcs-pis.app/bridge/agent/internal/tally"
	"dcs-pis.app/bridge/agent/internal/throttle"
	"dcs-pis.app/bridge/agent/internal/update"
	"dcs-pis.app/bridge/agent/internal/vault"
	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/protocol/jsonlog"
)

const (
	service   = "bridge-agent"
	keeper    = "bridge-keeper"
	logBytes  = 10 << 20
	logFiles  = 4
	codeFile  = "pairing-code"
	spoolFile = "spool.db"
	codeTries = 5
	// Until DCS has said: the panel's defaults.
	firstRoom = 2 << 30
	firstCap  = 20
)

// adapters are the kinds of software this agent reads. own are its folders. ODBC is Windows' here.
func adapters(files *vault.Vault, own []string, helpers *update.Helpers, log *slog.Logger) []work.Adapter {
	all := []work.Adapter{tally.New(log), database.New()}
	if runtime.GOOS == "windows" {
		all = append(all, database.NewDataSources(helpers.Start))
	}
	return append(all, folder.Files(files, own, log), folder.Reports(files, own, log))
}

// keep keeps an agent running, until ctx ends: this program again, or a release that has taken its place (package update).
// stderr takes what the keeper logs, and what an agent prints as it fails. quiet: the agent logs to its own file alone.
func keep(ctx context.Context, path string, stderr *os.File, quiet bool) error {
	given, err := config.Read(path)
	if err != nil {
		return err
	}
	if err := vault.Folder(given.DataDir); err != nil {
		return err
	}
	log := jsonlog.New(stderr, keeper, slog.LevelInfo)
	releases, err := releasesOf(given.DataDir)
	if err != nil {
		return err
	}
	own, err := os.Executable()
	if err != nil {
		return err
	}
	if err := update.Contain(); err != nil {
		log.WarnContext(ctx, "an agent may outlive its keeper", slog.Any("error", err))
	}
	arguments := []string{"work", "--config", path}
	if quiet {
		arguments = append(arguments, "--quiet")
	}
	k := update.Keeper{
		Folder: releases, Version: version, Installed: own, Log: log, Start: update.Starter(arguments, stderr),
	}
	return k.Run(ctx)
}

func releasesOf(dataDir string) (*update.Folder, error) {
	trust, err := update.ParseKeys(update.Keys)
	if err != nil {
		return nil, err
	}
	return update.OpenFolder(dataDir, trust, machine.Host())
}

// run is the agent, until ctx ends or a release takes its place. What it logs also goes to console. tell says a line to
// its keeper.
func run(ctx context.Context, path string, console io.Writer, tell func(string)) (err error) {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	given, err := config.Read(path)
	if err != nil {
		return err
	}
	for _, dir := range []string{given.DataDir, given.LogDir} {
		if err := vault.Folder(dir); err != nil {
			return err
		}
	}
	file, err := logfile.Open(given.LogDir, logBytes, logFiles)
	if err != nil {
		return fmt.Errorf("the log cannot be written: %w", err)
	}
	defer file.Close() //nolint:errcheck // the last thing it does
	log := jsonlog.New(io.MultiWriter(file, console), service, slog.LevelInfo)
	defer func() {
		if err != nil {
			log.ErrorContext(context.WithoutCancel(ctx), "the agent cannot run", slog.Any("error", err))
		}
	}()

	files, err := openVault(ctx, given.DataDir, log)
	if err != nil {
		return err
	}
	clock := &agent.Clock{}
	rules, err := policy.Open(files, clock.Now, log)
	if err != nil {
		return err
	}
	owner, err := settings.Open(files)
	if err != nil {
		return err
	}
	kept, err := openSpool(given.DataDir, files, rules, log) //nolint:contextcheck // it outlives every connection
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, kept.Close()) }()
	roots, err := trusted(given.CAFile)
	if err != nil {
		return err
	}
	relay, err := link.New(given.Relay, roots, func() string { values, _ := owner.Now(); return values.Proxy })
	if err != nil {
		return err
	}
	helpers, err := update.NewHelpers(given.DataDir, helper32)
	if err != nil {
		return err
	}
	if err := update.Contain(); err != nil {
		log.WarnContext(ctx, "an ODBC helper may outlive the agent", slog.Any("error", err))
	}
	readers := adapters(files, []string{given.DataDir, given.LogDir}, helpers, log)
	offers := func(id string) (settings.Resource, bool) { values, _ := owner.Now(); return values.Find(id) }
	//nolint:contextcheck // its jobs end with Stop, after the connection has
	engine, err := work.NewEngine(kept, readers, offers, rules.Gate, clock.Now, log)
	if err != nil {
		return err
	}
	defer engine.Stop()
	host := machine.Host()
	releases, err := releasesOf(given.DataDir)
	if err != nil {
		return err
	}
	updates := &update.Updater{
		Folder: releases, Version: version, Host: host, Tell: tell, End: cancel, Log: log,
		Fetch: func(ctx context.Context, sha256 string) (io.ReadCloser, error) {
			return relay.Fetch(ctx, given.Downloads+sha256)
		},
		Moment: func() update.Moment {
			now, patience, trial := rules.Updates()
			running, _ := engine.Doing()
			return update.Moment{Quiet: running == 0, Open: now, Patience: patience, Within: trial}
		},
	}
	it, err := agent.New(agent.Options{
		Relay: relay, Files: files, Settings: owner, Engine: engine, Adapters: readers, Clock: clock,
		Host: host, Version: version, Log: log, Policy: rules.Set, Updates: updates,
	})
	if err != nil {
		return err
	}
	key, err := page.Key(given.DataDir)
	if err != nil {
		return err
	}
	local, err := page.New(page.Options{
		Agent: it, Settings: owner, Adapters: readers, Updates: updates, Log: file, Address: given.Page, Key: key,
		Version: version, Hostname: host.GetHostname(), Logger: log,
	})
	if err != nil {
		return err
	}

	log.InfoContext(ctx, "started", slog.String("version", version), slog.String("relay", given.Relay))
	var beside sync.WaitGroup
	defer beside.Wait()
	defer cancel()
	beside.Go(func() { shareTheMachine(ctx, rules, log) })
	beside.Go(func() { updates.Run(ctx) })
	beside.Go(func() { local.Serve(ctx) })
	beside.Go(func() { folder.Forget(ctx, files, owner, log) })
	beside.Go(func() { pairOnce(ctx, it, filepath.Join(given.DataDir, codeFile), log) })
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

func openSpool(dir string, files *vault.Vault, rules *policy.Policy, log *slog.Logger) (*spool.Disk, error) {
	key, err := files.Derive("spool")
	if err != nil {
		return nil, err
	}
	room := uint64(firstRoom)
	if now, _ := rules.Now(); now != nil {
		room = now.GetSpoolMaxBytes()
	}
	return spool.Open(filepath.Join(dir, spoolFile), key, room, log)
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

// shareTheMachine holds the agent to its share of the processor, as DCS's policy has it.
func shareTheMachine(ctx context.Context, rules *policy.Policy, log *slog.Logger) {
	if err := throttle.Gently(); err != nil {
		log.WarnContext(ctx, "the agent runs at the usual priority", slog.Any("error", err))
	}
	last := uint32(0)
	for {
		now, changed := rules.Now()
		if share := shareOf(now); share != last {
			last = share
			if err := throttle.Cap(share); err != nil {
				log.WarnContext(ctx, "the processor's cap does not hold here", slog.Any("error", err))
			}
		}
		select {
		case <-changed:
		case <-ctx.Done():
			return
		}
	}
}

func shareOf(now *bridgev1.Policy) uint32 {
	if now == nil {
		return firstCap
	}
	return now.GetCpuPercent()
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
