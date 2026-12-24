//go:build integration

package integration

import (
	"bytes"
	"crypto/sha256"
	"errors"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"google.golang.org/protobuf/proto"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/relay/internal/identity"
	"dcs-pis.app/bridge/relay/internal/store"
)

// asWorker runs a statement as the acquire worker would, in organisation A.
func asWorker(t *testing.T, sql string, args ...any) {
	t.Helper()
	conn, err := pgx.Connect(t.Context(), given.Worker)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(t.Context()) //nolint:errcheck // the test's own
	err = pgx.BeginFunc(t.Context(), conn, func(tx pgx.Tx) error {
		if _, err := tx.Exec(t.Context(), `SELECT set_config('app.org_id', $1, true)`, given.A.ID.String()); err != nil {
			return err
		}
		tag, err := tx.Exec(t.Context(), sql, args...)
		if err == nil && tag.RowsAffected() == 0 {
			err = errors.New("nothing changed")
		}
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
}

// mayBring is the most bytes a job of ask's may bring.
const mayBring = 4 << 20

// ask writes a job as the worker does. sendBy and deadline are from now.
func ask(t *testing.T, who identity.Agent, resource uuid.UUID, sendBy, deadline time.Duration) uuid.UUID {
	t.Helper()
	spec, err := proto.Marshal(&bridgev1.Job{Spec: &bridgev1.Job_ListTallyCompanies{ListTallyCompanies: &bridgev1.ListTallyCompanies{}}})
	if err != nil {
		t.Fatal(err)
	}
	id, now := uuid.New(), time.Now()
	asWorker(t, `
		INSERT INTO bridge_job (id, org_id, agent_id, resource_id, kind, spec, max_bytes, send_by, deadline)
		VALUES ($1, $2, $3, $4, 'list_tally_companies', $5, $6, $7, $8)`,
		id, who.Org, who.ID, resource, spec, mayBring, now.Add(sendBy), now.Add(deadline))
	return id
}

// connected is a new agent with one connection.
func connected(t *testing.T, db *store.Store) (identity.Agent, uuid.UUID) {
	t.Helper()
	got, err := pair(t, db, authority(t, t.TempDir()), code())
	if err != nil {
		t.Fatal(err)
	}
	connection := uuid.New()
	if _, standing, err := db.Attach(t.Context(), got.Agent, connection, got.Certificate.Fingerprint, address, pc, nil); err != nil || standing != store.Current {
		t.Fatal(standing, err)
	}
	return got.Agent, connection
}

func piece(index uint64, data string) store.Piece {
	sum := sha256.Sum256([]byte(data))
	return store.Piece{Index: index, Size: len(data), SHA256: sum[:], Compression: "zstd"}
}

func TestAJobsLife(t *testing.T) {
	ctx, db := t.Context(), open(t)
	who, connection := connected(t, db)
	tally, other := uuid.New(), uuid.New()
	first := ask(t, who, tally, time.Hour, 2*time.Hour)
	second := ask(t, who, tally, time.Hour, 2*time.Hour)
	third := ask(t, who, other, time.Hour, 2*time.Hour)
	late := ask(t, who, uuid.New(), -time.Minute, time.Hour) // nobody heard the agent in time

	give := func(room int, out ...uuid.UUID) (ids, cancelled []uuid.UUID) {
		t.Helper()
		jobs, cancelled, standing, err := db.Give(ctx, who, connection, out, room)
		if err != nil || standing != store.Current {
			t.Fatal(standing, err)
		}
		for _, job := range jobs {
			if job.Attempt < 1 || job.MaxBytes != mayBring || len(job.Spec) == 0 || time.Until(job.Deadline) < time.Hour {
				t.Errorf("%+v", job)
			}
			ids = append(ids, job.Job)
		}
		return ids, cancelled
	}
	if got, _ := give(1); len(got) != 1 || got[0] != first {
		t.Fatalf("%v", got)
	}
	if got, _ := give(4, first); len(got) != 1 || got[0] != third { // the first one's resource is busy
		t.Fatalf("%v", got)
	}
	held := store.Held{Job: first, Attempt: 1}
	if standing, err := db.Accepted(ctx, who, connection, held); err != nil || standing != store.Current {
		t.Error(standing, err)
	}
	keep := func(held store.Held, index uint64, data string) store.Progress {
		t.Helper()
		progress, standing, err := db.Keep(ctx, who, connection, held, piece(index, data))
		if err != nil || standing != store.Current {
			t.Fatal(standing, err)
		}
		return progress
	}
	if got := keep(held, 0, "abc"); got != (store.Progress{Status: store.Sent, Attempt: 1, Next: 1, Bytes: 3, MaxBytes: mayBring}) {
		t.Errorf("%+v", got)
	}
	for name, wrong := range map[string]struct {
		held  store.Held
		index uint64
	}{
		"again": {held, 0}, "a gap": {held, 2}, "another attempt": {store.Held{Job: first, Attempt: 2}, 1},
	} {
		if got := keep(wrong.held, wrong.index, "xyz"); got.Next != 1 || got.Bytes != 3 {
			t.Errorf("%s: %+v", name, got)
		}
	}
	if got := keep(store.Held{Job: uuid.New(), Attempt: 1}, 0, "x"); got.Status != store.Unknown {
		t.Errorf("a job that is nobody's: %+v", got)
	}

	// the agent connects again: it still has the first job, and has lost the third
	next := uuid.New()
	attach(t, db, who, next)
	if _, standing, err := db.Keep(ctx, who, connection, held, piece(1, "late")); err != nil || standing != store.Replaced {
		t.Errorf("the older connection stored a piece: %d %v", standing, err)
	}
	connection = next
	found, standing, err := db.Resume(ctx, who, connection, []store.Held{held, {Job: second, Attempt: 1}})
	if err != nil || standing != store.Current || found[first].Next != 1 || found[second].Status != store.Waiting {
		t.Fatalf("%+v %d %v", found, standing, err)
	}
	jobs, _, _, err := db.Give(ctx, who, connection, []uuid.UUID{first}, 4)
	if err != nil || len(jobs) != 1 || jobs[0].Job != third || jobs[0].Attempt != 2 {
		t.Fatalf("%+v %v", jobs, err)
	}

	end := store.End{Outcome: "failed", Reason: "company_not_loaded", Result: []byte{1, 2}}
	if got, _, err := db.End(ctx, who, connection, held, end); err != nil || got.Status != store.Finished {
		t.Errorf("%+v %v", got, err)
	}
	if got, _, err := db.End(ctx, who, connection, held, store.End{Outcome: "succeeded"}); err != nil || got.Status != store.Finished {
		t.Errorf("%+v %v", got, err)
	}
	asWorker(t, `SELECT 1 FROM bridge_job WHERE id = $1 AND outcome = 'failed' AND reason = 'company_not_loaded'
		AND result = '\x0102' AND accepted_at IS NOT NULL AND finished_at IS NOT NULL`, first)

	asWorker(t, `UPDATE bridge_job SET status = 'cancelled', finished_at = now(), reason = 'timed_out' WHERE id = $1`, third)
	if got, cancelled := give(0, third); len(got) != 0 || len(cancelled) != 1 || cancelled[0] != third {
		t.Errorf("%v %v", got, cancelled)
	}
	if got, _, err := db.End(ctx, who, connection, store.Held{Job: third, Attempt: 2}, end); err != nil || got.Status != store.Cancelled {
		t.Errorf("%+v %v", got, err)
	}
	asWorker(t, `SELECT 1 FROM bridge_job WHERE id = $1 AND status = 'waiting' AND attempt = 0`, late)
}

func attach(t *testing.T, db *store.Store, who identity.Agent, connection uuid.UUID) {
	t.Helper()
	asRelay(t, who.Org, `UPDATE bridge_agent SET connection_id = $2 WHERE id = $1`, who.ID, connection)
	_ = db
}

func asRelay(t *testing.T, org uuid.UUID, sql string, args ...any) {
	t.Helper()
	conn, err := pgx.Connect(t.Context(), given.Relay)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(t.Context()) //nolint:errcheck // the test's own
	if err := pgx.BeginFunc(t.Context(), conn, func(tx pgx.Tx) error {
		if _, err := tx.Exec(t.Context(), `SELECT set_config('app.org_id', $1, true)`, org.String()); err != nil {
			return err
		}
		_, err := tx.Exec(t.Context(), sql, args...)
		return err
	}); err != nil {
		t.Fatal(err)
	}
}

func TestAJobThatAnAgentKeepsLosingEnds(t *testing.T) {
	db := open(t)
	who, connection := connected(t, db)
	job := ask(t, who, uuid.New(), time.Hour, time.Hour)
	for attempt := uint32(1); ; attempt++ {
		jobs, _, _, err := db.Give(t.Context(), who, connection, nil, 4)
		if err != nil {
			t.Fatal(err)
		}
		if len(jobs) == 0 {
			if attempt != 6 {
				t.Errorf("given up after %d", attempt-1)
			}
			break
		}
		if jobs[0].Attempt != attempt {
			t.Fatalf("%+v", jobs)
		}
		if _, _, err := db.Resume(t.Context(), who, connection, nil); err != nil {
			t.Fatal(err)
		}
	}
	asWorker(t, `SELECT 1 FROM bridge_job WHERE id = $1 AND outcome = 'failed' AND reason = 'agent_error'`, job)
}

// TestAJobThroughTheRelay is the whole way: the worker writes a job, Postgres tells the relay, the agent answers over TLS,
// and the pieces are in the tenant's staging, where tests/bridge reads them.
func TestAJobThroughTheRelay(t *testing.T) {
	r := serve(t)
	who, stream := r.agent(t)
	send := func(msg *bridgev1.ConnectRequest) {
		t.Helper()
		if err := stream.Send(msg); err != nil {
			t.Fatal(err)
		}
	}
	receive := func() *bridgev1.ConnectResponse {
		t.Helper()
		msg, err := stream.Recv()
		if err != nil {
			t.Fatal(err)
		}
		return msg
	}
	send(&bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_Heartbeat{Heartbeat: &bridgev1.Heartbeat{}}})
	id := ask(t, who, uuid.New(), time.Hour, time.Hour).String()
	if job := receive().GetJob(); job.GetJobId() != id || job.GetAttempt() != 1 {
		t.Fatalf("%v", job)
	}
	pieces := [][]byte{bytes.Repeat([]byte("a"), 2<<20), []byte("the end")}
	for i, data := range pieces {
		sum := sha256.Sum256(data)
		send(&bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_Chunk{Chunk: &bridgev1.Chunk{
			JobId: id, Attempt: 1, Index: uint64(i), Compression: bridgev1.Compression_COMPRESSION_NONE, Data: data, Sha256: sum[:],
		}}})
		if ack := receive().GetChunkAck(); ack.GetNextIndex() != uint64(i)+1 {
			t.Fatalf("%v", ack)
		}
	}
	send(&bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_JobFinished{JobFinished: &bridgev1.JobFinished{
		JobId: id, Attempt: 1, Outcome: bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED, ChunkCount: 2,
	}}})
	if closed := receive().GetJobClosed(); closed.GetJobId() != id {
		t.Fatalf("%v", closed)
	}
}
