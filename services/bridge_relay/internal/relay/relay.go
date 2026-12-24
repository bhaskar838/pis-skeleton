// Package relay is the Bridge Relay (SPEC §5.9, ADR-0159): it pairs machines, keeps each agent's one connection, and
// closes it when the agent is revoked. It opens nothing it carries.
package relay

import (
	"context"
	"crypto/tls"
	"errors"
	"log/slog"
	"math/rand/v2"
	"net/netip"
	"sync"
	"time"

	"github.com/google/uuid"
	"google.golang.org/grpc"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/relay/internal/ca"
	"dcs-pis.app/bridge/relay/internal/identity"
	"dcs-pis.app/bridge/relay/internal/settings"
	"dcs-pis.app/bridge/relay/internal/store"
)

// Store is what the relay keeps in the Control DB (package store).
type Store interface {
	CountTry(ctx context.Context, address netip.Addr, most int) (time.Duration, error)
	Pair(ctx context.Context, code string, address netip.Addr, machine store.Machine,
		issue func(identity.Agent) (ca.Issued, error)) (store.Paired, error)
	Attach(ctx context.Context, who identity.Agent, connection uuid.UUID, fingerprint []byte, machine store.Machine,
		resources []store.Resource) (store.Organisation, store.Standing, error)
	Standing(ctx context.Context, who identity.Agent, connection uuid.UUID) (store.Standing, error)
	Heard(ctx context.Context, who identity.Agent, connection uuid.UUID, beat store.Beat) (store.Standing, error)
	Offered(ctx context.Context, who identity.Agent, connection uuid.UUID, resources []store.Resource) (store.Standing, error)
	Renewed(ctx context.Context, who identity.Agent, connection uuid.UUID, issued ca.Issued, address netip.Addr) (
		store.Standing, error)
	Detach(ctx context.Context, who identity.Agent, connection uuid.UUID) error
	Listen(ctx context.Context, listening func(bool), changed func(uuid.UUID)) error
}

// Panel gives the panel's values (package settings).
type Panel interface {
	Now(ctx context.Context) settings.Values
}

// Timings are how long the relay waits. Tests shorten them.
type Timings struct {
	Handshake time.Duration // for TLS
	Hello     time.Duration // for a stream's first message
	Heartbeat time.Duration // what agents are asked to send
	Policy    time.Duration // between looks at the panel's values
	Store     time.Duration // for one use of the Control DB, KMS included
}

// DefaultTimings are what every deployment runs with. An agent is heard six times within the shortest time the panel
// allows before it is shown as offline (wheels.bridge_offline_minutes).
var DefaultTimings = Timings{
	Handshake: 10 * time.Second,
	Hello:     10 * time.Second,
	Heartbeat: 20 * time.Second,
	Policy:    time.Minute,
	Store:     30 * time.Second,
}

// silentBeats is how many heartbeats an agent may miss before its connection is given up.
const silentBeats = 3

// Relay is one replica.
type Relay struct {
	bridgev1.UnimplementedPairingServiceServer
	bridgev1.UnimplementedAgentServiceServer

	store   Store
	ca      *ca.Authority
	panel   Panel
	log     *slog.Logger
	timings Timings
	tls     *tls.Config
	grpc    *grpc.Server

	sessions sessions
	draining chan struct{}
	drain    sync.Once

	mu        sync.Mutex
	listening bool
}

// New makes a replica that shows certificate to agents.
func New(
	store Store, authority *ca.Authority, panel Panel, log *slog.Logger, timings Timings,
	certificate func(*tls.ClientHelloInfo) (*tls.Certificate, error),
) *Relay {
	r := &Relay{
		store: store, ca: authority, panel: panel, log: log, timings: timings, draining: make(chan struct{}),
		sessions: sessions{byAgent: map[uuid.UUID]map[*session]struct{}{}},
	}
	r.tls = serverTLS(authority.Pool(), certificate)
	r.grpc = r.newGRPC()
	return r
}

// Listen follows the agents' changes in the Control DB until ctx ends: a revoked agent's stream closes at once.
func (r *Relay) Listen(ctx context.Context) error {
	return r.store.Listen(ctx, func(on bool) {
		r.mu.Lock()
		was := r.listening
		r.listening = on
		r.mu.Unlock()
		if on {
			r.sessions.checkAll() // whatever changed while nobody listened
		}
		if on != was {
			r.log.InfoContext(ctx, "listening for agents' changes", slog.Bool("on", on))
		}
	}, r.sessions.check)
}

// Ready says why this replica should get no new connection, or nil.
func (r *Relay) Ready() error {
	select {
	case <-r.draining:
		return errors.New("draining")
	default:
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if !r.listening {
		return errors.New("not listening for agents' changes") // a revocation would not be heard here
	}
	return nil
}

// Drain asks every agent to go to another replica, waits for their streams until ctx ends, then closes what is left.
func (r *Relay) Drain(ctx context.Context) {
	r.drain.Do(func() { close(r.draining) })
	done := make(chan struct{})
	go func() {
		r.grpc.GracefulStop()
		close(done)
	}()
	select {
	case <-done:
	case <-ctx.Done():
		r.grpc.Stop()
		<-done
	}
}

// soon spreads agents that all lost their relay at once over the seconds after.
func soon(least, spread time.Duration) time.Duration { return least + rand.N(spread) } //nolint:gosec // not a secret

// sessions are the connections this replica holds.
type sessions struct {
	mu      sync.Mutex
	byAgent map[uuid.UUID]map[*session]struct{}
}

func (all *sessions) add(s *session) {
	all.mu.Lock()
	defer all.mu.Unlock()
	if all.byAgent[s.who.ID] == nil {
		all.byAgent[s.who.ID] = map[*session]struct{}{}
	}
	all.byAgent[s.who.ID][s] = struct{}{}
}

func (all *sessions) remove(s *session) {
	all.mu.Lock()
	defer all.mu.Unlock()
	delete(all.byAgent[s.who.ID], s)
	if len(all.byAgent[s.who.ID]) == 0 {
		delete(all.byAgent, s.who.ID)
	}
}

// check has the agent's sessions ask the Control DB whether they are still the agent's connection.
func (all *sessions) check(agent uuid.UUID) {
	all.mu.Lock()
	defer all.mu.Unlock()
	for s := range all.byAgent[agent] {
		s.doubt()
	}
}

func (all *sessions) checkAll() {
	all.mu.Lock()
	defer all.mu.Unlock()
	for _, of := range all.byAgent {
		for s := range of {
			s.doubt()
		}
	}
}
