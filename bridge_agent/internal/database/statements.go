package database

import (
	"strconv"
	"strings"
)

// statement is one SELECT, and the values it binds in the order of their places. There is no other kind, and no word in
// one comes from DCS: names are those the database gave, each quoted, and what a job says is bound (ADR-0177).
type statement struct {
	text   string
	values []value
	// What a value is compared with, one for each: some drivers must be told its type.
	columns []column
	at      []int  // where in text each value's place is
	rows    uint64 // how many it gives at the most
}

// limiting is where an engine says how many rows it is to give.
type limiting int

const (
	limitLast limiting = iota // ... LIMIT ?
	topFirst                  // SELECT TOP n ...
	fetchLast                 // ... FETCH FIRST n ROWS ONLY
	nowhere                   // no word for it: whoever asks stops after statement.rows
)

// dialect is how an engine writes what every engine is asked. The statements are those of dcs_connector_sdk.sql: both
// are held to contracts/examples/bridge/read_plans.json.
type dialect struct {
	open, shut string
	place      func(n int) string // of the nth value, from 1
	limit      limiting
	nothing    string // what a SELECT of no table names
	// How a key's column is put in order and compared, for a column the engine would order one way and compare another; nil:
	// as it is.
	ordered func(c column, written string) string
	plain   bool // the agent's own numbers are written, not bound: a driver may take a bound value in a comparison only
}

func question(int) string { return "?" }

var (
	postgresWords = &dialect{open: `"`, shut: `"`, place: func(n int) string { return "$" + strconv.Itoa(n) }}
	mysqlWords    = &dialect{open: "`", shut: "`", place: question, ordered: mysqlOrdered}
	mssqlWords    = &dialect{open: "[", shut: "]", place: func(n int) string { return "@p" + strconv.Itoa(n) }, limit: topFirst}
	oracleWords   = &dialect{
		open: `"`, shut: `"`, place: func(n int) string { return ":" + strconv.Itoa(n) }, limit: fetchLast, nothing: " FROM DUAL",
	}
)

// writer writes one statement about one table.
type writer struct {
	*dialect
	of    *table
	table string // as the statement names it
	text  strings.Builder
	is    statement
}

func (d *dialect) quote(name string) string {
	return d.open + strings.ReplaceAll(name, d.shut, d.shut+d.shut) + d.shut
}

func (d *dialect) about(t *table) *writer {
	w := &writer{dialect: d, of: t, table: d.quote(t.place.name)}
	if t.place.namespace != "" {
		w.table = d.quote(t.place.namespace) + "." + w.table
	}
	return w
}

func (w *writer) add(words ...string) {
	for _, word := range words {
		w.text.WriteString(word)
	}
}

func (w *writer) bind(v value, beside column) {
	w.is.values, w.is.columns = append(w.is.values, v), append(w.is.columns, beside)
	w.is.at = append(w.is.at, w.text.Len())
	w.add(w.place(len(w.is.values)))
}

// number is one of the agent's own.
func (w *writer) number(digits string) {
	if w.plain {
		w.add(digits)
		return
	}
	w.bind(whole(digits), column{})
}

func (w *writer) column(name string) string { return w.table + "." + w.quote(name) }

// order is a column as the table's rows are put in order by it.
func (w *writer) order(name string) string {
	if of, _ := w.of.column(name); w.ordered != nil {
		return w.ordered(of, w.column(name))
	}
	return w.column(name)
}

func (w *writer) compare(name, how string, v value) {
	w.add(w.order(name), how)
	beside, _ := w.of.column(name)
	w.bind(v, beside)
}

func (w *writer) begin(rows uint64) {
	w.add("SELECT ")
	if w.limit == topFirst {
		w.add("TOP ", strconv.FormatUint(rows, 10), " ")
	}
}

func (w *writer) end(rows uint64) statement {
	switch w.limit {
	case limitLast:
		w.add(" LIMIT ")
		w.number(strconv.FormatUint(rows, 10))
	case fetchLast:
		w.add(" FETCH FIRST ", strconv.FormatUint(rows, 10), " ROWS ONLY")
	case topFirst, nowhere: // said already, or never
	}
	return w.done(rows)
}

func (w *writer) done(rows uint64) statement {
	w.is.text, w.is.rows = w.text.String(), rows
	return w.is
}

func (w *writer) columns(t *table) {
	for i, column := range t.columns {
		if i > 0 {
			w.add(", ")
		}
		w.add(w.column(column.name))
	}
	w.add(" FROM ", w.table)
}

// page is one keyset page: rows in order's order, after position (nil: from the start), and whose first ordering column
// is since or later (nil: any).
func (d *dialect) page(t *table, order []string, since value, position []value, rows uint64) statement {
	w := d.about(t)
	w.begin(rows)
	w.columns(t)
	switch {
	case since != nil && position != nil:
		w.add(" WHERE ")
		w.compare(order[0], " >= ", since)
		w.add(" AND (")
		w.after(order, position)
		w.add(")")
	case since != nil:
		w.add(" WHERE ")
		w.compare(order[0], " >= ", since)
	case position != nil:
		w.add(" WHERE ")
		w.after(order, position)
	}
	w.add(" ORDER BY ")
	for i, name := range order {
		if i > 0 {
			w.add(", ")
		}
		w.add(w.order(name), " ASC")
	}
	return w.end(rows)
}

// after is k1 > v1 OR k1 = v1 AND k2 > v2 ..., which every engine reads alike.
func (w *writer) after(order []string, position []value) {
	for i, name := range order {
		if i > 0 {
			w.add(" OR ")
		}
		for j, before := range order[:i] {
			w.compare(before, " = ", position[j])
			w.add(" AND ")
		}
		w.compare(name, " > ", position[i])
	}
}

// all is a table's rows in no order.
func (d *dialect) all(t *table, rows uint64) statement {
	w := d.about(t)
	w.begin(rows)
	w.columns(t)
	return w.end(rows)
}

// highest is a column's highest value.
func (d *dialect) highest(t *table, column string) statement {
	w := d.about(t)
	w.add("SELECT max(", w.column(column), ") AS max_1 FROM ", w.table)
	return w.done(1)
}

// repeats gives a row when some rows of the table share key, or lack a value of it.
func (d *dialect) repeats(t *table, key []string) statement {
	w := d.about(t)
	w.begin(1)
	w.number("1")
	w.add(" AS anon_1 FROM ", w.table, " GROUP BY ")
	for i, name := range key {
		if i > 0 {
			w.add(", ")
		}
		w.add(w.column(name))
	}
	w.add(" HAVING count(*) > ")
	w.number("1")
	for _, name := range key {
		w.add(" OR count(", w.column(name), ") = ")
		w.number("0")
	}
	return w.end(1)
}

// lacks gives a row when some row of the table has no value in one of key's columns.
func (d *dialect) lacks(t *table, key []string) statement {
	w := d.about(t)
	w.begin(1)
	w.number("1")
	w.add(" AS anon_1 FROM ", w.table, " WHERE ")
	for i, name := range key {
		if i > 0 {
			w.add(" OR ")
		}
		w.add(w.column(name), " IS NULL")
	}
	return w.end(1)
}

// probe asks for nothing: does it answer at all.
func (d *dialect) probe() statement {
	w := &writer{dialect: d}
	w.add("SELECT ")
	w.number("1")
	w.add(" AS anon_1", w.nothing)
	return w.done(1)
}
