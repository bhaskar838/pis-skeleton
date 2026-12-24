package store

import (
	"context"
	"errors"
	"math"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"

	"dcs-pis.app/bridge/relay/internal/identity"
)

// maxAttempts is how often a job is handed to an agent that then no longer has it: a job that makes an agent fall over
// ends.
const maxAttempts = 5

// JobStatus is bridge_job.status, or Unknown for a job that is not the agent's.
type JobStatus string

// The statuses a job has.
const (
	Unknown   JobStatus = ""
	Waiting   JobStatus = "waiting"
	Sent      JobStatus = "sent"
	Finished  JobStatus = "finished"
	Cancelled JobStatus = "cancelled"
)

// Held is a job as an agent names it.
type Held struct {
	Job     uuid.UUID
	Attempt uint32
}

// Progress is how far a job has come.
type Progress struct {
	Status   JobStatus
	Attempt  uint32
	Next     uint64 // every piece before it is stored
	Bytes    uint64 // of those pieces
	MaxBytes uint64
}

// Job is one to send.
type Job struct {
	Held
	Resource uuid.UUID
	Deadline time.Time
	Spec     []byte // a serialized Job message, whose IDs, attempt and deadline are these
	MaxBytes uint64
}

// Piece is a stored chunk.
type Piece struct {
	Index       uint64
	Size        int
	SHA256      []byte
	Compression string
}

// End is how a job ended: the agent's JobFinished, or the relay's own words with no result.
type End struct {
	Outcome, Reason string
	Result          []byte
}

// serving locks the agent's row in the transaction, if connection is still its one connection: what an agent's jobs are
// is then decided by one connection at a time.
func serving(ctx context.Context, tx pgx.Tx, who identity.Agent, connection uuid.UUID) (bool, error) {
	var one int
	err := tx.QueryRow(ctx, `
		SELECT 1 FROM bridge_agent WHERE id = $1 AND connection_id = $2 AND status = 'active' FOR UPDATE`,
		who.ID, connection).Scan(&one)
	if errors.Is(err, pgx.ErrNoRows) {
		return false, nil
	}
	return err == nil, err
}

// inJobs runs do in the agent's organisation while connection serves the agent, and says how the connection stands.
func (s *Store) inJobs(
	ctx context.Context, who identity.Agent, connection uuid.UUID, do func(pgx.Tx) error,
) (Standing, error) {
	standing := Current
	err := s.org(ctx, who.Org, func(tx pgx.Tx) error {
		mine, err := serving(ctx, tx, who, connection)
		if err != nil {
			return err
		} else if !mine {
			standing, err = readStanding(ctx, tx, who, connection)
			if standing == Current { // it changed between the two reads: another connection's word now
				standing = Replaced
			}
			return err
		}
		return do(tx)
	})
	return standing, err
}

const progressColumns = `id, status, attempt, next_index, received, max_bytes`

func scanProgress(row pgx.CollectableRow) (found struct {
	ID uuid.UUID
	Progress
}, err error,
) {
	var attempt, next, bytes, most int64
	err = row.Scan(&found.ID, &found.Status, &attempt, &next, &bytes, &most)
	found.Attempt, found.Next, found.Bytes, found.MaxBytes = uint32(attempt), uint64(next), uint64(bytes), uint64(most) //nolint:gosec // the columns' checks keep them in range
	return found, err
}

func readProgress(ctx context.Context, tx pgx.Tx, who identity.Agent, jobs []uuid.UUID) (map[uuid.UUID]Progress, error) {
	rows, err := tx.Query(ctx, `SELECT `+progressColumns+` FROM bridge_job WHERE agent_id = $1 AND id = ANY($2)`,
		who.ID, jobs)
	if err != nil {
		return nil, err
	}
	all, err := pgx.CollectRows(rows, scanProgress)
	found := make(map[uuid.UUID]Progress, len(all))
	for _, one := range all {
		found[one.ID] = one.Progress
	}
	return found, err
}

// Resume says how far each job a connecting agent holds has come. A job sent to the agent before that it does not hold
// waits again, to be sent as the next attempt.
func (s *Store) Resume(
	ctx context.Context, who identity.Agent, connection uuid.UUID, held []Held,
) (map[uuid.UUID]Progress, Standing, error) {
	var found map[uuid.UUID]Progress
	standing, err := s.inJobs(ctx, who, connection, func(tx pgx.Tx) (err error) {
		asked := make([]uuid.UUID, len(held))
		for i, one := range held {
			asked[i] = one.Job
		}
		if found, err = readProgress(ctx, tx, who, asked); err != nil {
			return err
		}
		has := []uuid.UUID{} // never nil: ANY(NULL) is neither true nor false
		for _, one := range held {
			if job := found[one.Job]; job.Status == Sent && job.Attempt == one.Attempt {
				has = append(has, one.Job)
			}
		}
		if _, err = tx.Exec(ctx, `
			UPDATE bridge_job SET status = 'finished', finished_at = now(), outcome = 'failed', reason = 'agent_error'
			WHERE agent_id = $1 AND status = 'sent' AND attempt >= $2 AND NOT id = ANY($3)`,
			who.ID, maxAttempts, has); err != nil {
			return err
		}
		_, err = tx.Exec(ctx, `
			UPDATE bridge_job SET status = 'waiting', sent_at = NULL, accepted_at = NULL, next_index = 0, received = 0
			WHERE agent_id = $1 AND status = 'sent' AND NOT id = ANY($2)`, who.ID, has)
		return err
	})
	return found, standing, err
}

// Give marks up to room waiting jobs as sent and answers them, oldest first and one at a time per resource. It also says
// which of out, the jobs the agent has, were given up.
func (s *Store) Give(
	ctx context.Context, who identity.Agent, connection uuid.UUID, out []uuid.UUID, room int,
) (jobs []Job, cancelled []uuid.UUID, standing Standing, err error) {
	standing, err = s.inJobs(ctx, who, connection, func(tx pgx.Tx) error {
		rows, err := tx.Query(ctx, `SELECT id FROM bridge_job WHERE agent_id = $1 AND status = 'cancelled' AND id = ANY($2)`,
			who.ID, append([]uuid.UUID{}, out...))
		if err != nil {
			return err
		}
		if cancelled, err = pgx.CollectRows(rows, pgx.RowTo[uuid.UUID]); err != nil || room < 1 {
			return err
		}
		// a job that was sent before goes on past send_by, which is about an agent nobody hears
		rows, err = tx.Query(ctx, `
			WITH next AS (
				SELECT DISTINCT ON (resource_id) id, created_at FROM bridge_job AS w
				WHERE agent_id = $1 AND status = 'waiting' AND deadline > now() AND (attempt > 0 OR send_by > now())
					AND NOT EXISTS (
						SELECT 1 FROM bridge_job AS o
						WHERE o.agent_id = w.agent_id AND o.resource_id = w.resource_id AND o.status = 'sent')
				ORDER BY resource_id, created_at, id
			), given AS (
				UPDATE bridge_job SET status = 'sent', sent_at = now(), attempt = attempt + 1
				WHERE id IN (SELECT id FROM next ORDER BY created_at, id LIMIT $2)
				RETURNING id, attempt, resource_id, deadline, spec, max_bytes, created_at
			)
			SELECT id, attempt, resource_id, deadline, spec, max_bytes FROM given ORDER BY created_at, id`, who.ID, room)
		if err != nil {
			return err
		}
		jobs, err = pgx.CollectRows(rows, func(row pgx.CollectableRow) (job Job, err error) {
			var attempt, most int64
			err = row.Scan(&job.Job, &attempt, &job.Resource, &job.Deadline, &job.Spec, &most)
			job.Attempt, job.MaxBytes = uint32(attempt), uint64(most) //nolint:gosec // the columns' checks keep them in range
			return job, err
		})
		return err
	})
	return jobs, cancelled, standing, err
}

// Accepted remembers that the agent has the job on its disk.
func (s *Store) Accepted(ctx context.Context, who identity.Agent, connection uuid.UUID, job Held) (Standing, error) {
	return s.inJobs(ctx, who, connection, func(tx pgx.Tx) error {
		_, err := tx.Exec(ctx, `
			UPDATE bridge_job SET accepted_at = now()
			WHERE id = $1 AND agent_id = $2 AND attempt = $3 AND status = 'sent' AND accepted_at IS NULL`,
			job.Job, who.ID, job.Attempt)
		return err
	})
}

// Keep counts a piece that is in staging, if it is the job's next one, and answers how far the job has come either way.
func (s *Store) Keep(
	ctx context.Context, who identity.Agent, connection uuid.UUID, job Held, piece Piece,
) (progress Progress, standing Standing, err error) {
	if piece.Index > math.MaxInt64 {
		return progress, Current, errors.New("a piece's number is out of range")
	}
	standing, err = s.inJobs(ctx, who, connection, func(tx pgx.Tx) error {
		tag, err := tx.Exec(ctx, `
			UPDATE bridge_job SET next_index = next_index + 1, received = received + $5
			WHERE id = $1 AND agent_id = $2 AND attempt = $3 AND status = 'sent' AND next_index = $4`,
			job.Job, who.ID, job.Attempt, int64(piece.Index), piece.Size) //nolint:gosec // checked above
		if err != nil {
			return err
		}
		if tag.RowsAffected() == 1 {
			if _, err = tx.Exec(ctx, `
				INSERT INTO bridge_chunk (job_id, attempt, index, org_id, size, sha256, compression)
				VALUES ($1, $2, $3, $4, $5, $6, $7)`,
				job.Job, job.Attempt, int64(piece.Index), who.Org, piece.Size, piece.SHA256, piece.Compression); err != nil { //nolint:gosec // checked above
				return err
			}
		}
		progress, err = one(ctx, tx, who, job.Job)
		return err
	})
	return progress, standing, err
}

// End keeps how the job ended, if the agent has it, and answers what it is now either way.
func (s *Store) End(
	ctx context.Context, who identity.Agent, connection uuid.UUID, job Held, end End,
) (progress Progress, standing Standing, err error) {
	standing, err = s.inJobs(ctx, who, connection, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, `
			UPDATE bridge_job SET status = 'finished', finished_at = now(), outcome = $4, reason = nullif($5, ''), result = $6
			WHERE id = $1 AND agent_id = $2 AND attempt = $3 AND status = 'sent'`,
			job.Job, who.ID, job.Attempt, end.Outcome, end.Reason, end.Result); err != nil {
			return err
		}
		progress, err = one(ctx, tx, who, job.Job)
		return err
	})
	return progress, standing, err
}

func one(ctx context.Context, tx pgx.Tx, who identity.Agent, job uuid.UUID) (Progress, error) {
	found, err := readProgress(ctx, tx, who, []uuid.UUID{job})
	return found[job], err
}
