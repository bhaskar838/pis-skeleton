package main

import (
	"context"
	"fmt"
	"io"
	"os"
	"time"

	"golang.org/x/sys/windows/svc"
)

const (
	serviceName = "DCSBridge" // as the installer registers it
	stopWithin  = 30 * time.Second
	failed      = 1 // the service's own exit code: its reason is in the log
)

// serve runs the agent as a Windows service, or for whoever typed the command.
func serve(ctx context.Context, path string) error {
	service, err := svc.IsWindowsService()
	if err != nil {
		return err
	}
	if !service {
		return run(ctx, path, os.Stderr)
	}
	return svc.Run(serviceName, runner(func(ctx context.Context) error {
		return run(ctx, path, io.Discard) // a service has no console
	}))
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
