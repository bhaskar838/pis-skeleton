package relay

import (
	"bytes"
	"context"
	"crypto/sha256"
	"log/slog"
	"maps"
	"slices"
	"strings"

	"github.com/google/uuid"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/timestamppb"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/relay/internal/store"
)

// maxJobs is what an agent has at once, one per resource: Tally answers one question at a time, and so does a machine
// someone works on.
const maxJobs = 4

// The relay's own reasons a job ends, beside the agent's (bridge_job.reason).
const (
	reasonNotValid    = "not_valid"     // the worker's job breaks the protocol: it is never sent
	reasonTooMuchData = "too_much_data" // more than the job may bring
)

// running is a job the agent has, as this connection knows it. Only this connection moves it on.
type running struct {
	attempt           uint32
	next, bytes, most uint64
}

// named reads which job a message is about.
func named(job string, attempt uint32) (store.Held, error) {
	id, err := uuid.Parse(job)
	if err != nil {
		return store.Held{}, errProtocol
	}
	return store.Held{Job: id, Attempt: attempt}, nil
}

// has answers the job if the agent should have it.
func (s *session) has(held store.Held) *running {
	if job := s.jobs[held.Job]; job != nil && job.attempt == held.Attempt {
		return job
	}
	return nil
}

func (s *session) forget(held store.Held) {
	if s.has(held) != nil {
		delete(s.jobs, held.Job)
	}
}

// resume settles what a connecting agent holds, and has what it lost sent again.
func (s *session) resume(ctx context.Context, held []*bridgev1.HeldJob) error {
	asked := make([]store.Held, len(held))
	for i, one := range held {
		var err error
		if asked[i], err = named(one.GetJobId(), one.GetAttempt()); err != nil {
			return err
		}
	}
	var found map[uuid.UUID]store.Progress
	if err := s.surely(ctx, func(ctx context.Context) (standing store.Standing, err error) {
		found, standing, err = s.relay.store.Resume(ctx, s.who, s.id, asked)
		return standing, err
	}); err != nil {
		return err
	}
	for _, one := range asked {
		if err := s.settle(ctx, one, found[one.Job]); err != nil {
			return err
		}
	}
	return nil
}

// settle tells the agent what a job it named has come to: go on from here, stop, or forget it.
func (s *session) settle(ctx context.Context, held store.Held, is store.Progress) error {
	if is.Attempt == held.Attempt {
		switch is.Status {
		case store.Sent:
			s.jobs[held.Job] = &running{attempt: is.Attempt, next: is.Next, bytes: is.Bytes, most: is.MaxBytes}
			return s.acknowledge(ctx, held, is.Next)
		case store.Cancelled:
			return s.cancel(ctx, held)
		}
	}
	return s.closeJob(ctx, held)
}

func (s *session) acknowledge(ctx context.Context, held store.Held, next uint64) error {
	return s.send(ctx, &bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_ChunkAck{
		ChunkAck: &bridgev1.ChunkAck{JobId: held.Job.String(), Attempt: held.Attempt, NextIndex: next},
	}})
}

func (s *session) cancel(ctx context.Context, held store.Held) error {
	s.forget(held)
	return s.send(ctx, &bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_CancelJob{
		CancelJob: &bridgev1.CancelJob{JobId: held.Job.String(), Attempt: held.Attempt},
	}})
}

func (s *session) closeJob(ctx context.Context, held store.Held) error {
	s.forget(held)
	return s.send(ctx, &bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_JobClosed{
		JobClosed: &bridgev1.JobClosed{JobId: held.Job.String(), Attempt: held.Attempt},
	}})
}

// dispatch sends the jobs that wait for the agent and tells it which of its own were given up.
func (s *session) dispatch(ctx context.Context) error {
	s.owed = false
	room := maxJobs - len(s.jobs)
	if !s.taking {
		room = 0
	}
	if room == 0 && len(s.jobs) == 0 {
		return nil
	}
	var jobs []store.Job
	var cancelled []uuid.UUID
	if err := s.surely(ctx, func(ctx context.Context) (standing store.Standing, err error) {
		jobs, cancelled, standing, err = s.relay.store.Give(ctx, s.who, s.id, slices.Collect(maps.Keys(s.jobs)), room)
		return standing, err
	}); err != nil {
		return err
	}
	for _, id := range cancelled {
		if job := s.jobs[id]; job != nil {
			if err := s.cancel(ctx, store.Held{Job: id, Attempt: job.attempt}); err != nil {
				return err
			}
		}
	}
	for _, job := range jobs {
		if err := s.give(ctx, job); err != nil {
			return err
		}
	}
	return nil
}

// give sends one job. The worker wrote what it asks for; whose it is, about which resource and until when are the
// row's.
func (s *session) give(ctx context.Context, job store.Job) error {
	msg := &bridgev1.Job{}
	err := proto.Unmarshal(job.Spec, msg)
	if err == nil {
		msg.JobId, msg.Attempt, msg.ResourceId = job.Job.String(), job.Attempt, job.Resource.String()
		msg.Deadline = timestamppb.New(job.Deadline)
		err = protocol.Check(msg)
	}
	if err != nil {
		s.log.ErrorContext(ctx, "a job breaks the protocol", slog.String("job_id", job.Job.String()), slog.Any("error", err))
		s.doubt() // its resource is free again
		_, err := s.end(ctx, job.Held, store.End{Outcome: "failed", Reason: reasonNotValid})
		return err
	}
	s.jobs[job.Job] = &running{attempt: job.Attempt, most: job.MaxBytes}
	s.log.InfoContext(ctx, "job sent", slog.String("job_id", job.Job.String()), slog.Uint64("attempt", uint64(job.Attempt)))
	return s.send(ctx, &bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Job{Job: msg}})
}

func (s *session) accepted(ctx context.Context, m *bridgev1.JobAccepted) error {
	held, err := named(m.GetJobId(), m.GetAttempt())
	if err != nil {
		return err
	}
	if s.has(held) == nil {
		return s.closeJob(ctx, held)
	}
	return s.stand(s.use(ctx, func(ctx context.Context) (store.Standing, error) {
		return s.relay.store.Accepted(ctx, s.who, s.id, held)
	}))
}

// chunk puts a piece in staging, counts it, and only then acknowledges it. When either fails the stream ends: the agent
// still has the piece, and its next connection goes on from what was counted.
func (s *session) chunk(ctx context.Context, m *bridgev1.Chunk) error {
	held, err := named(m.GetJobId(), m.GetAttempt())
	if err != nil {
		return err
	}
	job := s.has(held)
	switch {
	case job == nil:
		return s.closeJob(ctx, held)
	case m.GetIndex() < job.next: // sent again: the first one stays
		return s.acknowledge(ctx, held, job.next)
	case m.GetIndex() > job.next:
		return errProtocol
	}
	sum := sha256.Sum256(m.GetData())
	if !bytes.Equal(sum[:], m.GetSha256()) {
		return errProtocol
	}
	if job.bytes+uint64(len(m.GetData())) > job.most {
		s.log.WarnContext(ctx, "a job brings more than it may", slog.String("job_id", m.GetJobId()))
		if _, err := s.end(ctx, held, store.End{Outcome: "failed", Reason: reasonTooMuchData}); err != nil {
			return err
		}
		return s.cancel(ctx, held)
	}
	if err := s.put(ctx, held, m); err != nil {
		s.log.WarnContext(ctx, "a piece was not stored", slog.String("job_id", m.GetJobId()), slog.Any("error", err))
		return errAway
	}
	var progress store.Progress
	if err := s.surely(ctx, func(ctx context.Context) (standing store.Standing, err error) {
		progress, standing, err = s.relay.store.Keep(ctx, s.who, s.id, held, store.Piece{
			Index: m.GetIndex(), Size: len(m.GetData()), SHA256: m.GetSha256(), Compression: compressions[m.GetCompression()],
		})
		return standing, err
	}); err != nil {
		return err
	}
	return s.settle(ctx, held, progress)
}

func (s *session) put(ctx context.Context, held store.Held, m *bridgev1.Chunk) error {
	ctx, cancel := context.WithTimeout(ctx, s.relay.timings.Store)
	defer cancel()
	return s.relay.staging.Put(ctx, s.organisation.TenantID, held.Job, held.Attempt, m.GetIndex(), m.GetData(), m.GetSha256())
}

func (s *session) finished(ctx context.Context, m *bridgev1.JobFinished) error {
	held, err := named(m.GetJobId(), m.GetAttempt())
	if err != nil {
		return err
	}
	job := s.has(held)
	if job == nil {
		return s.closeJob(ctx, held)
	}
	if m.GetChunkCount() > job.next { // it names pieces it has not sent
		return errProtocol
	}
	result, err := proto.Marshal(m)
	if err != nil {
		return errProtocol
	}
	end := store.End{Outcome: word(m.GetOutcome().String(), "JOB_OUTCOME_"), Result: result}
	if m.GetReason() != bridgev1.JobReason_JOB_REASON_UNSPECIFIED {
		end.Reason = word(m.GetReason().String(), "JOB_REASON_")
	}
	progress, err := s.end(ctx, held, end)
	if err != nil {
		return err
	}
	s.log.InfoContext(ctx, "job finished", slog.String("job_id", m.GetJobId()), slog.String("outcome", end.Outcome),
		slog.String("reason", end.Reason), slog.Uint64("chunks", job.next), slog.Uint64("bytes", job.bytes))
	if err := s.settle(ctx, held, progress); err != nil {
		return err
	}
	return s.dispatch(ctx) // its resource is free
}

func (s *session) end(ctx context.Context, held store.Held, end store.End) (progress store.Progress, err error) {
	err = s.surely(ctx, func(ctx context.Context) (standing store.Standing, err error) {
		progress, standing, err = s.relay.store.End(ctx, s.who, s.id, held, end)
		return standing, err
	})
	return progress, err
}

// surely is a use of the store the session cannot go on without: when it fails the stream ends, and the agent's next
// connection settles where every job stands.
func (s *session) surely(ctx context.Context, do func(context.Context) (store.Standing, error)) error {
	standing, err := s.use(ctx, do)
	if err != nil {
		return errAway
	}
	return s.stand(standing, nil)
}

var compressions = map[bridgev1.Compression]string{
	bridgev1.Compression_COMPRESSION_NONE: "none",
	bridgev1.Compression_COMPRESSION_ZSTD: "zstd",
}

// word is an enum value's name as the Control DB writes it.
func word(name, prefix string) string { return strings.ToLower(strings.TrimPrefix(name, prefix)) }
