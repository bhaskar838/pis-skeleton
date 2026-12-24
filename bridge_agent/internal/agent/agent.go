// Package agent is the Bridge Agent (SPEC §5.9, ADR-0161): it pairs this machine, keeps its one connection to DCS, and
// passes jobs and what they read between the relay and package work.
package agent

import (
	"context"
	"crypto/tls"
	"errors"
	"log/slog"
	"math/rand/v2"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"dcs-pis.app/bridge/agent/internal/identity"
	"dcs-pis.app/bridge/agent/internal/link"
	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/work"
	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	firstWait    = time.Second
	longestWait  = 5 * time.Minute
	settled      = time.Minute // a connection that lasted this long was a good one
	brokenWait   = time.Minute
	replacedWait = 10 * time.Minute // two machines with one identity must not fight over it
	idleWait     = time.Hour
	longestAsked = 24 * time.Hour
)

// ErrCode is a pairing code that cannot be one, however it was typed.
var ErrCode = errors.New("a pairing code has eight letters and digits")

// Relay is the way to DCS (package link).
type Relay interface {
	Pair(ctx context.Context, way link.Way, request *bridgev1.PairRequest) (*bridgev1.PairResponse, error)
	Connect(ctx context.Context, way link.Way, certificate tls.Certificate) (link.Stream, error)
}

// Clock is DCS's clock, as far as this machine knows it: a client's own may be wrong by years.
type Clock struct{ ahead atomic.Int64 }

// Now is the time at DCS.
func (c *Clock) Now() time.Time { return time.Now().Add(time.Duration(c.ahead.Load())) }

func (c *Clock) set(relay time.Time) { c.ahead.Store(int64(time.Until(relay))) }

// Updates is what becomes of the releases DCS offers (package update).
type Updates interface {
	// Offer is what DCS offers over this connection: nil for nothing, and once the connection has ended.
	Offer(offer *bridgev1.UpdateOffer)
	// Status is what there is to say about a release (nil: nothing), and closes the channel when that changes.
	Status() (*bridgev1.UpdateStatus, <-chan struct{})
	// Steady is a connection that works.
	Steady()
}

// Options are an agent's parts.
type Options struct {
	Relay    Relay
	Files    identity.Files
	Settings *settings.Settings
	Engine   *work.Engine
	Adapters []work.Adapter
	Clock    *Clock
	Host     *bridgev1.Host
	Version  string
	Log      *slog.Logger
	// Policy is told of every policy the relay sends.
	Policy  func(*bridgev1.Policy)
	Updates Updates
}

// Agent is this machine's.
type Agent struct {
	Options
	looks *looks

	pairing sync.Mutex // one code at a time

	mu      sync.Mutex
	who     *identity.Identity
	changed chan struct{} // closed when the machine is paired or no longer is
	way     link.Way      // the one that last got through
	status  Status
}

// New is the agent of the machine whose identity is in the options' files.
func New(options Options) (*Agent, error) {
	who, err := identity.Load(options.Files)
	if err != nil {
		return nil, err
	}
	a := &Agent{Options: options, who: who, changed: make(chan struct{}), status: Status{State: NotPaired, Since: time.Now()}}
	a.looks = newLooks(options.Adapters, options.Settings, options.Engine)
	return a, nil
}

// Status is how the agent stands now.
func (a *Agent) Status() Status {
	a.mu.Lock()
	now, who := a.status, a.who
	a.mu.Unlock()
	if who != nil {
		now.AgentID, now.Organisation, now.OrganisationID = who.AgentID, who.Organisation, who.OrganisationID
		now.CertificateEnd = who.Ends()
	}
	values, _ := a.Settings.Now()
	now.Paused = values.Paused
	now.RunningJobs, now.WaitingBytes = a.Engine.Doing()
	return now
}

// Offered is what the owner offers, and how each stands.
func (a *Agent) Offered() []*bridgev1.Resource {
	values, _ := a.Settings.Now()
	offered, _ := a.looks.inventory(values)
	return offered.GetResources()
}

func (a *Agent) stands(state State, why Problem, next time.Time) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.status.State != state || a.status.Problem != why {
		a.status.Since = time.Now()
	}
	a.status.State, a.status.Problem, a.status.NextTry = state, why, next
}

func (a *Agent) current() (*identity.Identity, <-chan struct{}) {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.who, a.changed
}

// become makes who the machine's identity (nil: none), and has the connection of the last one end.
func (a *Agent) become(who *identity.Identity) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.who = who
	close(a.changed)
	a.changed = make(chan struct{})
}

// renewed is the same identity with its next certificate: the connection goes on.
func (a *Agent) renewed(who *identity.Identity) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.who = who
}

// Pair pairs the machine with the organisation a code is from, instead of the one it had. A *link.Refused is DCS's no.
func (a *Agent) Pair(ctx context.Context, code string) error {
	a.pairing.Lock()
	defer a.pairing.Unlock()
	asked, err := identity.NewRequest()
	if err != nil {
		return err
	}
	request := &bridgev1.PairRequest{
		PairingCode: typed(code), CsrDer: asked.CSR, Host: a.Host, AgentVersion: a.Version,
	}
	if protocol.Check(request) != nil {
		return ErrCode
	}
	a.mu.Lock()
	way := a.way
	a.mu.Unlock()
	answer, err := a.Relay.Pair(ctx, way, request)
	if err != nil && !link.Answered(err) && ctx.Err() == nil {
		way = way.Other()
		answer, err = a.Relay.Pair(ctx, way, request)
	}
	if err != nil {
		a.Log.WarnContext(ctx, "not paired", slog.String("way", way.String()), slog.Any("error", err))
		return err
	}
	who, err := asked.Signed(answer.GetCertificate(), answer.GetOrganisationName())
	if err != nil {
		return err
	}
	// What the last organisation sent for, and what the owner let it read, are not the next one's.
	if err := errors.Join(a.Engine.Wipe(), a.Settings.For(who.OrganisationID), who.Keep(a.Files)); err != nil {
		return err
	}
	a.mu.Lock()
	a.way = way
	a.mu.Unlock()
	a.stands(Connecting, NoProblem, time.Time{})
	a.become(who)
	a.Log.InfoContext(ctx, "paired", slog.String("agent_id", who.AgentID), slog.String("way", way.String()))
	return nil
}

// typed is a code as people write it down: in small letters, with spaces or a dash in the middle.
func typed(code string) string {
	return strings.ToUpper(strings.Map(func(r rune) rune {
		if r == ' ' || r == '-' || r == '\t' || r == '\r' || r == '\n' {
			return -1
		}
		return r
	}, code))
}

// Run keeps the machine connected until ctx ends.
func (a *Agent) Run(ctx context.Context) {
	var beside sync.WaitGroup
	defer beside.Wait()
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	values, _ := a.Settings.Now()
	a.Engine.Pause(values.Paused)
	beside.Go(func() { a.pauses(ctx) })
	beside.Go(func() { a.looks.run(ctx) })
	tries := 0
	for ctx.Err() == nil {
		who, changed := a.current()
		if who == nil {
			a.mu.Lock()
			why := a.status.Problem
			a.mu.Unlock()
			a.stands(NotPaired, why, time.Time{})
			select {
			case <-changed:
			case <-ctx.Done():
			}
			tries = 0
			continue
		}
		a.stands(Connecting, a.last(), time.Time{})
		_, decided := a.Settings.Now()
		began := time.Now()
		welcomed, err := a.connect(ctx, who, changed)
		if ctx.Err() != nil {
			return
		}
		if welcomed && time.Since(began) >= settled {
			tries = 0
		}
		wait := a.after(ctx, who, err, welcomed, &tries)
		if wait > 0 {
			sleep(ctx, wait, changed, decided)
		}
	}
}

// last is the last problem: the page goes on showing it until a connection works.
func (a *Agent) last() Problem {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.status.Problem
}

// after says how long to wait before the next connection, and has a revoked machine forget who it was.
func (a *Agent) after(ctx context.Context, who *identity.Identity, err error, welcomed bool, tries *int) time.Duration {
	var end *disconnected
	why := ProblemOf(err)
	wait := time.Duration(0)
	switch {
	case errors.Is(err, errRenewed), errors.Is(err, errPairedAnew):
		return 0
	case errors.As(err, &end):
		switch end.reason {
		case bridgev1.DisconnectReason_DISCONNECT_REASON_REVOKED:
			a.revoked(ctx)
			return 0
		case bridgev1.DisconnectReason_DISCONNECT_REASON_REPLACED:
			wait = replacedWait
		case bridgev1.DisconnectReason_DISCONNECT_REASON_AGENT_TOO_OLD,
			bridgev1.DisconnectReason_DISCONNECT_REASON_ORGANISATION_NOT_ACTIVE:
			wait = idleWait
		case bridgev1.DisconnectReason_DISCONNECT_REASON_PROTOCOL_ERROR:
			wait = brokenWait
		default:
			wait = firstWait
		}
		if end.retryAfter > 0 {
			wait = min(end.retryAfter, longestAsked)
		}
	default:
		if !welcomed && !link.Answered(err) {
			a.mu.Lock()
			a.way = a.way.Other()
			a.mu.Unlock()
		}
		wait = min(firstWait<<min(*tries, 10), longestWait)
		*tries++
	}
	if why == CertificateRefused && a.Clock.Now().After(who.Ends()) {
		why = CertificateEnded
		wait = longestWait
	}
	wait = wait/2 + rand.N(wait/2+1) //nolint:gosec // not a secret: it keeps every machine of a network apart
	a.Log.WarnContext(ctx, "not connected", slog.String("problem", string(why)), slog.Duration("next_try", wait),
		slog.Any("error", err))
	a.stands(Waiting, why, time.Now().Add(wait))
	return wait
}

// sleep waits, unless the machine is paired anew or the owner changes something: perhaps the proxy.
func sleep(ctx context.Context, wait time.Duration, changed, decided <-chan struct{}) {
	timer := time.NewTimer(wait)
	defer timer.Stop()
	select {
	case <-timer.C:
	case <-decided:
	case <-changed:
	case <-ctx.Done():
	}
}

// revoked forgets everything DCS gave this machine and everything it read. The owner's own settings stay, for the same
// organisation only (settings.For).
func (a *Agent) revoked(ctx context.Context) {
	if err := errors.Join(identity.Forget(a.Files), a.Engine.Wipe()); err != nil {
		a.Log.ErrorContext(ctx, "a revoked machine could not forget everything", slog.Any("error", err))
	}
	a.stands(NotPaired, Revoked, time.Time{})
	a.become(nil)
	a.Log.WarnContext(ctx, "revoked: this machine must be paired again")
}

// pauses follows the owner's pause.
func (a *Agent) pauses(ctx context.Context) {
	for {
		values, changed := a.Settings.Now()
		a.Engine.Pause(values.Paused)
		select {
		case <-changed:
		case <-ctx.Done():
			return
		}
	}
}
