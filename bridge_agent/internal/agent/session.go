package agent

import (
	"context"
	"errors"
	"log/slog"
	"time"

	"google.golang.org/protobuf/proto"

	"dcs-pis.app/bridge/agent/internal/identity"
	"dcs-pis.app/bridge/agent/internal/link"
	"dcs-pis.app/bridge/agent/internal/spool"
	"dcs-pis.app/bridge/agent/internal/work"
	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	welcomeIn      = 30 * time.Second
	inventoryEvery = 10 * time.Second // at most
	renewEvery     = time.Hour        // between tries, while the relay does not answer one
	lastWords      = 5 * time.Second  // for the relay's reason, after a message could not be sent
	steadyAfter    = 30 * time.Second // the relay has taken a second heartbeat by then: this agent works
)

var (
	errRenewed    = errors.New("connecting again with the next certificate")
	errPairedAnew = errors.New("this machine was paired again")
	errNoWelcome  = errors.New("the relay did not answer")
	errBroken     = errors.New("the relay's message breaks the protocol")
)

// disconnected is the relay ending the connection on purpose.
type disconnected struct {
	reason     bridgev1.DisconnectReason
	retryAfter time.Duration
}

func (e *disconnected) Error() string { return "the relay ended the connection: " + e.reason.String() }

// sending is how far a job's output has gone over this connection.
type sending struct {
	settled        bool // the relay has said how far it has the job
	next, answered uint64
	finished       bool
}

// session is one connection. Its loop is the only one that touches it.
type session struct {
	agent  *Agent
	who    *identity.Identity
	stream link.Stream

	welcomed bool
	policy   *bridgev1.Policy
	control  []*bridgev1.ConnectRequest // before any piece
	jobs     map[spool.Key]*sending
	standing []work.Standing
	loaded   *loaded

	offered   *bridgev1.Inventory // as the relay has it
	offeredAt time.Time
	paused    bool            // as the relay has it
	decided   <-chan struct{} // closes when the owner has changed something since it was last looked at
	looked    <-chan struct{} // closes when a resource's state has changed since
	updated   <-chan struct{} // closes when there is something else to say about a release
	request   *identity.Request
	renewed   bool
}

// loaded is the piece to send next, read once.
type loaded struct {
	key   spool.Key
	index uint64
	msg   *bridgev1.ConnectRequest
}

type received struct {
	msg *bridgev1.ConnectResponse
	err error
}

// connect is one connection, from Hello to its end. changed closes when the machine is no longer who.
func (a *Agent) connect(ctx context.Context, who *identity.Identity, changed <-chan struct{}) (welcomed bool, err error) {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	a.mu.Lock()
	way := a.way
	a.mu.Unlock()
	stream, err := a.Relay.Connect(ctx, way, who.Certificate())
	if err != nil {
		return false, err
	}
	defer stream.Close()
	defer a.Updates.Offer(nil)
	s := &session{agent: a, who: who, stream: stream, jobs: map[spool.Key]*sending{}}
	err = s.run(ctx, changed)
	return s.welcomed, err
}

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

// write sends one message at a time. A full one takes minutes on a slow line, and the loop must not wait for it.
func (s *session) write(ctx context.Context, from <-chan *bridgev1.ConnectRequest, failed chan<- error) {
	for {
		select {
		case <-ctx.Done():
			return
		case msg := <-from:
			if err := s.stream.Send(msg); err != nil {
				failed <- err
				return
			}
		}
	}
}

func (s *session) run(ctx context.Context, changed <-chan struct{}) error {
	a := s.agent
	incoming, outgoing, failed := make(chan received), make(chan *bridgev1.ConnectRequest), make(chan error, 1)
	if err := s.hello(); err != nil {
		return err
	}
	go s.read(ctx, incoming)
	go s.write(ctx, outgoing, failed)

	late := time.NewTimer(welcomeIn)
	defer late.Stop()
	beat := time.NewTicker(time.Hour) // the policy says how often
	defer beat.Stop()
	renew := time.NewTimer(time.Hour)
	defer renew.Stop()
	steady := time.NewTimer(time.Hour)
	defer steady.Stop()
	for {
		next, sent, err := s.next()
		if err != nil {
			return err
		}
		out := outgoing
		if next == nil {
			out = nil
			if s.renewed && len(s.standing) == 0 {
				return errRenewed
			}
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-changed:
			return errPairedAnew
		case <-late.C:
			return errNoWelcome
		case out <- next:
			sent()
		case err := <-failed: // the relay's own reason, if it gave one, is on its way
			return s.lastWord(ctx, incoming, err)
		case got := <-incoming:
			if got.err != nil {
				return got.err
			}
			was := s.policy
			if err := s.handle(ctx, got.msg); err != nil {
				return err
			}
			if s.welcomed && was == nil {
				late.Stop()
				steady.Reset(steadyAfter)
				renew.Reset(max(0, s.who.RenewAt().Sub(a.Clock.Now())))
			}
			if s.policy != was {
				beat.Reset(s.policy.GetHeartbeatEvery().AsDuration())
			}
		case <-beat.C:
			s.beat()
			s.offer(true)
		case <-steady.C:
			if s.welcomed {
				a.Updates.Steady()
			}
		case <-renew.C:
			if err := s.renew(ctx); err != nil {
				return err
			}
			renew.Reset(renewEvery)
		case <-a.Engine.Changed():
			if err := s.refresh(); err != nil {
				return err
			}
		case <-s.once(s.decided):
			values, decided := a.Settings.Now()
			s.decided = decided
			if values.Paused != s.paused {
				s.beat()
			}
			s.offer(false)
		case <-s.once(s.looked):
			values, _ := a.Settings.Now()
			_, s.looked = a.looks.inventory(values)
			s.offer(false)
		case <-s.once(s.updated):
			s.update()
		}
	}
}

// lastWord is why the relay ended a connection that a message could not be sent on, if it said so.
func (s *session) lastWord(ctx context.Context, incoming <-chan received, unsent error) error {
	late := time.NewTimer(lastWords)
	defer late.Stop()
	for {
		select {
		case last := <-incoming:
			if last.err != nil {
				return last.err
			} else if end := last.msg.GetDisconnect(); end != nil && protocol.Check(end) == nil {
				return goodbye(end)
			}
		case <-late.C:
			return unsent
		case <-ctx.Done():
			return ctx.Err()
		}
	}
}

// once is nothing to wait for before the relay's Welcome.
func (s *session) once(changed <-chan struct{}) <-chan struct{} {
	if !s.welcomed {
		return nil
	}
	return changed
}

func (s *session) say(msg *bridgev1.ConnectRequest) { s.control = append(s.control, msg) }

// sayNow is say for what is only true now: on a line that is slow it takes the place of the last one, if that has not
// gone yet.
func (s *session) sayNow(msg *bridgev1.ConnectRequest) {
	for i, waiting := range s.control {
		if (msg.GetHeartbeat() != nil && waiting.GetHeartbeat() != nil) ||
			(msg.GetInventory() != nil && waiting.GetInventory() != nil) ||
			(msg.GetUpdateStatus() != nil && waiting.GetUpdateStatus() != nil) {
			s.control[i] = msg
			return
		}
	}
	s.say(msg)
}

func (s *session) refresh() (err error) {
	s.standing, err = s.agent.Engine.Jobs()
	return err
}

func (s *session) hello() error {
	if err := s.refresh(); err != nil {
		return err
	}
	a := s.agent
	values, decided := a.Settings.Now()
	s.decided = decided
	s.offered, s.looked = a.looks.inventory(values)
	s.offeredAt = time.Now()
	hello := &bridgev1.Hello{ProtocolMinor: protocol.Minor, AgentVersion: a.Version, Host: a.Host, Inventory: s.offered}
	for _, job := range s.standing {
		hello.HeldJobs = append(hello.HeldJobs, &bridgev1.HeldJob{JobId: job.Job, Attempt: job.Attempt})
		s.jobs[job.Key] = &sending{}
	}
	msg := &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_Hello{Hello: hello}}
	if err := protocol.Check(msg); err != nil {
		return err
	}
	s.say(msg)
	return nil
}

func (s *session) beat() {
	if !s.welcomed {
		return
	}
	values, _ := s.agent.Settings.Now()
	running, waiting := s.agent.Engine.Doing()
	s.paused = values.Paused
	s.sayNow(&bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_Heartbeat{
		Heartbeat: &bridgev1.Heartbeat{Paused: values.Paused, RunningJobs: running, SpoolBytes: waiting},
	}})
}

// offer sends the inventory when it is not what the relay has. Changes close together wait for the next heartbeat.
func (s *session) offer(always bool) {
	if !s.welcomed || (!always && time.Since(s.offeredAt) < inventoryEvery) {
		return
	}
	values, _ := s.agent.Settings.Now()
	now, _ := s.agent.looks.inventory(values)
	if proto.Equal(now, s.offered) {
		return
	}
	s.offered, s.offeredAt = now, time.Now()
	s.sayNow(&bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_Inventory{Inventory: now}})
}

// update says how this agent stands with a release.
func (s *session) update() {
	status, changed := s.agent.Updates.Status()
	s.updated = changed
	if status != nil {
		s.sayNow(&bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_UpdateStatus{UpdateStatus: status}})
	}
}

func (s *session) renew(ctx context.Context) error {
	if !s.welcomed || s.renewed {
		return nil
	}
	request, err := identity.NewRequest()
	if err != nil {
		s.agent.Log.ErrorContext(ctx, "no next key", slog.Any("error", err))
		return nil // tried again
	}
	s.request = request
	s.say(&bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_RenewCertificate{
		RenewCertificate: &bridgev1.RenewCertificate{CsrDer: request.CSR},
	}})
	return nil
}

// next is what to send now, and what to do once it is on its way: nil for nothing.
func (s *session) next() (*bridgev1.ConnectRequest, func(), error) {
	if len(s.control) > 0 {
		return s.control[0], func() { s.control = s.control[1:] }, nil
	}
	if !s.welcomed {
		return nil, nil, nil
	}
	flying := uint64(0)
	for _, job := range s.jobs {
		flying += job.next - job.answered
	}
	for _, job := range s.standing {
		gone := s.jobs[job.Key]
		switch {
		case gone == nil || !gone.settled:
		case gone.next < job.Produced:
			if flying >= uint64(s.policy.GetUnacknowledgedChunks()) {
				continue
			}
			msg, err := s.piece(job.Key, gone.next)
			if err != nil { // it can never be sent: the next connection does not name the job, and DCS starts it over
				return nil, nil, errors.Join(err, s.agent.Engine.Drop(job.Key))
			}
			return msg, func() { gone.next++; s.loaded = nil }, nil
		case job.Finished != nil && !gone.finished && gone.answered == job.Finished.GetChunkCount():
			return &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_JobFinished{JobFinished: job.Finished}},
				func() { gone.finished = true }, nil
		}
	}
	return nil, nil, nil
}

func (s *session) piece(key spool.Key, index uint64) (*bridgev1.ConnectRequest, error) {
	if s.loaded == nil || s.loaded.key != key || s.loaded.index != index {
		piece, err := s.agent.Engine.Piece(key, index)
		if err != nil {
			return nil, err
		}
		s.loaded = &loaded{key: key, index: index, msg: &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_Chunk{
			Chunk: &bridgev1.Chunk{
				JobId: key.Job, Attempt: key.Attempt, Index: index, Compression: piece.Compression, Data: piece.Data,
				Sha256: piece.SHA256,
			},
		}}}
	}
	return s.loaded.msg, nil
}

func (s *session) handle(ctx context.Context, msg *bridgev1.ConnectResponse) error {
	if msg.GetMessage() == nil && protocol.HasUnknown(msg) {
		return nil // a newer relay's message, which an older agent may ignore
	}
	if job := msg.GetJob(); job != nil && s.welcomed {
		return s.job(ctx, job) // one that breaks the rules is answered
	}
	if err := protocol.Check(msg); err != nil {
		s.agent.Log.ErrorContext(ctx, "the relay's message breaks the protocol", slog.Any("error", err))
		return errBroken
	}
	if end := msg.GetDisconnect(); end != nil {
		return goodbye(end)
	}
	if welcome := msg.GetWelcome(); welcome != nil && !s.welcomed {
		return s.welcome(ctx, welcome)
	} else if welcome != nil || !s.welcomed {
		return errBroken
	}
	switch m := msg.GetMessage().(type) {
	case *bridgev1.ConnectResponse_Policy:
		s.apply(m.Policy)
	case *bridgev1.ConnectResponse_ChunkAck:
		return s.acknowledged(spool.Key{Job: m.ChunkAck.GetJobId(), Attempt: m.ChunkAck.GetAttempt()}, m.ChunkAck.GetNextIndex())
	case *bridgev1.ConnectResponse_CancelJob:
		return s.drop(spool.Key{Job: m.CancelJob.GetJobId(), Attempt: m.CancelJob.GetAttempt()})
	case *bridgev1.ConnectResponse_JobClosed:
		return s.drop(spool.Key{Job: m.JobClosed.GetJobId(), Attempt: m.JobClosed.GetAttempt()})
	case *bridgev1.ConnectResponse_Certificate:
		return s.certificate(ctx, m.Certificate)
	case *bridgev1.ConnectResponse_UpdateOffer:
		s.agent.Updates.Offer(m.UpdateOffer)
	case *bridgev1.ConnectResponse_WithdrawUpdate:
		s.agent.Updates.Offer(nil)
	}
	return nil
}

func goodbye(end *bridgev1.Disconnect) error {
	return &disconnected{reason: end.GetReason(), retryAfter: end.GetRetryAfter().AsDuration()}
}

func (s *session) welcome(ctx context.Context, welcome *bridgev1.Welcome) error {
	if welcome.GetAgentId() != s.who.AgentID {
		return errBroken
	}
	a := s.agent
	a.Clock.set(welcome.GetRelayTime().AsTime())
	s.welcomed = true
	s.apply(welcome.GetPolicy())
	if name := welcome.GetOrganisationName(); name != s.who.Organisation { // the owner renamed it
		named := *s.who
		named.Organisation = name
		if err := named.Keep(a.Files); err != nil {
			return err
		}
		s.who = &named
		a.renewed(s.who)
	}
	a.stands(Connected, NoProblem, time.Time{})
	a.mu.Lock()
	way := a.way
	a.mu.Unlock()
	a.Log.InfoContext(ctx, "connected", slog.String("agent_id", s.who.AgentID), slog.String("way", way.String()),
		slog.Int("held_jobs", len(s.standing)))
	s.beat()
	s.update()
	return nil
}

func (s *session) apply(policy *bridgev1.Policy) {
	s.policy = policy
	s.agent.Engine.Limit(policy.GetSpoolMaxBytes())
	if s.agent.Policy != nil {
		s.agent.Policy(policy)
	}
}

func (s *session) job(ctx context.Context, job *bridgev1.Job) error {
	about := &bridgev1.JobAccepted{JobId: job.GetJobId(), Attempt: job.GetAttempt()}
	accepted := &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_JobAccepted{JobAccepted: about}}
	if protocol.Check(accepted) != nil { // not even its name can be answered
		return errBroken
	}
	if err := s.agent.Engine.Give(job); err != nil { //nolint:contextcheck // a job outlives the connection it came over
		s.agent.Log.ErrorContext(ctx, "a job was not kept", slog.String("job_id", job.GetJobId()), slog.Any("error", err))
		return err // the next connection does not name it, and DCS sends it again
	}
	s.say(accepted)
	key := spool.Key{Job: job.GetJobId(), Attempt: job.GetAttempt()}
	for other := range s.jobs {
		if other.Job == key.Job {
			delete(s.jobs, other)
		}
	}
	s.jobs[key] = &sending{settled: true}
	return s.refresh()
}

// acknowledged goes on from what DCS has.
func (s *session) acknowledged(key spool.Key, next uint64) error {
	job := s.jobs[key]
	if job == nil {
		return nil // dropped here while this was on its way
	}
	for _, standing := range s.standing {
		if standing.Key == key && next > standing.Produced {
			return s.drop(key) // DCS has pieces this machine never read: it starts over with the next attempt
		}
	}
	if !job.settled {
		job.settled, job.next = true, next
	}
	job.answered = max(job.answered, next)
	job.next = max(job.next, job.answered)
	if err := s.agent.Engine.Acknowledge(key, next); err != nil && !errors.Is(err, spool.ErrGone) {
		return err
	}
	return s.refresh()
}

func (s *session) drop(key spool.Key) error {
	delete(s.jobs, key)
	if err := s.agent.Engine.Drop(key); err != nil {
		return err
	}
	return s.refresh()
}

// certificate is the answer to renew. It is kept before anything else: the relay takes the current one until this
// machine connects with the next.
func (s *session) certificate(ctx context.Context, certificate *bridgev1.Certificate) error {
	if s.request == nil {
		return nil // to a connection before this one
	}
	next, err := s.request.Signed(certificate, s.who.Organisation)
	if err != nil || next.AgentID != s.who.AgentID {
		return errBroken
	}
	if err := next.Keep(s.agent.Files); err != nil {
		s.agent.Log.ErrorContext(ctx, "the next certificate was not kept", slog.Any("error", err))
		return nil // asked for again
	}
	s.request, s.renewed = nil, true
	s.agent.renewed(next)
	s.agent.Log.InfoContext(ctx, "certificate renewed", slog.Time("not_after", next.Ends()))
	return nil
}
