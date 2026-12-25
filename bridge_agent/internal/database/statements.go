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
}

// limiting is where an engine says how many rows it is to give.
type limiting int

const (
	limitLast limiting = iota // ... LIMIT ?
	topFirst                  // SELECT TOP n ...
	fetchLast                 // ... FETCH FIRST n ROWS ONLY
)

// dialect is how an engine writes what every engine is asked. The statements are those of dcs_connector_sdk.sql: both
// are held to contracts/examples/bridge/read_plans.json.
type dialect struct {
	open, shut string
	place      func(n int) string // of the nth value, from 1
	limit      limiting
	nowhere    string // what a SELECT of no table names
}

func question(int) string { return "?" }

var (
	postgresWords = &dialect{open: `"`, shut: `"`, place: func(n int) string { return "$" + strconv.Itoa(n) }}
	mysqlWords    = &dialect{open: "`", shut: "`", place: question}
	mssqlWords    = &dialect{open: "[", shut: "]", place: func(n int) string { return "@p" + strconv.Itoa(n) }, limit: topFirst}
	oracleWords   = &dialect{
		open: `"`, shut: `"`, place: func(n int) string { return ":" + strconv.Itoa(n) }, limit: fetchLast, nowhere: " FROM DUAL",
	}
)

// writer writes one statement about one table.
type writer struct {
	*dialect
	table string // as the statement names it
	text  strings.Builder
	bound []value
}

func (d *dialect) quote(name string) string {
	return d.open + strings.ReplaceAll(name, d.shut, d.shut+d.shut) + d.shut
}

func (d *dialect) about(t *table) *writer {
	w := &writer{dialect: d, table: d.quote(t.place.name)}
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

func (w *writer) bind(v value) {
	w.bound = append(w.bound, v)
	w.add(w.place(len(w.bound)))
}

func (w *writer) column(name string) string { return w.table + "." + w.quote(name) }

func (w *writer) compare(name, how string, v value) {
	w.add(w.column(name), how)
	w.bind(v)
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
		w.bind(whole(strconv.FormatUint(rows, 10)))
	case fetchLast:
		w.add(" FETCH FIRST ", strconv.FormatUint(rows, 10), " ROWS ONLY")
	case topFirst: // said
	}
	return w.done()
}

func (w *writer) done() statement { return statement{w.text.String(), w.bound} }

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
		w.add(w.column(name), " ASC")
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
	return w.done()
}

// repeats gives a row when some rows of the table share key, or lack a value of it.
func (d *dialect) repeats(t *table, key []string) statement {
	w := d.about(t)
	w.begin(1)
	w.bind(whole("1"))
	w.add(" AS anon_1 FROM ", w.table, " GROUP BY ")
	for i, name := range key {
		if i > 0 {
			w.add(", ")
		}
		w.add(w.column(name))
	}
	w.add(" HAVING count(*) > ")
	w.bind(whole("1"))
	for _, name := range key {
		w.add(" OR count(", w.column(name), ") = ")
		w.bind(whole("0"))
	}
	return w.end(1)
}

// probe asks for nothing: does it answer at all.
func (d *dialect) probe() statement {
	w := &writer{dialect: d}
	w.add("SELECT ")
	w.bind(whole("1"))
	w.add(" AS anon_1", w.nowhere)
	return w.done()
}
