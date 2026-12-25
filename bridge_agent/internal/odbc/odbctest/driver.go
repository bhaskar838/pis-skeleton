// Package odbctest is an ODBC driver for tests: it speaks as one does, over a SQLite database.
package odbctest

import (
	"cmp"
	"context"
	"database/sql"
	"encoding/hex"
	"fmt"
	"io"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"testing"

	_ "modernc.org/sqlite" // the database

	"dcs-pis.app/bridge/agent/internal/odbc"
)

// Driver is the driver, and its one data source; or, of Files, the one each connection names.
type Driver struct {
	About odbc.About
	// Keyed: it tells of primary keys, and of columns that are never empty. Access' driver does neither.
	Keyed bool
	// Before is asked before each question to the driver ("connect", "tables", or a statement). Its error is the
	// driver's; one that is no *odbc.Trouble ends the helper, as a crash does.
	Before func(question string) error
	// Opened are the connection strings it was given; Asked, the statements; Bound, what each of them bound.
	Opened, Asked []string
	Bound         [][]odbc.Bound
	// Started counts helpers, and Running those that have not ended.
	Started, Running int

	mu sync.Mutex
	db *sql.DB
}

var about = odbc.About{System: "SQLITE", Driver: "a test's", Quote: "`"}

// Files is a driver that opens the SQLite file a connection string names (DBQ), as Access' opens an Access file.
func Files() *Driver { return &Driver{About: about} }

// New is a driver whose data source holds what the statements make.
func New(t testing.TB, statements ...string) *Driver {
	t.Helper()
	db, err := sql.Open("sqlite", ":memory:")
	if err != nil {
		t.Fatal(err)
	}
	db.SetMaxOpenConns(1) // it is this connection's
	t.Cleanup(func() {
		if err := db.Close(); err != nil {
			t.Error(err)
		}
	})
	d := &Driver{db: db, About: about}
	d.Do(t, statements...)
	return d
}

// Do changes what the data source holds.
func (d *Driver) Do(t testing.TB, statements ...string) {
	t.Helper()
	for _, one := range statements {
		if _, err := d.db.ExecContext(context.Background(), one); err != nil {
			t.Fatalf("%s: %v", one, err)
		}
	}
}

type helper struct {
	io.Reader
	io.Writer
	hangUp func()
	kill   func()
	gone   chan struct{}
}

func (h helper) End() {
	h.hangUp()
	<-h.gone
}

func (h helper) Kill() {
	h.kill()
	<-h.gone
}

// Start starts a helper, for drivers of any bits.
func (d *Driver) Start(int) (odbc.Process, error) {
	questions, asks := io.Pipe()
	hears, answers := io.Pipe()
	h := helper{
		Reader: hears, Writer: asks, gone: make(chan struct{}),
		hangUp: func() { _ = asks.Close() }, kill: func() { _, _ = questions.Close(), hears.Close() },
	}
	d.mu.Lock()
	d.Started++
	d.Running++
	d.mu.Unlock()
	go func() {
		defer close(h.gone)
		err := odbc.Converse(questions, answers, func(asked *odbc.Open) (odbc.Source, error) {
			d.mu.Lock()
			d.Opened = append(d.Opened, asked.Connection)
			d.mu.Unlock()
			return d.open(asked.Connection)
		})
		_, _ = questions.CloseWithError(err), answers.CloseWithError(err)
		d.mu.Lock()
		d.Running--
		d.mu.Unlock()
	}()
	return h, nil
}

func (d *Driver) before(question string) error {
	if d.Before == nil {
		return nil
	}
	return d.Before(question)
}

func (d *Driver) open(connection string) (odbc.Source, error) {
	if err := d.before(odbc.Connecting); err != nil || d.db != nil {
		return open{d, d.db}, err
	}
	_, named, _ := strings.Cut(connection, "DBQ=")
	file, _, _ := strings.Cut(named, ";")
	db, err := sql.Open("sqlite", "file:"+file+"?mode=ro")
	if err != nil {
		return nil, trouble(odbc.Connecting, err)
	}
	return open{d, db}, nil
}

type open struct {
	*Driver
	db *sql.DB
}

func (o open) About() odbc.About { return o.Driver.About }

func (o open) Close() {
	if o.Driver.db == nil {
		_ = o.db.Close() //nolint:errcheck // read only
	}
}

// types are ODBC's numbers for the types a test's tables may have.
var types = map[string]int{
	"INTEGER": 4, "NUMERIC": 2, "DOUBLE": 8, "VARCHAR": 12, "CHAR": 1, "MOMENT": 93, "DAY": 91, "BIT": -7, "BYTES": -3,
}

func trouble(during string, err error) error {
	return &odbc.Trouble{State: "HY000", During: during + ": " + err.Error()}
}

func (o open) Find(only *odbc.Place) (found []odbc.Table, err error) {
	if err := o.before("tables"); err != nil {
		return nil, err
	}
	err = o.each("SELECT name, type FROM sqlite_schema WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite%'",
		func(cell []string) {
			at := odbc.Place{Name: cell[0]}
			if only == nil || at == *only {
				found = append(found, odbc.Table{Place: at, View: cell[1] == "view", Keyed: o.Keyed})
			}
		})
	return found, err
}

func (o open) Describe(t *odbc.Table) error {
	err := o.each("SELECT name, type, \"notnull\" OR pk, pk FROM pragma_table_info('"+t.Name+"') ORDER BY cid", func(cell []string) {
		declared, _, _ := strings.Cut(cell[1], "(")
		t.Columns = append(t.Columns, odbc.Column{
			Name: cell[0], Declared: cell[1], Type: types[declared], Nullable: !o.Keyed || cell[2] == "0",
		})
		if o.Keyed && cell[3] != "0" {
			t.Primary = append(t.Primary, cell[0])
		}
	})
	if err != nil {
		return err
	}
	last := ""
	// of an index of some rows only it does not say so, as PostgreSQL's drivers do not
	err = o.each("SELECT l.name, l.\"unique\", i.name FROM pragma_index_list('"+t.Name+"') l, "+
		"pragma_index_info(l.name) i ORDER BY l.name, i.seqno", func(cell []string) {
		if cell[0] != last {
			last = cell[0]
			t.Indexes = append(t.Indexes, odbc.Index{Name: last, Unique: cell[1] == "1"})
		}
		one := &t.Indexes[len(t.Indexes)-1]
		one.Columns = append(one.Columns, cell[2])
	})
	if err != nil {
		return err
	}
	return o.each("SELECT \"table\", \"from\", \"to\" FROM pragma_foreign_key_list('"+t.Name+"')", func(cell []string) {
		t.Foreign = append(t.Foreign, odbc.Reference{
			Columns: []string{cell[1]}, To: odbc.Place{Name: cell[0]}, Referred: []string{cell[2]},
		})
	})
}

func (o open) each(question string, take func(cell []string)) (err error) {
	rows, err := o.db.QueryContext(context.Background(), question)
	if err != nil {
		return trouble("look", err)
	}
	defer rows.Close() //nolint:errcheck // read only
	names, err := rows.Columns()
	if err != nil {
		return trouble("look", err)
	}
	cell, into := make([]string, len(names)), make([]any, len(names))
	for i := range cell {
		into[i] = &cell[i]
	}
	for rows.Next() {
		if err := rows.Scan(into...); err != nil {
			return trouble("look", err)
		}
		take(cell)
	}
	if err := rows.Err(); err != nil {
		return trouble("look", err)
	}
	return nil
}

var highestOf = regexp.MustCompile("^SELECT max\\(`([^`]+)`\\.`([^`]+)`\\)")

func (o open) Ask(asked *odbc.Ask, take func([]odbc.Cell) error) error {
	o.mu.Lock()
	o.Asked, o.Bound = append(o.Asked, asked.Text), append(o.Bound, asked.Bound)
	o.mu.Unlock()
	if err := o.before(asked.Text); err != nil {
		return err
	}
	var bound []any
	for _, one := range asked.Bound {
		if one.Text == nil {
			bound = append(bound, nil)
			continue
		}
		text := *one.Text
		if one.Type == types["MOMENT"] {
			text = strings.Replace(text, "T", " ", 1)
		}
		bound = append(bound, text)
	}
	highest := ""
	if of := highestOf.FindStringSubmatch(asked.Text); of != nil { // SQLite gives what it works out no type
		err := o.each("SELECT type FROM pragma_table_info('"+of[1]+"') WHERE name = '"+of[2]+"'", func(cell []string) { highest = cell[0] })
		if err != nil {
			return err
		}
	}
	rows, err := o.db.QueryContext(context.Background(), asked.Text, bound...)
	if err != nil {
		return trouble("execute", err)
	}
	defer rows.Close() //nolint:errcheck // read only
	columns, err := rows.ColumnTypes()
	if err != nil {
		return trouble("describe", err)
	}
	values, into, row := make([]any, len(columns)), make([]any, len(columns)), make([]odbc.Cell, len(columns))
	for i := range values {
		into[i] = &values[i]
	}
	for n := uint64(0); n < asked.Rows && rows.Next(); n++ {
		if err := rows.Scan(into...); err != nil {
			return trouble("read", err)
		}
		for i, v := range values {
			row[i] = cellOf(v, odbc.Column{Type: types[cmp.Or(columns[i].DatabaseTypeName(), highest)]}.Kind(), asked.Largest)
		}
		if err := take(row); err != nil {
			return err
		}
	}
	if err := rows.Err(); err != nil {
		return trouble("read", err)
	}
	return nil
}

// cellOf is a value in the words ODBC's drivers have for it: some leave out the 0 before a point.
func cellOf(v any, kind odbc.Kind, largest uint64) odbc.Cell {
	cell := odbc.Cell{Kind: kind}
	switch v := v.(type) {
	case nil:
		return odbc.Cell{}
	case []byte:
		cell.Raw = v
	case int64:
		cell.Text = strconv.FormatInt(v, 10)
	case float64:
		cell.Text = strconv.FormatFloat(v, 'f', -1, 64)
	default:
		cell.Text = fmt.Sprint(v)
	}
	switch kind {
	case odbc.Decimal:
		cell.Text = strings.Replace(" "+cell.Text, " 0.", " .", 1)
	case odbc.Truth:
		cell.Text = strconv.FormatBool(cell.Text != "0")
	case odbc.Moment:
		cell.Text = cell.Text[:19] // it keeps a fraction of a second, and does not say so
	case odbc.Bytes:
		if cell.Raw == nil {
			cell.Raw, _ = hex.DecodeString(cell.Text) //nolint:errcheck // a test's own
		}
		cell.Text = ""
	default:
		if largest > 0 && uint64(len(cell.Text)) > largest {
			cell.Text = cell.Text[:largest+1]
		}
	}
	return cell
}
