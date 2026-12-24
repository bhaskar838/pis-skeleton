package agent_test

import (
	"context"
	"crypto/tls"
	"errors"
	"io"
	"log/slog"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"google.golang.org/protobuf/types/known/durationpb"
	"google.golang.org/protobuf/types/known/timestamppb"

	"dcs-pis.app/bridge/agent/internal/agent"
	"dcs-pis.app/bridge/agent/internal/link"
	"dcs-pis.app/bridge/agent/internal/relaytest"
	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/spool"
	"dcs-pis.app/bridge/agent/internal/vault"
	"dcs-pis.app/bridge/agent/internal/work"
	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/protocol/jsonlog"
)

const (
	org      = "0b9f2a52-6f4e-4c39-9d5f-8a1d2c3b4e5f"
	otherOrg = "f1e2d3c4-b5a6-4978-8a9b-0c1d2e3f4a5b"
	who      = "7c1e4d80-93a5-4b1e-a0ce-5d6f7a8b9c0d"
	code     = "ABCD2345"
)

var errNetwork = errors.New("no route to host")

// office is DCS and the network between, in memory.
type office struct {
	t  *testing.T
	ca *relaytest.CA

	mu       sync.Mutex
	org      string
	life     time.Duration // of the certificates it signs
	refusal  *bridgev1.PairRefusal
	paired   int
	ways     []link.Way
	dialled  []time.Time
	down     func(way link.Way) error
	shown    []tls.Certificate
	incoming chan *line // connections, for the test to serve
}

func (o *office) Pair(_ context.Context, way link.Way, request *bridgev1.PairRequest) (*bridgev1.PairResponse, error) {
	o.mu.Lock()
	defer o.mu.Unlock()
	if o.down != nil {
		if err := o.down(way); err != nil {
			return nil, err
		}
	}
	if o.refusal != nil || request.GetPairingCode() != code {
		return nil, &link.Refused{Reason: bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_CODE_NOT_VALID}
	}
	o.paired++
	return &bridgev1.PairResponse{
		AgentId: who, OrganisationName: "Shop", Certificate: o.issue(request.GetCsrDer()),
	}, nil
}

func (o *office) issue(csr []byte) *bridgev1.Certificate {
	now := time.Now()
	return o.ca.Issue(o.t, csr, o.org, who, now, now.Add(o.life))
}

func (o *office) Connect(_ context.Context, way link.Way, certificate tls.Certificate) (link.Stream, error) {
	o.mu.Lock()
	o.ways, o.dialled, o.shown = append(o.ways, way), append(o.dialled, time.Now()), append(o.shown, certificate)
	down := o.down
	o.mu.Unlock()
	if down != nil {
		if err := down(way); err != nil {
			return nil, err
		}
	}
	made := &line{
		t: o.t, up: make(chan *bridgev1.ConnectRequest), down: make(chan *bridgev1.ConnectResponse),
		gone: make(chan struct{}), ended: make(chan error, 1),
	}
	select {
	case o.incoming <- made:
		return made, nil
	case <-time.After(time.Minute):
		return nil, errNetwork
	}
}

// line is one connection: a link.Stream at the agent's end, and the test at the relay's.
type line struct {
	t     *testing.T
	up    chan *bridgev1.ConnectRequest
	down  chan *bridgev1.ConnectResponse
	ended chan error // the relay's end
	gone  chan struct{}
	once  sync.Once
}

func (l *line) Send(msg *bridgev1.ConnectRequest) error {
	select {
	case l.up <- msg:
		return nil
	case <-l.gone:
		return io.ErrClosedPipe
	}
}

func (l *line) Recv() (*bridgev1.ConnectResponse, error) {
	select {
	case msg := <-l.down:
		return msg, nil
	case err := <-l.ended:
		return nil, err
	case <-l.gone:
		return nil, io.ErrClosedPipe
	}
}

func (l *line) Close() { l.once.Do(func() { close(l.gone) }) }

// next is the agent's next message, which must keep the protocol.
func (l *line) next() *bridgev1.ConnectRequest {
	l.t.Helper()
	select {
	case msg := <-l.up:
		if err := protocol.Check(msg); err != nil {
			l.t.Fatalf("%v", err)
		}
		return msg
	case <-l.gone:
		l.t.Fatal("the agent hung up")
	case <-time.After(10 * time.Minute):
		l.t.Fatal("the agent says nothing")
	}
	return nil
}

// but is the next message that is not about the agent itself (a heartbeat, its inventory).
func (l *line) but() *bridgev1.ConnectRequest {
	l.t.Helper()
	for late := time.Now().Add(time.Hour); time.Now().Before(late); {
		if msg := l.next(); msg.GetHeartbeat() == nil && msg.GetInventory() == nil {
			return msg
		}
	}
	l.t.Fatal("the agent has nothing to say")
	return nil
}

// offers reads until the agent's inventory is this one resource, in this state.
func (l *line) offers(id, label string, state bridgev1.ResourceState) {
	l.t.Helper()
	for late := time.Now().Add(time.Hour); time.Now().Before(late); {
		all := l.next().GetInventory().GetResources()
		if len(all) == 1 && all[0].GetResourceId() == id && all[0].GetLabel() == label && all[0].GetState() == state {
			return
		}
	}
	l.t.Fatalf("%s is never offered as %s", label, state)
}

// beats reads until a heartbeat says so.
func (l *line) beats(paused bool) {
	l.t.Helper()
	for late := time.Now().Add(time.Hour); time.Now().Before(late); {
		if beat := l.next().GetHeartbeat(); beat != nil && beat.GetPaused() == paused {
			return
		}
	}
	l.t.Fatalf("no heartbeat says paused: %t", paused)
}

// quiet checks that the agent has nothing to say now, but about itself.
func (l *line) quiet(for_ time.Duration) {
	l.t.Helper()
	late := time.After(for_)
	for {
		select {
		case msg := <-l.up:
			if msg.GetHeartbeat() == nil && msg.GetInventory() == nil {
				l.t.Fatalf("the agent sent %v", msg)
			}
		case <-late:
			return
		}
	}
}

// hungUp waits until the agent has closed the connection.
func (l *line) hungUp() {
	l.t.Helper()
	late := time.After(time.Hour)
	for {
		select {
		case <-l.up:
		case <-l.gone:
			return
		case <-late:
			l.t.Fatal("the agent stays")
		}
	}
}

func (l *line) tell(msg *bridgev1.ConnectResponse) {
	l.t.Helper()
	select {
	case l.down <- msg:
	case <-l.gone:
		l.t.Fatal("the agent hung up")
	case <-time.After(time.Minute):
		l.t.Fatal("the agent does not listen")
	}
}

func (l *line) disconnect(reason bridgev1.DisconnectReason, retry time.Duration) {
	l.t.Helper()
	end := &bridgev1.Disconnect{Reason: reason}
	if retry > 0 {
		end.RetryAfter = durationpb.New(retry)
	}
	l.tell(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Disconnect{Disconnect: end}})
}

func (l *line) acknowledge(key spool.Key, next uint64) {
	l.t.Helper()
	l.tell(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_ChunkAck{
		ChunkAck: &bridgev1.ChunkAck{JobId: key.Job, Attempt: key.Attempt, NextIndex: next},
	}})
}

func (l *line) close(key spool.Key) {
	l.t.Helper()
	l.tell(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_JobClosed{
		JobClosed: &bridgev1.JobClosed{JobId: key.Job, Attempt: key.Attempt},
	}})
}

func (l *line) give(job *bridgev1.Job) spool.Key {
	l.t.Helper()
	l.tell(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Job{Job: job}})
	return spool.Key{Job: job.GetJobId(), Attempt: job.GetAttempt()}
}

func policy() *bridgev1.Policy {
	return &bridgev1.Policy{
		HeartbeatEvery: durationpb.New(20 * time.Second), CpuPercent: 20, SpoolMaxBytes: 1 << 30, UnacknowledgedChunks: 2,
		TimeZone: "Asia/Kolkata",
	}
}

func welcome() *bridgev1.ConnectResponse {
	return &bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Welcome{Welcome: &bridgev1.Welcome{
		AgentId: who, OrganisationName: "Shop", Policy: policy(), RelayTime: timestamppb.Now(),
	}}}
}

// machine is a paired machine's agent, running.
type machine struct {
	t       *testing.T
	office  *office
	agent   *agent.Agent
	owner   *settings.Settings
	engine  *work.Engine
	clock   *agent.Clock
	dir     string
	clerk   *clerk
	policed chan *bridgev1.Policy
	updates *updates
	stop    func()
}

// updates is what the agent hears about releases, and has to say.
type updates struct {
	mu      sync.Mutex
	offers  []*bridgev1.UpdateOffer
	steady  int
	status  *bridgev1.UpdateStatus
	changed chan struct{}
}

func (u *updates) Offer(offer *bridgev1.UpdateOffer) {
	u.mu.Lock()
	defer u.mu.Unlock()
	u.offers = append(u.offers, offer)
}

func (u *updates) Status() (*bridgev1.UpdateStatus, <-chan struct{}) {
	u.mu.Lock()
	defer u.mu.Unlock()
	return u.status, u.changed
}

func (u *updates) Steady() { u.mu.Lock(); defer u.mu.Unlock(); u.steady++ }

func (u *updates) say(phase bridgev1.UpdatePhase) {
	u.mu.Lock()
	defer u.mu.Unlock()
	u.status = &bridgev1.UpdateStatus{Version: "1.3.0", Phase: phase}
	close(u.changed)
	u.changed = make(chan struct{})
}

func (u *updates) heard() (last *bridgev1.UpdateOffer, offers, steady int) {
	u.mu.Lock()
	defer u.mu.Unlock()
	if len(u.offers) > 0 {
		last = u.offers[len(u.offers)-1]
	}
	return last, len(u.offers), u.steady
}

// clerk is an adapter that does what a test says.
type clerk struct {
	mu    sync.Mutex
	state bridgev1.ResourceState
	do    func(ctx context.Context, job *bridgev1.Job, out work.Output) (*bridgev1.JobFinished, error)
}

func (*clerk) Kind() bridgev1.Adapter { return bridgev1.Adapter_ADAPTER_TALLY }

func (*clerk) Takes(job *bridgev1.Job) bool { return job.GetListTallyCompanies() != nil }

func (c *clerk) Look(context.Context, settings.Resource) bridgev1.ResourceState {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.state
}

func (c *clerk) is(state bridgev1.ResourceState) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.state = state
}

func (c *clerk) Do(ctx context.Context, _ settings.Resource, job *bridgev1.Job, out work.Output) (*bridgev1.JobFinished, error) {
	return c.do(ctx, job, out)
}

func (*clerk) Form() work.Form { return work.Form{} }

func (*clerk) Offer(map[string]string) (settings.Resource, error) { return settings.Resource{}, nil }

func (*clerk) Place(settings.Resource) string { return "" }

func newOffice(t *testing.T) *office {
	t.Helper()
	return &office{t: t, ca: relaytest.NewCA(t), org: org, life: 30 * 24 * time.Hour, incoming: make(chan *line)}
}

// newMachine starts the agent of the machine whose files are in dir.
func newMachine(t *testing.T, o *office, dir string, kept spool.Spool) *machine {
	t.Helper()
	files, err := vault.Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	owner, err := settings.Open(files)
	if err != nil {
		t.Fatal(err)
	}
	m := &machine{
		t: t, office: o, owner: owner, clock: &agent.Clock{}, dir: dir, policed: make(chan *bridgev1.Policy, 10),
		clerk:   &clerk{state: bridgev1.ResourceState_RESOURCE_STATE_READY},
		updates: &updates{changed: make(chan struct{})},
	}
	log := jsonlog.New(io.Discard, "test", slog.LevelInfo)
	offers := func(id string) (settings.Resource, bool) { values, _ := owner.Now(); return values.Find(id) }
	if m.engine, err = work.NewEngine(kept, []work.Adapter{m.clerk}, offers, nil, m.clock.Now, log); err != nil {
		t.Fatal(err)
	}
	if m.agent, err = agent.New(agent.Options{
		Relay: o, Files: files, Settings: owner, Engine: m.engine, Adapters: []work.Adapter{m.clerk}, Clock: m.clock,
		Host: &bridgev1.Host{
			Hostname: "PC", Os: bridgev1.OperatingSystem_OPERATING_SYSTEM_WINDOWS,
			Architecture: bridgev1.Architecture_ARCHITECTURE_AMD64,
		},
		Version: "1.2.3", Log: log, Policy: func(p *bridgev1.Policy) { m.policed <- p }, Updates: m.updates,
	}); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	ran := make(chan struct{})
	go func() { defer close(ran); m.agent.Run(ctx) }()
	m.stop = sync.OnceFunc(func() { cancel(); <-ran; m.engine.Stop() })
	return m
}

// paired is a new machine that has just been paired.
func paired(t *testing.T) *machine {
	t.Helper()
	m := newMachine(t, newOffice(t), t.TempDir(), spool.NewMemory(1<<30))
	t.Cleanup(m.stop)
	if err := m.agent.Pair(t.Context(), code); err != nil {
		t.Fatal(err)
	}
	return m
}

func (m *machine) allow(label string) string {
	m.t.Helper()
	id, err := m.owner.Allow(settings.Resource{Adapter: bridgev1.Adapter_ADAPTER_TALLY, Label: label, Reach: []byte(`{}`)})
	if err != nil {
		m.t.Fatal(err)
	}
	return id
}

// call is the agent's next connection.
func (m *machine) call() *line {
	m.t.Helper()
	select {
	case made := <-m.office.incoming:
		return made
	case <-time.After(24 * time.Hour):
		m.t.Fatal("the agent does not call")
		return nil
	}
}

// welcomed is the next connection after its first words.
func (m *machine) welcomed() (*line, *bridgev1.Hello) {
	m.t.Helper()
	l := m.call()
	hello := l.next().GetHello()
	if hello == nil {
		m.t.Fatal("no Hello")
	}
	l.tell(welcome())
	if l.next().GetHeartbeat() == nil {
		m.t.Fatal("no heartbeat after Welcome")
	}
	synctest.Wait()
	return l, hello
}

func (m *machine) stands(state agent.State, problem agent.Problem) {
	m.t.Helper()
	synctest.Wait()
	if now := m.agent.Status(); now.State != state || now.Problem != problem {
		m.t.Errorf("the agent stands %s (%s), not %s (%s)", now.State, now.Problem, state, problem)
	}
}
