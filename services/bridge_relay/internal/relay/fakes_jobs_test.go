package relay_test

import (
	"context"
	"crypto/sha256"
	"errors"
	"slices"
	"sync"
	"time"

	"github.com/google/uuid"
	"google.golang.org/protobuf/proto"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/relay/internal/identity"
	"dcs-pis.app/bridge/relay/internal/store"
)

// keptJob is a bridge_job row.
type keptJob struct {
	store.Job
	store.Progress // its Attempt is the row's
	agent          uuid.UUID
	accepted       bool
	pieces         []store.Piece
	end            store.End
}

func (j *keptJob) finish(end store.End) { j.Status, j.end = store.Finished, end }

// served runs do for the agent's one connection.
func (m *memory) served(who identity.Agent, connection uuid.UUID, do func()) (standing store.Standing, err error) {
	return m.change(who, connection, func(*kept) { do() })
}

func (m *memory) job(who identity.Agent, id uuid.UUID) *keptJob {
	for _, job := range m.jobs {
		if job.Job.Job == id && job.agent == who.ID {
			return job
		}
	}
	return nil
}

func (m *memory) Resume(_ context.Context, who identity.Agent, connection uuid.UUID, held []store.Held) (
	found map[uuid.UUID]store.Progress, standing store.Standing, err error,
) {
	found = map[uuid.UUID]store.Progress{}
	standing, err = m.served(who, connection, func() {
		has := map[uuid.UUID]bool{}
		for _, one := range held {
			if job := m.job(who, one.Job); job != nil {
				found[one.Job] = job.Progress
				has[one.Job] = job.Status == store.Sent && job.Attempt == one.Attempt
			}
		}
		for _, job := range m.jobs {
			if job.agent == who.ID && job.Status == store.Sent && !has[job.Job.Job] {
				job.Status, job.Next, job.Bytes = store.Waiting, 0, 0
			}
		}
	})
	return found, standing, err
}

func (m *memory) Give(_ context.Context, who identity.Agent, connection uuid.UUID, out []uuid.UUID, room int) (
	jobs []store.Job, cancelled []uuid.UUID, standing store.Standing, err error,
) {
	standing, err = m.served(who, connection, func() {
		busy := map[uuid.UUID]bool{}
		for _, job := range m.jobs {
			if job.agent != who.ID {
				continue
			}
			if job.Status == store.Cancelled && slices.Contains(out, job.Job.Job) {
				cancelled = append(cancelled, job.Job.Job)
			}
			busy[job.Resource] = busy[job.Resource] || job.Status == store.Sent
		}
		for _, job := range m.jobs {
			if job.agent != who.ID || job.Status != store.Waiting || busy[job.Resource] || len(jobs) == room {
				continue
			}
			busy[job.Resource] = true
			job.Status = store.Sent
			job.Attempt++
			job.Job.Attempt = job.Attempt
			jobs = append(jobs, job.Job)
		}
	})
	return jobs, cancelled, standing, err
}

func (m *memory) Accepted(_ context.Context, who identity.Agent, connection uuid.UUID, held store.Held) (store.Standing, error) {
	return m.served(who, connection, func() {
		if job := m.job(who, held.Job); job != nil {
			job.accepted = true
		}
	})
}

func (m *memory) Keep(_ context.Context, who identity.Agent, connection uuid.UUID, held store.Held, piece store.Piece) (
	progress store.Progress, standing store.Standing, err error,
) {
	standing, err = m.served(who, connection, func() {
		job := m.job(who, held.Job)
		if job.Status == store.Sent && job.Attempt == held.Attempt && job.Next == piece.Index {
			job.Next++
			job.Bytes += uint64(piece.Size) //nolint:gosec // a test's
			job.pieces = append(job.pieces, piece)
		}
		progress = job.Progress
	})
	return progress, standing, err
}

func (m *memory) End(_ context.Context, who identity.Agent, connection uuid.UUID, held store.Held, end store.End) (
	progress store.Progress, standing store.Standing, err error,
) {
	standing, err = m.served(who, connection, func() {
		job := m.job(who, held.Job)
		if job.Status == store.Sent && job.Attempt == held.Attempt {
			job.finish(end)
		}
		progress = job.Progress
	})
	return progress, standing, err
}

var errorAway = errors.New("away")

// staged is the bucket.
type staged struct {
	mu     sync.Mutex
	away   error
	pieces map[string][]byte // tenant/job/attempt/index
}

func (s *staged) Put(_ context.Context, tenant string, job uuid.UUID, attempt uint32, index uint64, data, sum []byte) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if want := sha256.Sum256(data); string(want[:]) != string(sum) {
		return errors.New("not the hash of the piece")
	}
	if s.away != nil {
		return s.away
	}
	s.pieces[place(tenant, job.String(), attempt, index)] = slices.Clone(data)
	return nil
}

func (s *staged) set(away error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.away = away
}

func (s *staged) at(place string) string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return string(s.pieces[place])
}

const (
	tally   = "6a1c5f5e-6f0f-4b51-9f0c-0d0c5b0f5a01"
	another = "6a1c5f5e-6f0f-4b51-9f0c-0d0c5b0f5a02"
)

// ask writes a job for the agent, as the acquire worker does, and tells the relay.
func (b *bench) ask(who *machineKey, resource string, change ...func(*keptJob)) string {
	b.t.Helper()
	spec, err := proto.Marshal(&bridgev1.Job{Spec: &bridgev1.Job_ListTallyCompanies{ListTallyCompanies: &bridgev1.ListTallyCompanies{}}})
	if err != nil {
		b.t.Fatal(err)
	}
	job := &keptJob{agent: uuid.MustParse(who.id)}
	job.Job = store.Job{
		Held: store.Held{Job: uuid.New()}, Resource: uuid.MustParse(resource), Deadline: time.Now().Add(time.Hour), Spec: spec,
		MaxBytes: 1 << 20,
	}
	job.Status = store.Waiting
	for _, one := range change {
		one(job)
	}
	job.Progress.MaxBytes = job.Job.MaxBytes
	_ = b.memory.in(func() (uuid.UUID, error) {
		b.memory.jobs = append(b.memory.jobs, job)
		return job.agent, nil
	})
	return job.Job.Job.String()
}

func (b *bench) row(job string) keptJob {
	b.memory.mu.Lock()
	defer b.memory.mu.Unlock()
	for _, one := range b.memory.jobs {
		if one.Job.Job.String() == job {
			return *one
		}
	}
	b.t.Fatalf("no job %s", job)
	return keptJob{}
}

func (b *bench) giveUp(job string) {
	_ = b.memory.in(func() (uuid.UUID, error) {
		for _, one := range b.memory.jobs {
			if one.Job.Job.String() == job {
				one.Status = store.Cancelled
				return one.agent, nil
			}
		}
		return uuid.Nil, nil
	})
}
