package database

import (
	"bytes"
	"context"
	"errors"
	"io"
	"math"
	"slices"
	"time"

	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	firstRows = 1_000    // a page's before the size of the table's rows is known
	pageBytes = 16 << 20 // what a page aims at
	fullBytes = 64 << 20 // where a page ends, however many rows were asked for: it is held in memory
	maxParts  = 2000     // JobFinished.parts
	// patience is how long a session is kept while the job rests. A longer rest is until the office closes.
	patience = 5 * time.Second
)

// errFull ends a page before its last row.
var errFull = errors.New("the page is full")

// reading reads one table for one job (ADR-0152 §6), in one of three ways: page by page in its key's order; the rows
// whose cursor is what the job says or later, in the cursor's order and then the key's; or, with no key, all at once.
//
// A page is a statement of its own, in a transaction of its own (ADR-0192), and is in memory before it goes to the spool:
// the database never waits for the office's line, and holds nothing for a job that rests, for hours, between two pages.
type reading struct {
	open    func(context.Context) (session, error)
	session session // nil: none is open
	table   *table
	spec    *bridgev1.ReadTable
	out     work.Output
	until   time.Time // when it stops, to go on in the next job

	page  page
	parts int
	done  *bridgev1.TableRead
}

func notValid(words string) error {
	return work.Fail(bridgev1.JobReason_JOB_REASON_NOT_VALID, errors.New(words))
}

func (r *reading) hangUp() {
	if r.session != nil {
		r.session.close()
		r.session = nil
	}
}

// letGo has the database keep nothing for a job that is about to do something else than ask it.
func (r *reading) letGo(ctx context.Context, done bool) {
	if r.session != nil && (done || r.session.release(ctx) != nil) {
		r.hangUp()
	}
}

func (r *reading) connect(ctx context.Context) (err error) {
	if r.session == nil {
		r.session, err = r.open(ctx)
	}
	return err
}

// query asks for all of a statement's rows. A take that has enough leaves no session.
func (r *reading) query(ctx context.Context, asked statement, take func([]value) error) error {
	if err := r.connect(ctx); err != nil {
		return err
	}
	err := r.session.query(ctx, asked, take)
	if err != nil {
		r.hangUp()
	}
	return err
}

func (r *reading) read(ctx context.Context) error {
	if err := r.connect(ctx); err != nil {
		return err
	}
	at := place{r.spec.GetTable().GetNamespace(), r.spec.GetTable().GetName()}
	found, err := r.session.table(ctx, at)
	if err != nil {
		return err
	}
	if found == nil || len(found.columns) == 0 {
		return work.Fail(bridgev1.JobReason_JOB_REASON_TABLE_NOT_FOUND, nil)
	}
	r.table = found
	r.page.begin(found, r.spec.GetLimits().GetMaxValueBytes())
	key, cursor := r.spec.GetKey(), r.spec.GetCursor()
	for _, name := range key {
		if _, there := found.column(name); !there {
			return notValid("a column of the key is not in the table")
		}
	}
	if of, there := found.column(cursor); cursor != "" &&
		(!there || of.cursor == bridgev1.CursorKind_CURSOR_KIND_UNSPECIFIED) {
		return notValid("the column changes are read by is not in the table, or cannot be one")
	}
	if len(key) == 0 {
		return r.whole(ctx)
	}
	since, position := heard(r.spec.GetSince()), r.position()
	if r.spec.GetSince() != nil {
		if since == nil {
			return notValid("changes are read from a value")
		}
		return r.pages(ctx, append([]string{cursor}, key...), since, position)
	}
	if position == nil {
		if err := r.start(ctx, key, cursor); err != nil {
			return err
		}
	}
	return r.pages(ctx, key, nil, position)
}

func (r *reading) position() []value {
	var position []value
	for _, one := range r.spec.GetPosition() {
		position = append(position, heard(one))
	}
	return position
}

// start is before a table's first page: is its key one, and how far has its cursor come.
func (r *reading) start(ctx context.Context, key []string, cursor string) error {
	if !r.table.holds(key) {
		repeats := false
		err := r.query(ctx, r.session.words().repeats(r.table, key), func([]value) error {
			repeats = true
			return nil
		})
		if err != nil {
			return err
		}
		if repeats {
			return work.Fail(bridgev1.JobReason_JOB_REASON_KEY_NOT_UNIQUE, nil)
		}
	}
	if cursor == "" {
		return nil
	}
	below, err := r.below(ctx, cursor)
	if err != nil {
		return err
	}
	return r.query(ctx, r.session.words().highest(r.table, cursor, below), func(row []value) (err error) {
		if _, none := row[0].(noDate); row[0] != nil && !none {
			r.done.HighWater, err = said(row[0])
		}
		return err
	})
}

// below is up to where the changes a column tells can be read now; nil: all of them.
func (r *reading) below(ctx context.Context, cursor string) (below value, err error) {
	of, _ := r.table.column(cursor)
	under := r.session.words().under
	if under == nil || under(of).text == "" {
		return nil, nil
	}
	err = r.query(ctx, under(of), func(row []value) error {
		below = row[0]
		return nil
	})
	if err == nil && below == nil {
		err = work.Fail(bridgev1.JobReason_JOB_REASON_SOURCE_ERROR, errors.New("the database does not say what is under way"))
	}
	return below, err
}

// size is how many rows the next page asks for: most, or fewer when the table's rows are large.
type size struct{ rows, most uint64 }

// next is after a page of rows came to bytes. A page grows at most tenfold at a time.
func (s *size) next(rows, bytes uint64) {
	fits := pageBytes * rows / max(bytes, 1)
	s.rows = max(1, min(s.most, fits, s.rows*10))
}

func (r *reading) pages(ctx context.Context, order []string, since value, position []value) error {
	most := uint64(r.spec.GetLimits().GetPageRows())
	asks := size{rows: min(firstRows, most), most: most}
	var ordering []int
	for _, name := range order {
		ordering = append(ordering, slices.IndexFunc(r.table.columns, func(c column) bool { return c.name == name }))
	}
	for {
		if err := r.connect(ctx); err != nil {
			return err
		}
		among := changes{since: since}
		if since != nil {
			var err error
			if among.below, err = r.below(ctx, order[0]); err != nil {
				return err
			}
		}
		r.page.clear()
		err := r.query(ctx, r.session.words().page(r.table, order, among, position, asks.rows), func(row []value) error {
			r.page.add(row)
			if r.page.body.Len() >= fullBytes {
				return errFull
			}
			return nil
		})
		full := errors.Is(err, errFull)
		if err != nil && !full {
			return err
		}
		rows, bytes := r.page.rows, uint64(r.page.body.Len()) //nolint:gosec // a length
		last := !full && rows < asks.rows
		r.letGo(ctx, last)
		if rows > 0 {
			before := position
			position = r.page.at(ordering)
			if err := r.send(); err != nil {
				return err
			}
			// A key that moves on nowhere would be read for ever: a value the database keeps finer than it says it.
			if slices.Equal(position, before) {
				return work.Fail(bridgev1.JobReason_JOB_REASON_SOURCE_ERROR, errors.New("a page ends where the last one did"))
			}
		}
		if last {
			r.done.Complete = true
			return nil
		}
		if r.done.GetRows() >= r.spec.GetLimits().GetMaxRows() || r.parts == maxParts || !time.Now().Before(r.until) {
			r.done.Position, err = saidAll(position)
			if err != nil {
				return notValid(err.Error())
			}
			return nil
		}
		asks.next(rows, bytes)
		if err := r.rest(); err != nil {
			return err
		}
	}
}

// rest lets the job wait where it must. A session that may not be there any more afterwards is not gone on with.
func (r *reading) rest() error {
	began := time.Now()
	if err := r.out.Rest(); err != nil {
		return err
	}
	if time.Since(began) > patience {
		r.hangUp()
	}
	return nil
}

// whole is a table none of whose columns tell its rows apart: there is no place in it to go on from, so it is read in one
// statement, without a rest, and not at all when it is too large for one job.
func (r *reading) whole(ctx context.Context) error {
	most, held := r.spec.GetLimits().GetMaxRows(), uint64(r.spec.GetLimits().GetPageRows())
	large := work.Fail(bridgev1.JobReason_JOB_REASON_TABLE_TOO_LARGE, nil)
	r.page.clear()
	asked := r.session.words().all(r.table, min(most, math.MaxInt64-1)+1)
	err := r.session.stream(ctx, asked, func(row []value) error {
		if r.done.GetRows()+r.page.rows == most {
			return large
		}
		r.page.add(row)
		if r.page.rows < held && r.page.body.Len() < pageBytes {
			return nil
		}
		if r.parts == maxParts-1 { // the last one is for the rest of the rows, if they are few
			return large
		}
		err := r.send()
		r.page.clear()
		return err
	})
	r.hangUp()
	if err != nil {
		return err
	}
	if r.page.rows > 0 {
		if err := r.send(); err != nil {
			return err
		}
	}
	r.done.Complete = true
	return nil
}

// send keeps the page as a part of the job.
func (r *reading) send() error {
	part := &bridgev1.Part{Content: &bridgev1.Part_Rows{Rows: &bridgev1.RowsPart{Rows: r.page.rows}}}
	err := r.out.Part(part, func(into io.Writer) error {
		_, err := into.Write(r.page.body.Bytes())
		return err
	})
	if err != nil {
		return err
	}
	r.parts++
	r.done.Rows += r.page.rows
	r.done.ValuesTooLarge += r.page.tooLarge
	return nil
}

// page is some of a table's rows, a JSON object a line.
type page struct {
	before [][]byte // what comes before each value: `{"id":`, `,"name":`
	most   uint64   // bytes of a value
	body   bytes.Buffer
	last   []value

	rows, tooLarge uint64
}

func (p *page) begin(t *table, most uint64) {
	p.most = most
	for i, c := range t.columns {
		var name bytes.Buffer
		if i == 0 {
			name.WriteByte('{')
		} else {
			name.WriteByte(',')
		}
		writeText(&name, c.name)
		name.WriteByte(':')
		p.before = append(p.before, name.Bytes())
	}
}

func (p *page) clear() {
	p.body.Reset()
	p.rows, p.tooLarge = 0, 0
}

func (p *page) add(row []value) {
	for i, v := range row {
		p.body.Write(p.before[i])
		_, left := v.(tooLarge)
		if text, is := v.(string); left || is && uint64(len(text)) > p.most {
			p.tooLarge++
			v = nil
		}
		write(&p.body, v)
	}
	p.body.WriteString("}\n")
	p.last = append(p.last[:0], row...)
	p.rows++
}

// at is the last row's values in some columns.
func (p *page) at(columns []int) []value {
	values := make([]value, 0, len(columns))
	for _, i := range columns {
		values = append(values, p.last[i])
	}
	return values
}
