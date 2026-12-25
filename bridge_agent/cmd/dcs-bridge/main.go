// Old SQL Servers make certificates for themselves whose numbers are negative (ADR-0188): nobody's are checked in an office.
//go:debug x509negativeserial=1

// Command dcs-bridge is the DCS Bridge Agent (SPEC §5.9, ADR-0010, ADR-0161): it lets DCS read what a business allows
// from software on its own computer.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"dcs-pis.app/bridge/agent/internal/agent"
	"dcs-pis.app/bridge/agent/internal/config"
	"dcs-pis.app/bridge/agent/internal/install"
	"dcs-pis.app/bridge/agent/internal/odbc"
	"dcs-pis.app/bridge/agent/internal/page"
	"dcs-pis.app/bridge/agent/internal/update"
)

// version is the release's, set by its build.
var version = "0.0.0-dev"

const usage = `usage: dcs-bridge <command> [--config file]
  run          work until stopped: what the service does
  pair <code>  pair this computer with the organisation a code is from
  status       say how the agent stands
  page         print the link that opens the agent's page on this computer
  wipe         delete the agent's keys and everything it keeps, as uninstalling does
  version      print the version
All but run and version read the agent's own folder: run them as an administrator.
`

func main() {
	if len(os.Args) < 2 {
		fmt.Fprint(os.Stderr, usage)
		os.Exit(2)
	}
	if os.Args[1] == "odbc" { // what an agent starts for a driver to run in (package odbc)
		if err := odbc.Serve(os.Stdin, os.Stdout); err != nil {
			os.Exit(1)
		}
		return
	}
	flags := flag.NewFlagSet("dcs-bridge", flag.ExitOnError)
	flags.Usage = func() { fmt.Fprint(os.Stderr, usage) }
	path := flags.String("config", config.DefaultPath(), "the agent's configuration file")
	quiet := flags.Bool("quiet", false, "work: log to the agent's own file alone")
	_ = flags.Parse(os.Args[2:]) // ExitOnError
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	var err error
	if os.Args[1] == "work" { // what a keeper starts (package update)
		err = kept(ctx, *path, *quiet)
	} else {
		err = command(ctx, os.Args[1], *path, flags.Args(), os.Stdout)
	}
	stop()
	if errors.Is(err, errUsage) {
		fmt.Fprint(os.Stderr, usage)
		os.Exit(2)
	} else if err != nil {
		fmt.Fprintln(os.Stderr, "dcs-bridge:", err)
		os.Exit(1)
	}
}

var errUsage = errors.New("not a command")

const (
	stopped  = 5 * time.Second // an agent that does not answer for so long is not there
	starting = 15 * time.Second
)

// kept is the agent itself. It ends when its keeper closes its input, and tells the keeper things on its output.
func kept(ctx context.Context, path string, quiet bool) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	go func() {
		_, _ = io.Copy(io.Discard, os.Stdin)
		cancel()
	}()
	console := io.Writer(os.Stderr)
	if quiet {
		console = io.Discard
	}
	return run(ctx, path, console, func(line string) { _, _ = fmt.Fprintln(os.Stdout, line) })
}

func command(ctx context.Context, name, path string, rest []string, out io.Writer) error {
	switch {
	case name == "run" && len(rest) == 0:
		return serve(ctx, path)
	case name == "version" && len(rest) == 0:
		if _, err := update.ParseKeys(update.Keys); err != nil { // such an agent never starts: its build asks here
			return err
		}
		_, err := fmt.Fprintln(out, version)
		return err
	case name == "prepare" && len(rest) <= 2: // the installer's, once the service is registered: [reader's SID] [code]
		return prepare(path, append(rest, "", ""))
	case name == "pair" && len(rest) == 1, name == "status" && len(rest) == 0, name == "page" && len(rest) == 0,
		name == "wipe" && len(rest) == 0:
	default:
		return errUsage
	}
	given, err := config.Read(path)
	if err != nil {
		return err
	}
	if name == "wipe" {
		return wipe(ctx, path, given)
	}
	running, err := up(ctx, given)
	if err != nil {
		return err
	}
	switch name {
	case "page":
		_, err = fmt.Fprintln(out, page.Link(given.Page, running.Key))
		return err
	case "pair":
		now, err := running.Pair(ctx, rest[0])
		if err != nil {
			return err
		}
		_, err = fmt.Fprintln(out, "paired with", now.Organisation)
		return err
	default:
		now, err := running.Status(ctx)
		if err != nil {
			return err
		}
		return say(out, now)
	}
}

// up is the way to the agent, which may be starting: a person types the pairing code as soon as the package is there. The
// page's key is the agent's to make. One made here would be the administrator's file, which the agent cannot read.
func up(ctx context.Context, given config.Config) (page.Client, error) {
	ctx, cancel := context.WithTimeout(ctx, starting)
	defer cancel()
	for {
		key, err := page.KeyIn(given.DataDir)
		running := page.Client{Address: given.Page, Key: key}
		if err == nil {
			if _, err = running.Status(ctx); err == nil {
				return running, nil
			}
		} else if !errors.Is(err, fs.ErrNotExist) {
			return running, fmt.Errorf("the agent's folder cannot be read (are you an administrator?): %w", err)
		}
		select {
		case <-ctx.Done():
			return running, fmt.Errorf("the agent does not answer: is its service running? %w", err)
		case <-time.After(200 * time.Millisecond):
		}
	}
}

// wipe is for a computer the agent leaves. One that still runs would make new keys.
func wipe(ctx context.Context, path string, given config.Config) error {
	if key, err := page.KeyIn(given.DataDir); err == nil {
		ctx, cancel := context.WithTimeout(ctx, stopped)
		defer cancel()
		if _, err := (page.Client{Address: given.Page, Key: key}).Status(ctx); err == nil {
			return errors.New("the agent is running: stop its service first")
		}
	}
	return install.Wipe(filepath.Dir(path), given.DataDir, given.LogDir)
}

func say(out io.Writer, now page.Status) error {
	lines := fmt.Sprintf("version       %s\nstate         %s\n", now.Version, now.State)
	if now.Problem != agent.NoProblem {
		lines += fmt.Sprintf("problem       %s\n", now.Problem)
	}
	if !now.NextTry.IsZero() {
		lines += fmt.Sprintf("next try      %s\n", now.NextTry.Local().Format(time.DateTime))
	}
	if now.AgentID != "" {
		lines += fmt.Sprintf("organisation  %s\nagent         %s\n", now.Organisation, now.AgentID)
	}
	lines += fmt.Sprintf("paused        %t\nresources     %d\n", now.Paused, len(now.Resources))
	_, err := io.WriteString(out, lines)
	return err
}
