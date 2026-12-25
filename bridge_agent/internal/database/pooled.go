package database

import (
	"context"
	"database/sql"
	"errors"
	"time"

	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// pooled is what a session over one of database/sql's drivers stands on: one connection, of a pool of one.
type pooled struct {
	pool *sql.DB
	conn *sql.Conn
	// said is an error of the driver's as the engine wants it.
	said func(ctx context.Context, err error) error
	// patience is how long a statement may take, or each row of one whose rows are taken slowly.
	patience time.Duration
}

// close hangs up: a database takes back a transaction nobody ends.
func (p *pooled) close() {
	_ = p.conn.Close() //nolint:errcheck // it is over either way
	_ = p.pool.Close() //nolint:errcheck // it is over either way
}

func tooLate() error {
	return work.Fail(bridgev1.JobReason_JOB_REASON_TIMED_OUT, errors.New("no answer"))
}

// patient is ctx for one statement: a server that has gone away says nothing at all.
func (p *pooled) patient(ctx context.Context) (context.Context, context.CancelFunc) {
	return context.WithTimeoutCause(ctx, p.patience, tooLate())
}

// scanned asks for a statement's rows, each value as a V has it: sql.RawBytes for its text, any for what the driver makes
// of it. With slow, it is each row that is waited for, and not all of them: take may be slow.
func scanned[V any](
	ctx context.Context, p *pooled, text string, bound []any, slow bool, take func(types []*sql.ColumnType, row []V) error,
) error {
	ctx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	timer := time.AfterFunc(p.patience, func() { cancel(tooLate()) })
	defer timer.Stop()
	rows, err := p.conn.QueryContext(ctx, text, bound...)
	if err != nil {
		return p.said(ctx, err)
	}
	defer func() {
		cancel(nil) // first: closing rows that were not all read would read them
		_ = rows.Close()
	}()
	types, err := rows.ColumnTypes()
	if err != nil {
		return p.said(ctx, err)
	}
	row, into := make([]V, len(types)), make([]any, len(types))
	for i := range row {
		into[i] = &row[i]
	}
	for rows.Next() {
		if err := rows.Scan(into...); err != nil {
			return p.said(ctx, err)
		}
		if slow {
			timer.Stop()
		}
		if err := take(types, row); err != nil {
			return err
		}
		if slow {
			timer.Reset(p.patience)
		}
	}
	if err := rows.Err(); err != nil {
		return p.said(ctx, err)
	}
	return nil
}
