package spool

import (
	"context"
	"crypto/aes"
	"crypto/cipher"
	"database/sql"
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"sync"

	"modernc.org/sqlite"
	sqlite3 "modernc.org/sqlite/lib"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	version = 1       // of the tables below
	spare   = 1 << 30 // bytes of the disk that are never the agent's to use
	tables  = `
CREATE TABLE job (
  number INTEGER PRIMARY KEY,
  job TEXT NOT NULL,
  attempt INTEGER NOT NULL,
  state INTEGER NOT NULL,
  spec BLOB NOT NULL,
  produced INTEGER NOT NULL DEFAULT 0,
  acknowledged INTEGER NOT NULL DEFAULT 0,
  ending BLOB,
  UNIQUE (job, attempt)
) STRICT;
CREATE TABLE piece (
  number INTEGER NOT NULL REFERENCES job (number) ON DELETE CASCADE,
  position INTEGER NOT NULL,
  compression INTEGER NOT NULL,
  size INTEGER NOT NULL,
  sha256 BLOB NOT NULL,
  data BLOB NOT NULL,
  PRIMARY KEY (number, position)
) STRICT, WITHOUT ROWID;`
)

var (
	// ErrInUse is a spool that another agent on this machine has open.
	ErrInUse = errors.New("another DCS Bridge is running on this machine")
	// ErrDamaged is a piece that is not as it was written.
	ErrDamaged = errors.New("a piece in the spool is damaged")

	errUnreadable = errors.New("the spool cannot be read")
)

// Disk is a spool that a restart keeps: an SQLite file whose jobs and pieces are sealed. A power cut may lose the last
// changes, never the order of them: what DCS then misses, it asks for again.
type Disk struct {
	db   *sql.DB
	seal cipher.AEAD
	free func() (uint64, error) // bytes of the disk

	mu    sync.Mutex
	jobs  map[Key]*line
	order []*line
	bytes uint64
	limit uint64
}

type line struct {
	Job
	number int64
	sizes  map[uint64]uint64 // of the pieces that are here
}

// Open opens the spool at path, whose pieces are sealed with key (32 bytes) and may take limit bytes. One that cannot be
// read is begun anew: DCS asks for its jobs again.
func Open(path string, key []byte, limit uint64, log *slog.Logger) (*Disk, error) {
	d, err := open(path, key, limit)
	if !errors.Is(err, errUnreadable) {
		return d, err
	}
	log.Warn("the spool is begun anew", slog.Any("error", err)) //nolint:sloglint // before there is a context
	for _, end := range []string{"", "-wal", "-shm", "-journal"} {
		if err := os.Remove(path + end); err != nil && !errors.Is(err, fs.ErrNotExist) {
			return nil, err
		}
	}
	return open(path, key, limit)
}

func open(path string, key []byte, limit uint64) (_ *Disk, err error) {
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, err
	}
	seal, err := cipher.NewGCMWithRandomNonce(block)
	if err != nil {
		return nil, err
	}
	// one connection, which holds the file alone; the log is written on each change, and the disk made to at a checkpoint
	db, err := sql.Open("sqlite", path+"?_pragma=busy_timeout(1000)&_pragma=locking_mode(EXCLUSIVE)"+
		"&_pragma=auto_vacuum(INCREMENTAL)&_pragma=journal_mode(WAL)&_pragma=synchronous(NORMAL)&_pragma=foreign_keys(1)"+
		"&_pragma=journal_size_limit(16777216)&_txlock=immediate")
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	db.SetMaxIdleConns(1)
	d := &Disk{
		db: db, seal: seal, free: func() (uint64, error) { return diskFree(filepath.Dir(path)) },
		jobs: map[Key]*line{}, limit: limit,
	}
	if err := d.tables(); err != nil {
		return nil, errors.Join(kind(err), db.Close())
	}
	if err := d.load(); err != nil {
		return nil, errors.Join(kind(err), db.Close())
	}
	return d, nil
}

// kind is err as Open's caller knows it.
func kind(err error) error {
	var broken *sqlite.Error
	if errors.As(err, &broken) {
		switch broken.Code() & 0xff {
		case sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED:
			return ErrInUse
		case sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_ERROR, sqlite3.SQLITE_SCHEMA:
			return fmt.Errorf("%w: %w", errUnreadable, err)
		case sqlite3.SQLITE_FULL:
			return ErrFull
		}
	}
	return err
}

// within does one change: all of it, or none.
func (d *Disk) within(do func(tx *sql.Tx) error) error {
	tx, err := d.db.BeginTx(context.Background(), nil)
	if err != nil {
		return kind(err)
	}
	if err := do(tx); err != nil {
		return errors.Join(kind(err), tx.Rollback())
	}
	return kind(tx.Commit())
}

func exec(tx *sql.Tx, statement string, values ...any) error {
	_, err := tx.ExecContext(context.Background(), statement, values...)
	return err
}

func (d *Disk) tables() error {
	return d.within(func(tx *sql.Tx) error {
		var have int
		if err := tx.QueryRowContext(context.Background(), "PRAGMA user_version").Scan(&have); err != nil {
			return err
		}
		switch have {
		case version:
			return nil
		case 0:
			return errors.Join(exec(tx, tables), exec(tx, fmt.Sprintf("PRAGMA user_version = %d", version)))
		default: // an agent that was put back to an older version
			return fmt.Errorf("%w: its version is %d", errUnreadable, have)
		}
	})
}

func (d *Disk) load() (err error) {
	ctx := context.Background()
	rows, err := d.db.QueryContext(ctx,
		"SELECT number, job, attempt, state, spec, produced, acknowledged, ending FROM job ORDER BY number")
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, rows.Close()) }()
	numbered := map[int64]*line{}
	for rows.Next() {
		l := &line{sizes: map[uint64]uint64{}}
		var spec, end []byte
		if err := rows.Scan(&l.number, &l.Key.Job, &l.Attempt, &l.State, &spec, &l.Produced, &l.Acknowledged, &end); err != nil {
			return err
		}
		if l.Spec, err = d.opened(l.Key, "spec", 0, spec); err != nil {
			return fmt.Errorf("%w: sealed with another key", errUnreadable)
		}
		if end != nil {
			if l.End, err = d.opened(l.Key, "end", 0, end); err != nil {
				return fmt.Errorf("%w: sealed with another key", errUnreadable)
			}
		}
		d.jobs[l.Key], numbered[l.number] = l, l
		d.order = append(d.order, l)
	}
	if err := rows.Err(); err != nil {
		return err
	}
	pieces, err := d.db.QueryContext(ctx, "SELECT number, position, size FROM piece")
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, pieces.Close()) }()
	for pieces.Next() {
		var number int64
		var position, size uint64
		if err := pieces.Scan(&number, &position, &size); err != nil {
			return err
		}
		if l := numbered[number]; l != nil {
			l.sizes[position] = size
			d.bytes += size
		}
	}
	return pieces.Err()
}

func about(key Key, what string, position uint64) []byte {
	return fmt.Appendf(nil, "%s|%d|%s|%d", key.Job, key.Attempt, what, position)
}

func (d *Disk) sealed(key Key, what string, position uint64, plain []byte) []byte {
	return d.seal.Seal(nil, nil, plain, about(key, what, position)) //nolint:gosec // G407: this AEAD makes its own nonce
}

func (d *Disk) opened(key Key, what string, position uint64, sealed []byte) ([]byte, error) {
	return d.seal.Open(nil, nil, sealed, about(key, what, position))
}

// Jobs is Spool's.
func (d *Disk) Jobs() ([]Job, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	jobs := make([]Job, len(d.order))
	for i, l := range d.order {
		jobs[i] = l.Job
	}
	return jobs, nil
}

// Add is Spool's.
func (d *Disk) Add(key Key, spec []byte) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.jobs[key] != nil {
		return errHere
	}
	l := &line{Job: Job{Key: key, State: Waiting, Spec: slices.Clone(spec)}, sizes: map[uint64]uint64{}}
	if err := d.within(func(tx *sql.Tx) error {
		return tx.QueryRowContext(context.Background(),
			"INSERT INTO job (job, attempt, state, spec) VALUES (?, ?, ?, ?) RETURNING number",
			key.Job, key.Attempt, Waiting, d.sealed(key, "spec", 0, spec)).Scan(&l.number)
	}); err != nil {
		return err
	}
	d.jobs[key] = l
	d.order = append(d.order, l)
	return nil
}

// change writes what a job's row says now, then has memory say it too.
func (d *Disk) change(key Key, statement string, value any, then func(*line)) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	l := d.jobs[key]
	if l == nil {
		return ErrGone
	}
	if err := d.within(func(tx *sql.Tx) error { return exec(tx, statement, value, l.number) }); err != nil {
		return err
	}
	then(l)
	return nil
}

// Begin is Spool's.
func (d *Disk) Begin(key Key) error {
	return d.change(key, "UPDATE job SET state = ? WHERE number = ?", Running, func(l *line) { l.State = Running })
}

// Finish is Spool's.
func (d *Disk) Finish(key Key, end []byte) error {
	return d.change(key, fmt.Sprintf("UPDATE job SET state = %d, ending = ? WHERE number = ?", Finished),
		d.sealed(key, "end", 0, end), func(l *line) { l.State, l.End = Finished, slices.Clone(end) })
}

// Append is Spool's.
func (d *Disk) Append(key Key, index uint64, piece Piece) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	l, size := d.jobs[key], uint64(len(piece.Data))
	switch {
	case l == nil:
		return ErrGone
	case index != l.Produced:
		return errOrder
	case d.bytes+size > d.limit:
		return ErrFull
	}
	if left, err := d.free(); err != nil {
		return err
	} else if left < spare+size {
		return fmt.Errorf("%w: the disk has %d MB left", ErrFull, left>>20)
	}
	if err := d.within(func(tx *sql.Tx) error {
		if err := exec(tx, "INSERT INTO piece (number, position, compression, size, sha256, data) VALUES (?, ?, ?, ?, ?, ?)",
			l.number, index, int32(piece.Compression), size, piece.SHA256, d.sealed(key, "piece", index, piece.Data)); err != nil {
			return err
		}
		return exec(tx, "UPDATE job SET produced = ? WHERE number = ?", index+1, l.number)
	}); err != nil {
		return err
	}
	l.Produced++
	l.sizes[index] = size
	d.bytes += size
	return nil
}

// Piece is Spool's.
func (d *Disk) Piece(key Key, index uint64) (Piece, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	l := d.jobs[key]
	if l == nil {
		return Piece{}, ErrGone
	}
	var piece Piece
	var compression int32
	var sealed []byte
	err := d.db.QueryRowContext(context.Background(),
		"SELECT compression, sha256, data FROM piece WHERE number = ? AND position = ?", l.number, index,
	).Scan(&compression, &piece.SHA256, &sealed)
	if errors.Is(err, sql.ErrNoRows) {
		return Piece{}, ErrGone
	} else if err != nil {
		return Piece{}, kind(err)
	}
	piece.Compression = bridgev1.Compression(compression)
	if piece.Data, err = d.opened(key, "piece", index, sealed); err != nil {
		return Piece{}, ErrDamaged
	}
	return piece, nil
}

// Acknowledge is Spool's.
func (d *Disk) Acknowledge(key Key, next uint64) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	l := d.jobs[key]
	if l == nil {
		return ErrGone
	}
	next = min(next, l.Produced)
	if next <= l.Acknowledged {
		return nil
	}
	if err := d.within(func(tx *sql.Tx) error {
		if err := exec(tx, "DELETE FROM piece WHERE number = ? AND position < ?", l.number, next); err != nil {
			return err
		}
		return exec(tx, "UPDATE job SET acknowledged = ? WHERE number = ?", next, l.number)
	}); err != nil {
		return err
	}
	for ; l.Acknowledged < next; l.Acknowledged++ {
		d.bytes -= l.sizes[l.Acknowledged]
		delete(l.sizes, l.Acknowledged)
	}
	return nil
}

// Drop is Spool's.
func (d *Disk) Drop(key Key) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	l := d.jobs[key]
	if l == nil {
		return nil
	}
	if err := d.within(func(tx *sql.Tx) error { return exec(tx, "DELETE FROM job WHERE number = ?", l.number) }); err != nil {
		return err
	}
	for _, size := range l.sizes {
		d.bytes -= size
	}
	delete(d.jobs, key)
	d.order = slices.DeleteFunc(d.order, func(one *line) bool { return one == l })
	return d.shrink()
}

// Wipe is Spool's.
func (d *Disk) Wipe() error {
	d.mu.Lock()
	defer d.mu.Unlock()
	if err := d.within(func(tx *sql.Tx) error { return exec(tx, "DELETE FROM job") }); err != nil {
		return err
	}
	d.jobs, d.order, d.bytes = map[Key]*line{}, nil, 0
	return d.shrink()
}

// shrink gives the room nothing uses back to the disk. SQLite frees a page for each row it is asked for.
func (d *Disk) shrink() (err error) {
	rows, err := d.db.QueryContext(context.Background(), "PRAGMA incremental_vacuum")
	if err != nil {
		return kind(err)
	}
	defer func() { err = errors.Join(err, rows.Close()) }()
	for rows.Next() { //nolint:revive // there is nothing in them
	}
	return rows.Err()
}

// Bytes is Spool's.
func (d *Disk) Bytes() uint64 {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.bytes
}

// Limit is Spool's.
func (d *Disk) Limit(bytes uint64) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.limit = bytes
}

// Close is Spool's.
func (d *Disk) Close() error { return d.db.Close() }
