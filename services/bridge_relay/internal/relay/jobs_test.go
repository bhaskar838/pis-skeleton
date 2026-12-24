package relay_test

import (
	"crypto/sha256"
	"errors"
	"fmt"
	"strings"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/relay/internal/store"
)

func place(tenant, job string, attempt uint32, index uint64) string {
	return fmt.Sprintf("%s/%s/%d/%d", tenant, job, attempt, index)
}

func chunk(job string, attempt uint32, index uint64, data string) *bridgev1.ConnectRequest {
	sum := sha256.Sum256([]byte(data))
	return &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_Chunk{Chunk: &bridgev1.Chunk{
		JobId: job, Attempt: attempt, Index: index, Compression: bridgev1.Compression_COMPRESSION_ZSTD, Data: []byte(data),
		Sha256: sum[:],
	}}}
}

func accepted(job string, attempt uint32) *bridgev1.ConnectRequest {
	return &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_JobAccepted{
		JobAccepted: &bridgev1.JobAccepted{JobId: job, Attempt: attempt},
	}}
}

func finished(job string, chunks uint64, change ...func(*bridgev1.JobFinished)) *bridgev1.ConnectRequest {
	end := &bridgev1.JobFinished{
		JobId: job, Attempt: 1, Outcome: bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED, ChunkCount: chunks,
	}
	for _, one := range change {
		one(end)
	}
	return &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_JobFinished{JobFinished: end}}
}

func paused() *bridgev1.ConnectRequest {
	return &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_Heartbeat{Heartbeat: &bridgev1.Heartbeat{Paused: true}}}
}

// working is a connected agent that has said it takes jobs.
func (b *bench) working(who *machineKey) agentStream {
	b.t.Helper()
	stream, _ := b.connected(who)
	b.send(stream, heartbeat(0))
	return stream
}

func (b *bench) sent(stream agentStream, job string, attempt uint32) *bridgev1.Job {
	b.t.Helper()
	got := b.receive(stream).GetJob()
	if got.GetJobId() != job || got.GetAttempt() != attempt {
		b.t.Fatalf("got %v, want job %s attempt %d", got, job, attempt)
	}
	return got
}

func (b *bench) acknowledged(stream agentStream, job string, next uint64) {
	b.t.Helper()
	if msg := b.receive(stream); msg.GetChunkAck().GetJobId() != job || msg.GetChunkAck().GetNextIndex() != next {
		b.t.Fatalf("got %v, want an ack of %d", msg, next)
	}
}

func (b *bench) closed(stream agentStream, job string) {
	b.t.Helper()
	if msg := b.receive(stream); msg.GetJobClosed().GetJobId() != job {
		b.t.Fatalf("got %v, want %s closed", msg, job)
	}
}

func (b *bench) called(stream agentStream, job string) {
	b.t.Helper()
	if msg := b.receive(stream); msg.GetCancelJob().GetJobId() != job {
		b.t.Fatalf("got %v, want %s cancelled", msg, job)
	}
}

func TestAJobGoesOutAndItsPiecesComeBack(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	early := b.ask(who, tally)
	stream := b.working(who)
	got := b.sent(stream, early, 1)
	if got.GetResourceId() != tally || got.GetListTallyCompanies() == nil || got.GetDeadline() == nil {
		t.Errorf("%v", got)
	}
	b.send(stream, accepted(early, 1))
	b.send(stream, chunk(early, 1, 0, "first"))
	b.acknowledged(stream, early, 1)
	b.send(stream, chunk(early, 1, 1, "second"))
	b.acknowledged(stream, early, 2)
	b.send(stream, chunk(early, 1, 0, "FIRST")) // sent again: the first one stays
	b.acknowledged(stream, early, 2)
	b.send(stream, finished(early, 2, func(end *bridgev1.JobFinished) {
		end.Outcome, end.Reason = bridgev1.JobOutcome_JOB_OUTCOME_PARTIAL, bridgev1.JobReason_JOB_REASON_COMPANY_NOT_LOADED
	}))
	b.closed(stream, early)
	b.send(stream, finished(early, 2)) // sent again
	b.closed(stream, early)

	row := b.row(early)
	if !row.accepted || row.Status != store.Finished || row.end.Outcome != "partial" || row.end.Reason != "company_not_loaded" ||
		len(row.pieces) != 2 || row.pieces[1].Compression != "zstd" || row.pieces[1].Size != 6 {
		t.Errorf("%+v", row)
	}
	result := &bridgev1.JobFinished{}
	if err := proto.Unmarshal(row.end.Result, result); err != nil || result.GetChunkCount() != 2 {
		t.Errorf("%v %v", result, err)
	}
	tenant := organisation.TenantID
	if b.staged.at(place(tenant, early, 1, 0)) != "first" || b.staged.at(place(tenant, early, 1, 1)) != "second" {
		t.Error("the pieces are not in the tenant's staging")
	}

	later := b.ask(who, tally) // while it is connected
	b.sent(stream, later, 1)
	if logs := b.logs.String(); strings.Contains(logs, "first") || strings.Contains(logs, "second") {
		t.Error("a piece's bytes are in the log")
	}
}

func TestAResourceHasOneJobAtATimeAndAnAgentFour(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	stream := b.working(who)
	first, second := b.ask(who, tally), b.ask(who, tally)
	b.sent(stream, first, 1)
	other := b.ask(who, another)
	b.sent(stream, other, 1)
	b.send(stream, finished(first, 0))
	b.closed(stream, first)
	b.sent(stream, second, 1)
	for i := range 4 {
		b.ask(who, fmt.Sprintf("6a1c5f5e-6f0f-4b51-9f0c-0d0c5b0f5b%02d", i))
	}
	for range 2 {
		if b.receive(stream).GetJob() == nil {
			t.Fatal("no job")
		}
	}
	waiting := 0
	b.memory.mu.Lock()
	for _, job := range b.memory.jobs {
		if job.Status == store.Waiting {
			waiting++
		}
	}
	b.memory.mu.Unlock()
	if waiting != 2 {
		t.Errorf("%d wait, want 2", waiting)
	}
}

func TestAPausedAgentGetsNoJob(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	job := b.ask(who, tally)
	stream, _ := b.connected(who)
	b.send(stream, paused())
	b.eventually("the heartbeat", func() bool { return len(b.memory.agent(who.id).beats) == 1 })
	if row := b.row(job); row.Status != store.Waiting {
		t.Fatalf("%+v", row)
	}
	b.send(stream, heartbeat(0))
	b.sent(stream, job, 1)
	b.send(stream, paused()) // what it has goes on
	b.send(stream, chunk(job, 1, 0, "x"))
	b.acknowledged(stream, job, 1)
	b.giveUp(job)
	b.called(stream, job)
}

func TestAJobGivenUpIsCancelled(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	stream := b.working(who)
	job := b.ask(who, tally)
	b.sent(stream, job, 1)
	b.giveUp(job)
	b.called(stream, job)
	b.send(stream, chunk(job, 1, 0, "x")) // on its way meanwhile
	b.closed(stream, job)
	b.send(stream, finished(job, 0, func(end *bridgev1.JobFinished) {
		end.Outcome = bridgev1.JobOutcome_JOB_OUTCOME_CANCELLED
	}))
	b.closed(stream, job)
	if row := b.row(job); row.Status != store.Cancelled || len(row.pieces) != 0 {
		t.Errorf("%+v", row)
	}
	if b.staged.at(place(organisation.TenantID, job, 1, 0)) != "" {
		t.Error("a piece of it was stored")
	}
}

func TestANewConnectionGoesOnWhereTheLastOneStopped(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	first := b.working(who)
	held, lost, done, dropped := b.ask(who, tally), b.ask(who, another), b.ask(who, uuidOf(1)), b.ask(who, uuidOf(2))
	for range 4 {
		if b.receive(first).GetJob() == nil {
			t.Fatal("no job")
		}
	}
	b.send(first, chunk(held, 1, 0, "one"))
	b.acknowledged(first, held, 1)
	b.send(first, chunk(lost, 1, 0, "gone"))
	b.acknowledged(first, lost, 1)
	b.send(first, finished(done, 0))
	b.closed(first, done)

	b.memory.mu.Lock()
	b.memory.changed = nil // it is given up while nobody listens
	b.memory.mu.Unlock()
	b.giveUp(dropped)

	second, _ := b.connected(who, &bridgev1.HeldJob{JobId: held, Attempt: 1}, &bridgev1.HeldJob{JobId: done, Attempt: 1},
		&bridgev1.HeldJob{JobId: dropped, Attempt: 1}, &bridgev1.HeldJob{JobId: job, Attempt: 1})
	b.acknowledged(second, held, 1)
	b.closed(second, done)
	b.called(second, dropped)
	b.closed(second, job) // never one of its own
	b.send(second, chunk(held, 1, 1, "two"))
	b.acknowledged(second, held, 2)
	b.send(second, heartbeat(1))
	b.sent(second, lost, 2)
	b.send(second, chunk(lost, 1, 1, "of the first attempt"))
	b.closed(second, lost)
	b.send(second, chunk(lost, 2, 0, "again"))
	b.acknowledged(second, lost, 1)
	if got := b.staged.at(place(organisation.TenantID, lost, 2, 0)); got != "again" {
		t.Errorf("%q", got)
	}
}

func uuidOf(n int) string { return fmt.Sprintf("6a1c5f5e-6f0f-4b51-9f0c-0d0c5b0f5c%02d", n) }

func TestPiecesOutOfOrderOrDamagedEndTheStream(t *testing.T) {
	for name, wrong := range map[string]func(string) *bridgev1.ConnectRequest{
		"a gap": func(job string) *bridgev1.ConnectRequest { return chunk(job, 1, 1, "x") },
		"another hash": func(job string) *bridgev1.ConnectRequest {
			msg := chunk(job, 1, 0, "x")
			msg.GetChunk().Data = []byte("y")
			return msg
		},
		"an end before its pieces": func(job string) *bridgev1.ConnectRequest { return finished(job, 1) },
	} {
		b := start(t, quick)
		who := b.paired()
		stream := b.working(who)
		job := b.ask(who, tally)
		b.sent(stream, job, 1)
		b.send(stream, wrong(job))
		if end := b.goodbye(stream); end.GetReason() != bridgev1.DisconnectReason_DISCONNECT_REASON_PROTOCOL_ERROR {
			t.Errorf("%s: %v", name, end)
		}
		if row := b.row(job); row.Status != store.Sent || row.Next != 0 {
			t.Errorf("%s: %+v", name, row)
		}
	}
}

func TestAJobBringsNoMoreThanItMay(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	stream := b.working(who)
	job := b.ask(who, tally, func(j *keptJob) { j.Job.MaxBytes = 5 })
	b.sent(stream, job, 1)
	b.send(stream, chunk(job, 1, 0, "abc"))
	b.acknowledged(stream, job, 1)
	b.send(stream, chunk(job, 1, 1, "def"))
	b.called(stream, job)
	if row := b.row(job); row.Status != store.Finished || row.end.Outcome != "failed" || row.end.Reason != "too_much_data" {
		t.Errorf("%+v", row)
	}
}

func TestAJobThatBreaksTheProtocolIsNeverSent(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	stream := b.working(who)
	empty := b.ask(who, tally, func(j *keptJob) { j.Spec = []byte{} })
	noise := b.ask(who, tally, func(j *keptJob) { j.Spec = []byte("SELECT 1") })
	good := b.ask(who, tally)
	b.sent(stream, good, 1)
	for _, bad := range []string{empty, noise} {
		if row := b.row(bad); row.Status != store.Finished || row.end.Reason != "not_valid" {
			t.Errorf("%+v", row)
		}
	}
}

func TestAPieceThatIsNotStoredIsNotAcknowledged(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	stream := b.working(who)
	job := b.ask(who, tally)
	b.sent(stream, job, 1)
	b.staged.set(errors.New("the bucket is away"))
	b.send(stream, chunk(job, 1, 0, "x"))
	if msg, err := stream.Recv(); status.Code(err) != codes.Unavailable {
		t.Errorf("%v %v", msg, err)
	}
	b.staged.set(nil)
	again, _ := b.connected(who, &bridgev1.HeldJob{JobId: job, Attempt: 1})
	b.acknowledged(again, job, 0)
	b.send(again, chunk(job, 1, 0, "x"))
	b.acknowledged(again, job, 1)
}

func TestWhatWaitedWhileTheControlDBWasAwayGoesOut(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	stream := b.working(who)
	b.eventually("the first heartbeat", func() bool { return len(b.memory.agent(who.id).beats) == 1 })
	b.memory.mu.Lock()
	b.memory.away = errors.New("the Control DB is away")
	tell := b.memory.changed
	b.memory.changed = nil // the job is written while the relay hears nothing
	b.memory.mu.Unlock()
	tell(b.memory.agent(who.id).who.ID)
	b.eventually("a warning", func() bool { return strings.Contains(b.logs.String(), "did not answer") })
	b.memory.mu.Lock()
	b.memory.away = nil
	b.memory.mu.Unlock()
	job := b.ask(who, tally)
	b.send(stream, heartbeat(0))
	b.sent(stream, job, 1)
}
