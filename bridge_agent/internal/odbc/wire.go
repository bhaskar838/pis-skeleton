// Package odbc reads databases through the ODBC drivers a computer has (P5-T5c, ADR-0179).
//
// A driver is somebody's old library. It may crash, hang, or be made for 32-bit programs only, so it never runs in the
// agent: a helper process has it, and speaks with the agent over its input and output (Serve and Client). The helper is
// this same program where drivers can be loaded into it (Native), or a small one it carries: for drivers of 32 bits on
// Windows, and on Linux for all, as the agent itself has nothing of C in it (ADR-0189). It does only what the agent asks:
// open a data source, say what it holds, run a SELECT the agent wrote.
package odbc

import (
	"fmt"
	"time"
)

// Trouble is what a driver says went wrong, without its words: they may hold what the database holds.
type Trouble struct {
	State  string // SQLSTATE; "" when it says none
	Native int32
	During string // Connecting, tables, read ...
}

// Connecting is Trouble.During before a data source is open.
const Connecting = "connect"

func (t *Trouble) Error() string {
	if t.State == "" {
		return "the ODBC driver failed: " + t.During
	}
	return fmt.Sprintf("the ODBC driver answered with SQLSTATE %s (%d): %s", t.State, t.Native, t.During)
}

// Installation is a data source set up on this computer. Bits are its driver's, 32 or 64.
type Installation struct {
	Name, Driver string
	Bits         int
}

// About is what a data source says of itself.
type About struct {
	System, Driver string
	// Quote is what a name is written in; "": names cannot be quoted.
	Quote string
	// Schemas says whether a statement may name a table's schema.
	Schemas bool
}

// Place is a table: its schema ("" where there are none) and its name.
type Place struct{ Schema, Name string }

// Table is a table or a view.
type Table struct {
	Place
	View    bool
	Rows    *uint64 // nil: the driver does not say
	Columns []Column
	// Keyed says whether the driver knows of primary keys at all: Access' does not.
	Keyed   bool
	Primary []string
	Indexes []Index
	Foreign []Reference
}

// Column is one of its columns. Type is SQL's number for its type.
type Column struct {
	Name, Declared string
	Type, Digits   int
	Size           uint64
	Nullable       bool
}

// Index is one of its indexes. Unique: of every row, over columns alone.
type Index struct {
	Name    string
	Unique  bool
	Columns []string
}

// Reference is a foreign key.
type Reference struct {
	Columns  []string
	To       Place
	Referred []string
}

// Kind is what a value is.
type Kind uint8

// A value's kinds. Null's text is empty; a Truth's is true or false; Bytes are in Raw; a Moment is written
// 2026-12-25 09:30:00 with six digits of a second or none.
const (
	Null Kind = iota
	Text
	Truth
	Whole
	Decimal
	Float
	Moment
	Day
	Clock
	Bytes
)

// Kind is what the column's values are.
func (c Column) Kind() Kind { return kindOf(c.Type) }

// kindOf is what values of a type are, by its number in ODBC.
func kindOf(number int) Kind {
	switch number {
	case -7: // BIT
		return Truth
	case -6, 5, 4, -5: // TINYINT, SMALLINT, INTEGER, BIGINT
		return Whole
	case 2, 3: // NUMERIC, DECIMAL
		return Decimal
	case 6, 7, 8: // FLOAT, REAL, DOUBLE
		return Float
	case 9, 91: // dates and times are numbered as in ODBC 2, or as in 3
		return Day
	case 10, 92:
		return Clock
	case 11, 93:
		return Moment
	case -2, -3, -4: // BINARY, VARBINARY, LONGVARBINARY
		return Bytes
	default:
		return Text
	}
}

// Cell is one value.
type Cell struct {
	Kind Kind
	Text string
	Raw  []byte
}

// Bound is a value a statement binds, as text, for a column of that type. nil: null.
type Bound struct {
	Text         *string
	Type, Digits int
	Size         uint64
}

// Open signs in. Connection is a connection string, which holds the password.
type Open struct {
	Connection string
	Within     time.Duration
}

// Look asks what is there: one table, or all of them, Most at the most.
type Look struct {
	Only *Place
	Most int
}

// Ask is one SELECT.
type Ask struct {
	Text    string
	Bound   []Bound
	Rows    uint64 // at the most
	Largest uint64 // a value above it is cut somewhere after it
	Within  time.Duration
}

// Request is one question. A helper answers one after the other; the first is Open.
type Request struct {
	Open *Open
	Look *Look
	Ask  *Ask
}

// Reply is a piece of an answer. The last has Done.
type Reply struct {
	Speaks  int // the first a helper says, before any question
	About   *About
	Tables  []Table
	More    int
	Rows    [][]Cell
	Trouble *Trouble
	Done    bool
}
