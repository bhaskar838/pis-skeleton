package relay_test

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/netip"
	"path/filepath"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/protocol/jsonlog"
	"dcs-pis.app/bridge/relay/internal/ca"
	"dcs-pis.app/bridge/relay/internal/identity"
	"dcs-pis.app/bridge/relay/internal/relay"
	"dcs-pis.app/bridge/relay/internal/settings"
	"dcs-pis.app/bridge/relay/internal/store"
)

// memory is the Control DB as the relay's store answers it (tests/bridge checks the real one).
type memory struct {
	mu         sync.Mutex
	away       error
	codes      map[string]uuid.UUID // an unused code: its organisation
	suspended  map[uuid.UUID]bool
	tries      map[netip.Addr]int
	agents     map[uuid.UUID]*kept
	jobs       []*keptJob
	releases   []store.Release
	changed    func(uuid.UUID)
	panicsOn   string // a code whose Pair panics
	detachment int
	missed     int // heartbeats while it was away
}

type kept struct {
	who              identity.Agent
	revoked          bool
	current, renewed []byte
	connection       uuid.UUID
	machine          store.Machine
	resources        []store.Resource
	beats            []store.Beat
	updates          []string // versions and phases
}

func newMemory() *memory {
	return &memory{
		codes: map[string]uuid.UUID{}, suspended: map[uuid.UUID]bool{}, tries: map[netip.Addr]int{},
		agents: map[uuid.UUID]*kept{},
	}
}

// in runs do on the rows, then tells the relay which agent changed, as the database's trigger does.
func (m *memory) in(do func() (uuid.UUID, error)) error {
	m.mu.Lock()
	if m.away != nil {
		defer m.mu.Unlock()
		return m.away
	}
	changed, err := do()
	tell := m.changed
	m.mu.Unlock()
	if changed != uuid.Nil && tell != nil {
		tell(changed)
	}
	return err
}

func (m *memory) CountTry(_ context.Context, address netip.Addr, most int) (wait time.Duration, err error) {
	err = m.in(func() (uuid.UUID, error) {
		if m.tries == nil {
			return uuid.Nil, nil // not counted
		} else if m.tries[address] >= most {
			wait = 20 * time.Minute
			return uuid.Nil, nil
		}
		m.tries[address]++
		return uuid.Nil, nil
	})
	return wait, err
}

func (m *memory) Pair(_ context.Context, code string, address netip.Addr, machine store.Machine,
	issue func(identity.Agent) (ca.Issued, error),
) (paired store.Paired, err error) {
	if code == m.panicsOn {
		panic("a fault in one call")
	}
	err = m.in(func() (uuid.UUID, error) {
		org, ok := m.codes[code]
		if !ok {
			return uuid.Nil, store.ErrCodeNotValid
		}
		who := identity.Agent{Org: org, ID: uuid.New()}
		issued, err := issue(who)
		if err != nil {
			return uuid.Nil, err
		}
		delete(m.codes, code)
		m.tries[address]--
		m.agents[who.ID] = &kept{who: who, current: issued.Fingerprint, machine: machine}
		paired = store.Paired{Agent: who, Organisation: organisation, Certificate: issued}
		return uuid.Nil, nil
	})
	return paired, err
}

var organisation = store.Organisation{TenantID: "t_test", Name: "Asha Fitness", TimeZone: "Asia/Kolkata"}

func (m *memory) Attach(_ context.Context, who identity.Agent, connection uuid.UUID, fingerprint []byte,
	_ netip.Addr, machine store.Machine, resources []store.Resource,
) (org store.Organisation, standing store.Standing, err error) {
	err = m.in(func() (uuid.UUID, error) {
		agent := m.agents[who.ID]
		switch {
		case agent == nil || agent.who != who || agent.revoked:
			standing = store.Revoked
			return uuid.Nil, nil
		case bytes.Equal(agent.renewed, fingerprint):
			agent.current, agent.renewed = agent.renewed, nil
		case !bytes.Equal(agent.current, fingerprint):
			standing = store.Revoked
			return uuid.Nil, nil
		}
		if m.suspended[who.Org] {
			standing = store.Suspended
			return uuid.Nil, nil
		}
		agent.connection, agent.machine, agent.resources = connection, machine, resources
		return who.ID, nil
	})
	return organisation, standing, err
}

func (m *memory) standing(who identity.Agent, connection uuid.UUID) store.Standing {
	agent := m.agents[who.ID]
	switch {
	case agent == nil || agent.revoked:
		return store.Revoked
	case agent.connection != connection:
		return store.Replaced
	case m.suspended[who.Org]:
		return store.Suspended
	}
	return store.Current
}

func (m *memory) change(who identity.Agent, connection uuid.UUID, do func(*kept)) (standing store.Standing, err error) {
	err = m.in(func() (uuid.UUID, error) {
		standing = m.standing(who, connection)
		if standing == store.Current {
			do(m.agents[who.ID])
		}
		return uuid.Nil, nil
	})
	return standing, err
}

func (m *memory) Standing(_ context.Context, who identity.Agent, connection uuid.UUID) (store.Standing, error) {
	return m.change(who, connection, func(*kept) {})
}

func (m *memory) Heard(_ context.Context, who identity.Agent, connection uuid.UUID, beat store.Beat) (store.Standing, error) {
	standing, err := m.change(who, connection, func(agent *kept) { agent.beats = append(agent.beats, beat) })
	if err != nil {
		m.mu.Lock()
		m.missed++
		m.mu.Unlock()
	}
	return standing, err
}

func (m *memory) Offered(_ context.Context, who identity.Agent, connection uuid.UUID, resources []store.Resource) (
	store.Standing, error,
) {
	return m.change(who, connection, func(agent *kept) { agent.resources = resources })
}

func (m *memory) Renewed(_ context.Context, who identity.Agent, connection uuid.UUID, issued ca.Issued, _ netip.Addr) (
	store.Standing, error,
) {
	return m.change(who, connection, func(agent *kept) { agent.renewed = issued.Fingerprint })
}

func (m *memory) Detach(_ context.Context, who identity.Agent, connection uuid.UUID) error {
	return m.in(func() (uuid.UUID, error) {
		m.detachment++
		if agent := m.agents[who.ID]; agent != nil && agent.connection == connection {
			agent.connection = uuid.Nil
		}
		return uuid.Nil, nil
	})
}

func (m *memory) Releases(context.Context) (found []store.Release, err error) {
	err = m.in(func() (uuid.UUID, error) { found = slices.Clone(m.releases); return uuid.Nil, nil })
	return found, err
}

func (m *memory) Updating(_ context.Context, who identity.Agent, connection uuid.UUID, version, phase string, _ netip.Addr) (
	store.Standing, error,
) {
	return m.change(who, connection, func(agent *kept) { agent.updates = append(agent.updates, version+" "+phase) })
}

func (m *memory) Listen(ctx context.Context, listening func(bool), changed func(uuid.UUID)) error {
	m.mu.Lock()
	m.changed = changed
	m.mu.Unlock()
	listening(true)
	<-ctx.Done()
	listening(false)
	return ctx.Err()
}

func (m *memory) agent(id string) kept {
	m.mu.Lock()
	defer m.mu.Unlock()
	return *m.agents[uuid.MustParse(id)]
}

func (m *memory) revoke(id string) {
	_ = m.in(func() (uuid.UUID, error) {
		agent := uuid.MustParse(id)
		m.agents[agent].revoked = true
		return agent, nil
	})
}

type fixedPanel struct {
	mu     sync.Mutex
	values settings.Values
}

func (p *fixedPanel) Now(context.Context) settings.Values {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.values
}

func (p *fixedPanel) change(do func(*settings.Values)) {
	p.mu.Lock()
	defer p.mu.Unlock()
	do(&p.values)
}

// bench is a relay on this machine, its memory and its log.
type bench struct {
	t       *testing.T
	relay   *relay.Relay
	memory  *memory
	staged  *staged
	panel   *fixedPanel
	address string
	roots   *x509.CertPool
	org     uuid.UUID
	served  chan error
	logs    *lockedBuffer
}

type lockedBuffer struct {
	mu sync.Mutex
	b  bytes.Buffer
}

func (l *lockedBuffer) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.b.Write(p)
}

func (l *lockedBuffer) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.b.String()
}

var quick = relay.Timings{
	Handshake: 5 * time.Second, Hello: 5 * time.Second, Heartbeat: 5 * time.Second, Policy: 20 * time.Millisecond,
	Store: 5 * time.Second,
}

func start(t *testing.T, timings relay.Timings) *bench {
	t.Helper()
	dir := t.TempDir()
	authority, err := ca.Dev(dir, []string{"localhost", "127.0.0.1"})
	if err != nil {
		t.Fatal(err)
	}
	b := &bench{
		t: t, memory: newMemory(), roots: authority.Pool(), org: uuid.New(), served: make(chan error, 1),
		staged: &staged{pieces: map[string][]byte{}}, logs: &lockedBuffer{}, panel: &fixedPanel{values: settings.Values{
			PairingTries: 3, CertificateLife: 30 * 24 * time.Hour, CPUPercent: 20, SpoolMaxBytes: 1 << 30,
			BusinessDays: []bridgev1.Weekday{bridgev1.Weekday_WEEKDAY_MONDAY}, BusinessStart: 540, BusinessEnd: 1140,
			UpdateStart: 300, UpdateEnd: 480, UpdateTrial: 15 * time.Minute, UpdatePatience: 72 * time.Hour,
		}},
	}
	log := jsonlog.New(b.logs, "bridge-relay", slog.LevelDebug)
	own, err := relay.NewServerCertificate(
		filepath.Join(dir, ca.DevServerFile), filepath.Join(dir, ca.DevServerKey), log)
	if err != nil {
		t.Fatal(err)
	}
	b.relay = relay.New(b.memory, b.staged, authority, b.panel, log, timings, own.Get)
	var listen net.ListenConfig
	listener, err := listen.Listen(t.Context(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	b.address = listener.Addr().String()
	go func() { b.served <- b.relay.Serve(t.Context(), listener) }()
	go func() { _ = b.relay.Listen(t.Context()) }()
	b.eventually("listening", func() bool { return b.relay.Ready() == nil })
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		b.relay.Drain(ctx)
	})
	return b
}

func (b *bench) eventually(what string, is func() bool) {
	b.t.Helper()
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(2 * time.Millisecond) {
		if is() {
			return
		}
	}
	b.t.Fatalf("never: %s", what)
}

func (b *bench) code(code string) string {
	b.memory.mu.Lock()
	defer b.memory.mu.Unlock()
	b.memory.codes[code] = b.org
	return code
}

// machineKey is an agent's: its key, and the certificate it has.
type machineKey struct {
	id  string
	key *ecdsa.PrivateKey
	der [][]byte
}

func newKey(t *testing.T) *ecdsa.PrivateKey {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	return key
}

func csr(t *testing.T, key *ecdsa.PrivateKey) []byte {
	t.Helper()
	der, err := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{}, key)
	if err != nil {
		t.Fatal(err)
	}
	return der
}

func (b *bench) dial(who *machineKey) *grpc.ClientConn {
	b.t.Helper()
	config := &tls.Config{RootCAs: b.roots, ServerName: "localhost", MinVersion: tls.VersionTLS13}
	if who != nil {
		config.Certificates = []tls.Certificate{{Certificate: who.der, PrivateKey: who.key}}
	}
	conn, err := grpc.NewClient(b.address, grpc.WithTransportCredentials(credentials.NewTLS(config)))
	if err != nil {
		b.t.Fatal(err)
	}
	b.t.Cleanup(func() { _ = conn.Close() })
	return conn
}

func host() *bridgev1.Host {
	return &bridgev1.Host{
		Hostname: "ACCOUNTS-PC", Os: bridgev1.OperatingSystem_OPERATING_SYSTEM_WINDOWS,
		Architecture: bridgev1.Architecture_ARCHITECTURE_AMD64, OsVersion: "Windows 11 Pro (10.0.26100)",
	}
}

func pairRequest(t *testing.T, key *ecdsa.PrivateKey, code string) *bridgev1.PairRequest {
	t.Helper()
	return &bridgev1.PairRequest{PairingCode: code, CsrDer: csr(t, key), Host: host(), AgentVersion: "1.0.0"}
}

func (b *bench) paired() *machineKey {
	b.t.Helper()
	key := newKey(b.t)
	answer, err := bridgev1.NewPairingServiceClient(b.dial(nil)).Pair(b.t.Context(), pairRequest(b.t, key, b.code("AB23CDEF")))
	if err != nil {
		b.t.Fatal(err)
	}
	return &machineKey{id: answer.GetAgentId(), key: key, der: answer.GetCertificate().GetChainDer()}
}

func hello(held ...*bridgev1.HeldJob) *bridgev1.ConnectRequest {
	return &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_Hello{Hello: &bridgev1.Hello{
		AgentVersion: "1.0.1", Host: host(), HeldJobs: held, Inventory: &bridgev1.Inventory{Resources: []*bridgev1.Resource{{
			ResourceId: "6a1c5f5e-6f0f-4b51-9f0c-0d0c5b0f5a01", Adapter: bridgev1.Adapter_ADAPTER_TALLY, Label: "Tally on this PC",
			State: bridgev1.ResourceState_RESOURCE_STATE_READY,
		}}},
	}}}
}

// agentStream is an agent's end of its connection, whatever carries it.
type agentStream interface {
	Send(*bridgev1.ConnectRequest) error
	Recv() (*bridgev1.ConnectResponse, error)
	CloseSend() error
}

func (b *bench) open(who *machineKey) agentStream {
	b.t.Helper()
	stream, err := bridgev1.NewAgentServiceClient(b.dial(who)).Connect(b.t.Context())
	if err != nil {
		b.t.Fatal(err)
	}
	return stream
}

// connected is a stream past its Welcome.
func (b *bench) connected(who *machineKey, held ...*bridgev1.HeldJob) (agentStream, *bridgev1.Welcome) {
	b.t.Helper()
	stream := b.open(who)
	b.send(stream, hello(held...))
	welcome := b.receive(stream).GetWelcome()
	if welcome == nil {
		b.t.Fatal("no Welcome")
	}
	return stream, welcome
}

func (b *bench) send(stream agentStream, msg *bridgev1.ConnectRequest) {
	b.t.Helper()
	if err := stream.Send(msg); err != nil && !errors.Is(err, io.EOF) { // EOF: the answer says why
		b.t.Fatal(err)
	}
}

func (b *bench) receive(stream agentStream) *bridgev1.ConnectResponse {
	b.t.Helper()
	msg, err := stream.Recv()
	if err != nil {
		b.t.Fatal(err)
	}
	return msg
}

// goodbye waits for the relay's Disconnect, and for the stream to end after it.
func (b *bench) goodbye(stream agentStream) *bridgev1.Disconnect {
	b.t.Helper()
	for {
		msg := b.receive(stream)
		if end := msg.GetDisconnect(); end != nil {
			if _, err := stream.Recv(); !errors.Is(err, io.EOF) {
				b.t.Errorf("after the Disconnect: %v", err)
			}
			return end
		}
	}
}

func heartbeat(jobs uint32) *bridgev1.ConnectRequest {
	return &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_Heartbeat{Heartbeat: &bridgev1.Heartbeat{RunningJobs: jobs}}}
}
