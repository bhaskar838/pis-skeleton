package main

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"time"

	"golang.org/x/sys/windows/svc"

	"dcs-pis.app/bridge/agent/internal/config"
	"dcs-pis.app/bridge/agent/internal/install"
	"dcs-pis.app/bridge/agent/internal/vault"
)

const (
	serviceName = "DCSBridge" // as the installer registers it
	stopWithin  = 30 * time.Second
	failed      = 1 // the service's own exit code: its reason is in the log

	// A service has no console. What it would say there is in this file beside the agent's log: what the keeper does, and
	// the last words of an agent that crashed.
	serviceLog  = "service.log"
	mostService = 1 << 20
)

// serve runs the agent as a Windows service, or for whoever typed the command.
func serve(ctx context.Context, path string) error {
	service, err := svc.IsWindowsService()
	if err != nil {
		return err
	}
	if !service {
		return keep(ctx, path, os.Stderr, false)
	}
	return svc.Run(serviceName, runner(func(ctx context.Context) error {
		said, err := openServiceLog(path)
		if err != nil {
			return err
		}
		defer said.Close() //nolint:errcheck // the last thing it does
		return keep(ctx, path, said, true)
	}))
}

// prepare is what the installer runs before the service first starts.
func prepare(path string, given []string) error {
	return install.Prepare(path, install.Service, given[0], given[1], time.Now(), os.Stdout)
}

// openServiceLog goes on with the last file, or begins it again once it is large.
func openServiceLog(path string) (*os.File, error) {
	given, err := config.Read(path)
	if err != nil {
		return nil, err
	}
	if err := vault.Folder(given.LogDir); err != nil {
		return nil, err
	}
	name := filepath.Join(given.LogDir, serviceLog)
	how := os.O_APPEND | os.O_CREATE | os.O_WRONLY
	if about, err := os.Stat(name); err == nil && about.Size() > mostService {
		how = os.O_TRUNC | os.O_CREATE | os.O_WRONLY
	}
	return os.OpenFile(name, how, 0o600) //nolint:gosec // in the log's folder
}

// runner is what the service does, for Windows' service manager.
type runner func(ctx context.Context) error

// Execute is svc.Handler's.
func (r runner) Execute(_ []string, asked <-chan svc.ChangeRequest, told chan<- svc.Status) (bool, uint32) {
	told <- svc.Status{State: svc.StartPending}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	ended := make(chan error, 1)
	go func() {
		defer func() { // or the manager waits for a service that is no longer there
			if what := recover(); what != nil {
				ended <- fmt.Errorf("the agent panicked: %v", what)
			}
		}()
		ended <- r(ctx)
	}()
	running := svc.Status{State: svc.Running, Accepts: svc.AcceptStop | svc.AcceptShutdown}
	told <- running
	for {
		select {
		case err := <-ended:
			if err != nil {
				return true, failed // the manager starts it again, as the installer has told it to
			}
			return false, 0
		case request := <-asked:
			switch request.Cmd {
			case svc.Interrogate:
				told <- request.CurrentStatus
			case svc.Stop, svc.Shutdown:
				running = svc.Status{State: svc.StopPending, WaitHint: uint32(stopWithin / time.Millisecond)}
				told <- running
				cancel()
			default: // nothing else was accepted
			}
		}
	}
}
