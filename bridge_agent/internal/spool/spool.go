// Package spool keeps the jobs this machine has and what they have read, until DCS has it (ADR-0161 §4).
package spool

import (
	"cmp"
	"errors"
	"slices"
	"sync"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// Key is one attempt at a job.
type Key struct {
	Job     string
	Attempt uint32
}

// State is how far a job has come here.
type State uint8

// A job that waits is begun again after a restart; one that ran is not, and DCS sends it as its next attempt; what a
// finished one read is still sent.
const (
	Waiting State = iota + 1
	Running
	Finished
)

// Job is a job the machine has.
type Job struct {
	Key
	State        State
	Spec         []byte // the serialized bridge.v1.Job
	Produced     uint64 // pieces written
	Acknowledged uint64 // pieces DCS has: deleted here
	End          []byte // the serialized bridge.v1.JobFinished
}

// Piece is a chunk's content.
type Piece struct {
	Compression bridgev1.Compression
	Data        []byte
	SHA256      []byte
}

var (
	// ErrGone is a job the spool does not have, or no longer.
	ErrGone = errors.New("the job is not here any more")
	// ErrFull is a piece there is no room for now.
	ErrFull = errors.New("the spool is full")

	errHere  = errors.New("the job is here already")
	errOrder = errors.New("a piece is out of order")
)

// Spool is where they are kept.
type Spool interface {
	// Jobs are all of them, the oldest first.
	Jobs() ([]Job, error)
	// Add keeps a job that waits.
	Add(key Key, spec []byte) error
	Begin(key Key) error
	// Append keeps a job's next piece, whose index is how many it had. The piece has room, or is not kept (ErrFull).
	Append(key Key, index uint64, piece Piece) error
	Finish(key Key, end []byte) error
	Piece(key Key, index uint64) (Piece, error)
	// Acknowledge deletes a job's pieces before next.
	Acknowledge(key Key, next uint64) error
	Drop(key Key) error
	// Wipe drops everything.
	Wipe() error
	Bytes() uint64
	Limit(bytes uint64)
	Close() error
}

// Memory is a spool that a restart empties.
type Memory struct {
	mu    sync.Mutex
	jobs  map[Key]*kept
	next  uint64
	bytes uint64
	limit uint64
}

type kept struct {
	Job
	order  uint64
	pieces map[uint64]Piece
}

// NewMemory has room for limit bytes of pieces.
func NewMemory(limit uint64) *Memory { return &Memory{jobs: map[Key]*kept{}, limit: limit} }

// Jobs is Spool's.
func (m *Memory) Jobs() ([]Job, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	all := make([]*kept, 0, len(m.jobs))
	for _, job := range m.jobs {
		all = append(all, job)
	}
	slices.SortFunc(all, func(a, b *kept) int { return cmp.Compare(a.order, b.order) })
	jobs := make([]Job, len(all))
	for i, job := range all {
		jobs[i] = job.Job
	}
	return jobs, nil
}

// Add is Spool's.
func (m *Memory) Add(key Key, spec []byte) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.jobs[key] != nil {
		return errHere
	}
	m.next++
	m.jobs[key] = &kept{Job: Job{Key: key, State: Waiting, Spec: spec}, order: m.next, pieces: map[uint64]Piece{}}
	return nil
}

func (m *Memory) with(key Key, do func(*kept) error) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	job := m.jobs[key]
	if job == nil {
		return ErrGone
	}
	return do(job)
}

// Begin is Spool's.
func (m *Memory) Begin(key Key) error {
	return m.with(key, func(job *kept) error { job.State = Running; return nil })
}

// Append is Spool's.
func (m *Memory) Append(key Key, index uint64, piece Piece) error {
	return m.with(key, func(job *kept) error {
		size := uint64(len(piece.Data))
		switch {
		case index != job.Produced:
			return errOrder
		case m.bytes+size > m.limit:
			return ErrFull
		}
		job.pieces[index] = piece
		job.Produced++
		m.bytes += size
		return nil
	})
}

// Finish is Spool's.
func (m *Memory) Finish(key Key, end []byte) error {
	return m.with(key, func(job *kept) error { job.State, job.End = Finished, end; return nil })
}

// Piece is Spool's.
func (m *Memory) Piece(key Key, index uint64) (piece Piece, err error) {
	err = m.with(key, func(job *kept) error {
		found, ok := job.pieces[index]
		if !ok {
			return ErrGone
		}
		piece = found
		return nil
	})
	return piece, err
}

// Acknowledge is Spool's.
func (m *Memory) Acknowledge(key Key, next uint64) error {
	return m.with(key, func(job *kept) error {
		for index := job.Acknowledged; index < min(next, job.Produced); index++ {
			m.bytes -= uint64(len(job.pieces[index].Data))
			delete(job.pieces, index)
			job.Acknowledged = index + 1
		}
		return nil
	})
}

// Drop is Spool's.
func (m *Memory) Drop(key Key) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if job := m.jobs[key]; job != nil {
		for _, piece := range job.pieces {
			m.bytes -= uint64(len(piece.Data))
		}
		delete(m.jobs, key)
	}
	return nil
}

// Wipe is Spool's.
func (m *Memory) Wipe() error {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.jobs, m.bytes = map[Key]*kept{}, 0
	return nil
}

// Bytes is Spool's.
func (m *Memory) Bytes() uint64 {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.bytes
}

// Limit is Spool's.
func (m *Memory) Limit(bytes uint64) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.limit = bytes
}

// Close is Spool's.
func (m *Memory) Close() error { return nil }
