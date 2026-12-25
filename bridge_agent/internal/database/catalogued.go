package database

import (
	"maps"
	"slices"
	"strconv"
)

// catalogued is a row of what a database says of itself: words, and "" for none. Its first is the table it is about.
type catalogued []string

// inPlace puts rows in the order of a number they have.
func inPlace(rows []catalogued, number int) []catalogued {
	at := func(row catalogued) int {
		n, _ := strconv.Atoi(row[number]) //nolint:errcheck // a number the database gives
		return n
	}
	slices.SortStableFunc(rows, func(a, b catalogued) int { return at(a) - at(b) })
	return rows
}

// heldBy is what a constraint or an index holds a table's rows to.
type heldBy struct {
	of    string
	is    []string // what its rows say between its name and a column's
	first string
	names []string
	apart bool // DCS reads all of its columns, and none can be empty: if it is unique, it tells the rows apart
}

// grouped are the constraints or indexes of rows that each name one column of one: a table, the constraint, what it is,
// the column and its place.
func grouped(rows []catalogued, by map[string]*table) (all []*heldBy) {
	of := map[[2]string]*heldBy{}
	for _, row := range rows {
		t, field := by[row[0]], row[len(row)-2]
		if t == nil {
			continue
		}
		at := [2]string{row[0], row[1]}
		if of[at] == nil {
			of[at] = &heldBy{of: row[0], is: row[2 : len(row)-2], first: field, apart: true}
			all = append(all, of[at])
		}
		is, there := t.column(field)
		of[at].names, of[at].apart = append(of[at].names, field), of[at].apart && there && !is.nullable
	}
	return all
}

// referring gives the tables their foreign keys, from rows that each name one column of one: a table, the constraint, the
// column, and the schema, the table and the column it refers to.
func referring(rows []catalogued, by map[string]*table) {
	at := map[[2]string]int{}
	for _, row := range rows {
		t := by[row[0]]
		if t == nil {
			continue
		}
		i, known := at[[2]string{row[0], row[1]}]
		if !known {
			i = len(t.foreign)
			at[[2]string{row[0], row[1]}] = i
			t.foreign = append(t.foreign, reference{to: place{row[3], row[4]}})
		}
		t.foreign[i].columns = append(t.foreign[i].columns, row[2])
		t.foreign[i].referred = append(t.foreign[i].referred, row[5])
	}
}

// index says that a column is the first of an index.
func (t *table) index(name string) {
	if i := slices.IndexFunc(t.columns, func(c column) bool { return c.name == name }); i >= 0 {
		t.columns[i].indexed = true
	}
}

// described are the tables that have a column the agent reads, by name.
func described(by map[string]*table) (all []*table) {
	for _, name := range slices.Sorted(maps.Keys(by)) {
		if len(by[name].columns) > 0 {
			all = append(all, by[name])
		}
	}
	return all
}
