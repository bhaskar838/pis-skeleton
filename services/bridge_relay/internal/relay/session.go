package relay

import (
	"context"
	"crypto/x509"
	"errors"
	"io"
	"log/slog"
	"net/netip"
	"regexp"
	"slices"
	"time"

	"github.com/google/uuid"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/durationpb"
	"google.golang.org/protobuf/types/known/timestamppb"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/protocol/jsonlog"
	"dcs-pis.app/bridge/relay/internal/ca"
	"dcs-pis.app/bridge/relay/internal/identity"
	"dcs-pis.app/bridge/relay/internal/settings"
	"dcs-pis.app/bridge/relay/internal/store"
)

const (
	unacknowledgedChunks = 8 // 16 MiB on their way at most
	// What an agent says about itself (heartbeats, inventories, renewals) costs the Control DB a write and KMS a
	// signature: a few at once, then one every second and a half on average. A renewal costs ten.
	sayingsAtOnce  = 30
	sayingEvery    = 1500 * time.Millisecond
	renewalSayings = 10

	suspendedRetry = time.Hour
)

// Stream is an agent's connection: gRPC's, or a WebSocket that carries the same messages.
type Stream interface {
	Recv() (*bridgev1.ConnectRequest, error)
	Send(*bridgev1.ConnectResponse) error
}

// Connect is an agent's one connection.
func (r *Relay) Connect(stream grpc.BidiStreamingServer[bridgev1.ConnectRequest, bridgev1.ConnectResponse]) error {
	address, shown, err := caller(stream.Context())
	if err != nil {
		return err
	}
	return r.agent(stream.Context(), stream, address, shown)
}

// agent serves one connection until ctx ends, on the certificate it showed (nil: none).
func (r *Relay) agent(ctx context.Context, stream Stream, address netip.Addr, shown *x509.Certificate) error {
	if shown == nil {
		return status.Error(codes.Unauthenticated, "connect with the agent's certificate")
	}
	who, err := identity.FromCertificate(shown)
	if err != nil {
		return status.Error(codes.Unauthenticated, "connect with the agent's certificate")
	}
	id, err := uuid.NewRandom()
	if err != nil {
		return status.Error(codes.Internal, "internal error")
	}
	s := &session{
		relay: r, stream: stream, who: who, id: id, address: address, fingerprint: ca.Fingerprint(shown.Raw),
		until: shown.NotAfter, doubted: make(chan struct{}, 1), sayings: sayingsAtOnce, saidAt: time.Now(),
		jobs: map[uuid.UUID]*running{},
		log:  r.log.With(slog.String(jsonlog.OrgID, who.Org.String()), slog.String("agent_id", who.ID.String())),
	}
	return s.serve(ctx)
}

type session struct {
	relay       *Relay
	stream      Stream
	who         identity.Agent
	id          uuid.UUID // bridge_agent.connection_id while this is the agent's connection
	address     netip.Addr
	fingerprint []byte
	host        *bridgev1.Host // as it said Hello
	version     string
	until       time.Time // the certificate's end is the connection's
	log         *slog.Logger

	doubted chan struct{} // the agent's row or a job of it changed: ask how this connection stands and what waits

	organisation store.Organisation
	policy       *bridgev1.Policy
	offered      *bridgev1.UpdateOffer // that the agent has over this connection

	jobs   map[uuid.UUID]*running // that the agent has
	taking bool                   // its last heartbeat said it takes jobs
	owed   bool                   // what waits could not be asked: ask with the next heartbeat

	sayings float64
	saidAt  time.Time
}

func (s *session) doubt() {
	select {
	case s.doubted <- struct{}{}:
	default: // already to be asked
	}
}

// ended is the relay ending a stream on purpose: it says so first.
type ended struct {
	reason     bridgev1.DisconnectReason
	retryAfter time.Duration
}

func (e *ended) Error() string { return e.reason.String() }

var (
	errProtocol = &ended{reason: bridgev1.DisconnectReason_DISCONNECT_REASON_PROTOCOL_ERROR}
	errRevoked  = &ended{reason: bridgev1.DisconnectReason_DISCONNECT_REASON_REVOKED}
	errReplaced = &ended{reason: bridgev1.DisconnectReason_DISCONNECT_REASON_REPLACED}
	errInactive = &ended{
		reason:     bridgev1.DisconnectReason_DISCONNECT_REASON_ORGANISATION_NOT_ACTIVE,
		retryAfter: suspendedRetry,
	}
)

func drained() error {
	return &ended{bridgev1.DisconnectReason_DISCONNECT_REASON_DRAINING, soon(time.Second, 10*time.Second)}
}

func (s *session) serve(ctx context.Context) error {
	err := s.run(ctx)
	var end *ended
	if errors.As(err, &end) {
		s.log.InfoContext(ctx, "disconnected", slog.String("reason", end.reason.String()))
		goodbye := &bridgev1.Disconnect{Reason: end.reason}
		if end.retryAfter > 0 {
			goodbye.RetryAfter = durationpb.New(end.retryAfter)
		}
		return s.write(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Disconnect{Disconnect: goodbye}})
	}
	return err
}

type received struct {
	msg *bridgev1.ConnectRequest
	err error
}

// read hands over what arrives, until ctx ends (as it does when the call returns).
func (s *session) read(ctx context.Context, into chan<- received) {
	for {
		msg, err := s.stream.Recv()
		select {
		case into <- received{msg, err}:
		case <-ctx.Done():
			return
		}
		if err != nil {
			return
		}
	}
}

func (s *session) run(ctx context.Context) error {
	r := s.relay
	incoming := make(chan received)
	go s.read(ctx, incoming)

	hello, err := s.greeting(ctx, incoming)
	if err != nil {
		return err
	}
	// Registered before it is attached: a revocation between the two is asked about right after.
	r.sessions.add(s)
	defer r.sessions.remove(s)
	if err := s.attach(ctx, hello); err != nil {
		return err
	}
	defer s.detach(ctx)
	if err := s.welcome(ctx, hello); err != nil {
		return err
	}

	silence := time.NewTimer(silentBeats * r.timings.Heartbeat)
	defer silence.Stop()
	expiry := time.NewTimer(time.Until(s.until))
	defer expiry.Stop()
	look := time.NewTicker(r.timings.Policy)
	defer look.Stop()
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-r.draining:
			return drained()
		case <-s.doubted:
			standing, err := s.use(ctx, func(ctx context.Context) (store.Standing, error) {
				return r.store.Standing(ctx, s.who, s.id)
			})
			if err != nil { // the Control DB is away: the stream goes on
				s.owed = true
			} else if err := s.stand(standing, nil); err != nil {
				return err
			} else if err := s.dispatch(ctx); err != nil {
				return err
			}
		case <-look.C:
			if err := s.sendPolicy(ctx); err != nil {
				return err
			}
			if err := s.offerUpdate(ctx); err != nil {
				return err
			}
		case <-silence.C:
			return status.Error(codes.DeadlineExceeded, "the agent is silent")
		case <-expiry.C:
			return status.Error(codes.Unauthenticated, "the certificate has expired")
		case next := <-incoming:
			if errors.Is(next.err, io.EOF) {
				return nil
			} else if next.err != nil {
				return next.err
			}
			silence.Reset(silentBeats * r.timings.Heartbeat)
			if err := s.handle(ctx, next.msg); err != nil {
				return err
			}
		}
	}
}

// greeting waits for the first message, a Hello.
func (s *session) greeting(ctx context.Context, incoming <-chan received) (*bridgev1.Hello, error) {
	late := time.NewTimer(s.relay.timings.Hello)
	defer late.Stop()
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-s.relay.draining:
		return nil, drained()
	case <-late.C:
		return nil, status.Error(codes.DeadlineExceeded, "no Hello")
	case first := <-incoming:
		if first.err != nil {
			return nil, first.err
		}
		if err := protocol.Check(first.msg); err != nil {
			s.log.WarnContext(ctx, "a Hello breaks the protocol", slog.Any("error", err))
			return nil, errProtocol
		}
		hello := first.msg.GetHello()
		if hello == nil {
			return nil, errProtocol
		}
		return hello, nil
	}
}

func (s *session) attach(ctx context.Context, hello *bridgev1.Hello) error {
	s.host, s.version = hello.GetHost(), hello.GetAgentVersion()
	standing, err := s.use(ctx, func(ctx context.Context) (standing store.Standing, err error) {
		s.organisation, standing, err = s.relay.store.Attach(ctx, s.who, s.id, s.fingerprint, s.address,
			machine(hello.GetHost(), hello.GetAgentVersion()), resources(hello.GetInventory()))
		return standing, err
	})
	if err != nil { // not known to be this agent's connection: it is not served
		return errAway
	}
	if err := s.stand(standing, nil); err != nil {
		return err
	}
	s.log = s.log.With(slog.String(jsonlog.TenantID, s.organisation.TenantID))
	s.log.InfoContext(ctx, "connected", slog.String("version", hello.GetAgentVersion()),
		slog.Int("resources", len(hello.GetInventory().GetResources())))
	return nil
}

func (s *session) detach(ctx context.Context) {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), s.relay.timings.Store)
	defer cancel()
	if err := s.relay.store.Detach(ctx, s.who, s.id); err != nil { // it goes offline by the clock then
		s.log.WarnContext(ctx, "a connection's end was not kept", slog.Any("error", err))
	}
}

func (s *session) welcome(ctx context.Context, hello *bridgev1.Hello) error {
	s.policy = s.policyNow(ctx)
	if err := s.send(ctx, &bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Welcome{Welcome: &bridgev1.Welcome{
		AgentId: s.who.ID.String(), OrganisationName: clip(s.organisation.Name), Policy: s.policy,
		RelayTime: timestamppb.Now(),
	}}}); err != nil {
		return err
	}
	if err := s.resume(ctx, hello.GetHeldJobs()); err != nil {
		return err
	}
	return s.offerUpdate(ctx)
}

// use runs one use of the store in its own time.
func (s *session) use(ctx context.Context, do func(context.Context) (store.Standing, error)) (store.Standing, error) {
	ctx, cancel := context.WithTimeout(ctx, s.relay.timings.Store)
	defer cancel()
	standing, err := do(ctx)
	if err != nil && ctx.Err() == nil {
		s.log.WarnContext(ctx, "the Control DB did not answer", slog.Any("error", err))
	}
	return standing, err
}

// stand ends the connection when it is no longer the agent's. While the Control DB is away it goes on: when the relay
// hears from it again, every connection is asked about.
func (s *session) stand(standing store.Standing, err error) error {
	if err != nil {
		return nil //nolint:nilerr // logged by use
	}
	switch standing {
	case store.Current:
		return nil
	case store.Replaced:
		return errReplaced
	case store.Suspended:
		return errInactive
	default:
		return errRevoked
	}
}

func (s *session) send(ctx context.Context, msg *bridgev1.ConnectResponse) error {
	if err := protocol.Check(msg); err != nil {
		s.log.ErrorContext(ctx, "the relay's own message breaks the protocol", slog.Any("error", err))
		return status.Error(codes.Internal, "internal error")
	}
	return s.write(msg)
}

// write gives up on an agent that does not read: a session that waits for it would hear nothing else, a revocation
// neither. The stream ends when the call returns, and with it the write.
func (s *session) write(msg *bridgev1.ConnectResponse) error {
	written := make(chan error, 1)
	go func() { written <- s.stream.Send(msg) }()
	late := time.NewTimer(s.relay.timings.Store)
	defer late.Stop()
	select {
	case err := <-written:
		return err
	case <-late.C:
		return status.Error(codes.DeadlineExceeded, "the agent does not read")
	}
}

// say spends the agent's allowance for messages about itself.
func (s *session) say(cost float64) bool {
	now := time.Now()
	s.sayings = min(sayingsAtOnce, s.sayings+now.Sub(s.saidAt).Seconds()/sayingEvery.Seconds())
	s.saidAt = now
	if s.sayings < cost {
		return false
	}
	s.sayings -= cost
	return true
}

func (s *session) handle(ctx context.Context, msg *bridgev1.ConnectRequest) error {
	if msg.GetMessage() == nil && protocol.HasUnknown(msg) {
		return nil // a newer agent's message, which an older relay may ignore
	}
	if err := protocol.Check(msg); err != nil {
		s.log.WarnContext(ctx, "a message breaks the protocol", slog.Any("error", err))
		return errProtocol
	}
	switch m := msg.GetMessage().(type) {
	case *bridgev1.ConnectRequest_Heartbeat:
		if !s.say(1) {
			return errProtocol
		}
		return s.beat(ctx, store.Beat{
			Paused: m.Heartbeat.GetPaused(), RunningJobs: m.Heartbeat.GetRunningJobs(), SpoolBytes: m.Heartbeat.GetSpoolBytes(),
		})
	case *bridgev1.ConnectRequest_Inventory:
		if !s.say(1) {
			return errProtocol
		}
		return s.stand(s.use(ctx, func(ctx context.Context) (store.Standing, error) {
			return s.relay.store.Offered(ctx, s.who, s.id, resources(m.Inventory))
		}))
	case *bridgev1.ConnectRequest_RenewCertificate:
		if !s.say(renewalSayings) {
			return errProtocol
		}
		return s.renew(ctx, m.RenewCertificate.GetCsrDer())
	case *bridgev1.ConnectRequest_JobAccepted:
		return s.accepted(ctx, m.JobAccepted)
	case *bridgev1.ConnectRequest_Chunk:
		return s.chunk(ctx, m.Chunk)
	case *bridgev1.ConnectRequest_JobFinished:
		return s.finished(ctx, m.JobFinished)
	case *bridgev1.ConnectRequest_UpdateStatus:
		if !s.say(1) {
			return errProtocol
		}
		return s.updating(ctx, m.UpdateStatus)
	default: // a second Hello
		return errProtocol
	}
}

// beat keeps a heartbeat. An agent that begins to take jobs gets those that wait.
func (s *session) beat(ctx context.Context, beat store.Beat) error {
	s.owed = s.owed || (!beat.Paused && !s.taking)
	s.taking = !beat.Paused
	standing, err := s.use(ctx, func(ctx context.Context) (store.Standing, error) {
		return s.relay.store.Heard(ctx, s.who, s.id, beat)
	})
	if err != nil {
		return nil //nolint:nilerr // logged by use; the next heartbeat asks again
	}
	if err := s.stand(standing, nil); err != nil || !s.owed {
		return err
	}
	return s.dispatch(ctx)
}

// renew signs the agent's next certificate. It is kept before it is sent: an agent never holds one DCS does not know.
func (s *session) renew(ctx context.Context, request []byte) error {
	if _, err := ca.CheckRequest(request); err != nil {
		return errProtocol
	}
	var issued ca.Issued
	standing, err := s.use(ctx, func(ctx context.Context) (standing store.Standing, err error) {
		if issued, err = s.relay.ca.Issue(request, s.who, s.relay.panel.Now(ctx).CertificateLife); err != nil {
			return standing, err
		}
		return s.relay.store.Renewed(ctx, s.who, s.id, issued, s.address)
	})
	if err != nil {
		return nil //nolint:nilerr // logged by use; the agent asks again long before its certificate ends
	}
	if err := s.stand(standing, nil); err != nil {
		return err
	}
	s.log.InfoContext(ctx, "certificate renewed", slog.Time("not_after", issued.NotAfter))
	return s.send(ctx, &bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Certificate{Certificate: certificate(issued)}})
}

// sendPolicy sends the policy again when an operator has changed it.
func (s *session) sendPolicy(ctx context.Context) error {
	policy := s.policyNow(ctx)
	if proto.Equal(policy, s.policy) {
		return nil
	}
	s.policy = policy
	return s.send(ctx, &bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Policy{Policy: policy}})
}

func (s *session) policyNow(ctx context.Context) *bridgev1.Policy {
	ctx, cancel := context.WithTimeout(ctx, s.relay.timings.Store)
	defer cancel()
	return policy(s.relay.panel.Now(ctx), s.organisation.TimeZone, s.relay.timings.Heartbeat)
}

// zone is what the contract takes for a time zone's name.
var zone = regexp.MustCompile(`^[A-Za-z0-9_+-]{1,32}(/[A-Za-z0-9_+-]{1,32}){0,2}$`)

var everyDay = []bridgev1.Weekday{
	bridgev1.Weekday_WEEKDAY_MONDAY, bridgev1.Weekday_WEEKDAY_TUESDAY, bridgev1.Weekday_WEEKDAY_WEDNESDAY,
	bridgev1.Weekday_WEEKDAY_THURSDAY, bridgev1.Weekday_WEEKDAY_FRIDAY, bridgev1.Weekday_WEEKDAY_SATURDAY,
	bridgev1.Weekday_WEEKDAY_SUNDAY,
}

func policy(values settings.Values, timeZone string, heartbeat time.Duration) *bridgev1.Policy {
	if !zone.MatchString(timeZone) {
		timeZone = "UTC"
	}
	p := &bridgev1.Policy{
		HeartbeatEvery: durationpb.New(heartbeat), CpuPercent: values.CPUPercent, SpoolMaxBytes: values.SpoolMaxBytes,
		UnacknowledgedChunks: unacknowledgedChunks, TimeZone: timeZone,
		UpdateTrial: durationpb.New(values.UpdateTrial), UpdatePatience: durationpb.New(values.UpdatePatience),
	}
	if values.UpdateStart != values.UpdateEnd {
		p.MaintenanceWindow = &bridgev1.Hours{Days: everyDay, StartMinute: values.UpdateStart, EndMinute: values.UpdateEnd}
	}
	if len(values.BusinessDays) > 0 && values.BusinessStart != values.BusinessEnd {
		p.BusinessHours = []*bridgev1.Hours{{
			Days: slices.Clone(values.BusinessDays), StartMinute: values.BusinessStart, EndMinute: values.BusinessEnd,
		}}
	}
	return p
}
