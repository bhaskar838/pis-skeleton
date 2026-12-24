package main

import (
	"context"
	"errors"
	"testing"
	"time"

	"golang.org/x/sys/windows/svc"
)

func start(what runner) (chan<- svc.ChangeRequest, <-chan svc.Status, <-chan uint32) {
	asked, told, ended := make(chan svc.ChangeRequest), make(chan svc.Status, 10), make(chan uint32, 1)
	go func() {
		_, code := what.Execute(nil, asked, told)
		ended <- code
	}()
	return asked, told, ended
}

func TestTheServiceStopsWhenItIsTold(t *testing.T) {
	stopped := false
	asked, told, ended := start(func(ctx context.Context) error {
		<-ctx.Done()
		stopped = true
		return nil
	})
	if one, two := <-told, <-told; one.State != svc.StartPending || two.State != svc.Running || two.Accepts&svc.AcceptStop == 0 {
		t.Errorf("%+v, %+v", one, two)
	}
	asked <- svc.ChangeRequest{Cmd: svc.Interrogate, CurrentStatus: svc.Status{State: svc.Running}}
	if now := <-told; now.State != svc.Running {
		t.Errorf("%+v", now)
	}
	asked <- svc.ChangeRequest{Cmd: svc.Stop}
	if now := <-told; now.State != svc.StopPending {
		t.Errorf("%+v", now)
	}
	select {
	case code := <-ended:
		if code != 0 || !stopped {
			t.Errorf("%d", code)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("it runs on")
	}
}

func TestAnAgentThatCannotRunSaysSo(t *testing.T) {
	for _, what := range []runner{
		func(context.Context) error { return errors.New("no folder") },
		func(context.Context) error { panic("at the disk") },
	} {
		_, _, ended := start(what)
		if code := <-ended; code != failed {
			t.Errorf("%d", code)
		}
	}
}
