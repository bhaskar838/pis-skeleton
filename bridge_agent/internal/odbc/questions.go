//go:build windows || (linux && cgo)

package odbc

import (
	"fmt"
	"math"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"time"
	"unsafe"
)

// maxCell is of a cell of a catalogue: a name, a remark.
const maxCell = 4096

// About is Source's.
func (c *connection) About() About {
	quote := c.infoText(infoQuote)
	if quote == " " { // SQL's word for none
		quote = ""
	}
	return About{
		System: c.infoText(infoDBMS), Driver: c.infoText(infoDriver), Quote: quote,
		Schemas: c.infoNumber(infoSchemaUse)&schemaInSelect != 0,
	}
}

// catalogue asks a catalogue function and hands take each of its rows, whose columns are numbered from 1.
func (c *connection) catalogue(during string, code int16, take func(cell func(column int) string) error) error {
	if !good(code) {
		return c.failed(during)
	}
	for {
		more, err := c.next()
		if err != nil || !more {
			c.begin()
			return err
		}
		var failed error
		at := 0
		err = take(func(column int) string {
			if column <= at { // a driver need not give a cell twice, nor one before the last
				failed = fmt.Errorf("column %d after %d", column, at)
				return ""
			}
			at = column
			text, _, err := c.text(column, maxCell)
			if err != nil {
				failed = err
			}
			return text
		})
		if failed != nil {
			err = failed
		}
		if err != nil {
			return err
		}
	}
}

// Find is Source's. A table of the system's own is none.
func (c *connection) Find(only *Place) (found []Table, err error) {
	var schema, name *string
	if only != nil {
		if name = &only.Name; only.Schema != "" {
			schema = &only.Schema
		}
	}
	atSchema, schemaLength := optional(schema)
	atName, nameLength := optional(name)
	c.begin()
	code := went(c.tables.Call(c.stmt, 0, 0, uintptr(unsafe.Pointer(atSchema)), arg(schemaLength),
		uintptr(unsafe.Pointer(atName)), arg(nameLength), 0, 0))
	err = c.catalogue("tables", code, func(cell func(int) string) error {
		t := Table{Place: Place{Schema: cell(2), Name: cell(3)}}
		switch kind := strings.ToUpper(cell(4)); kind {
		case "TABLE", "BASE TABLE", "SYNONYM", "ALIAS", "LINK", "PASS-THROUGH":
		case "VIEW", "MATERIALIZED VIEW", "MATVIEW":
			t.View = true
		default:
			return nil
		}
		// a name asked for is a pattern, in which _ is any letter
		if only == nil || t.Place == *only {
			found = append(found, t)
		}
		return nil
	})
	return found, err
}

// Describe is Source's.
func (c *connection) Describe(t *Table) error {
	schema := &t.Schema
	if t.Schema == "" {
		schema = nil
	}
	atSchema, schemaLength := optional(schema)
	atName, nameLength := optional(&t.Name)
	c.begin()
	code := went(c.columns.Call(c.stmt, 0, 0, uintptr(unsafe.Pointer(atSchema)), arg(schemaLength),
		uintptr(unsafe.Pointer(atName)), arg(nameLength), 0, 0))
	err := c.catalogue("columns", code, func(cell func(int) string) error {
		in, of := cell(2), cell(3)
		if of != t.Name || in != t.Schema { // that pattern again
			return nil
		}
		one := Column{Name: cell(4)}
		one.Type, _ = strconv.Atoi(cell(5)) //nolint:errcheck // 0: unknown, and read as text
		one.Declared = cell(6)
		one.Size, _ = strconv.ParseUint(cell(7), 10, 32) //nolint:errcheck // 0: it does not say
		one.Digits, _ = strconv.Atoi(cell(9))            //nolint:errcheck // as above
		one.Nullable = cell(11) != "0"
		t.Columns = append(t.Columns, one)
		return nil
	})
	if err != nil {
		return err
	}
	if t.View {
		return nil
	}
	// Many drivers know nothing of keys: what one cannot say is not there.
	t.Primary, t.Keyed = c.primary(atSchema, schemaLength, atName, nameLength)
	c.indexes(t, atSchema, schemaLength, atName, nameLength)
	t.Foreign = c.foreign(atSchema, schemaLength, atName, nameLength)
	return nil
}

func (c *connection) primary(atSchema *uint16, schemaLength int, atName *uint16, nameLength int) (names []string, known bool) {
	type part struct {
		name string
		at   int
	}
	var parts []part
	c.begin()
	code := went(c.primaryKeys.Call(c.stmt, 0, 0, uintptr(unsafe.Pointer(atSchema)), arg(schemaLength),
		uintptr(unsafe.Pointer(atName)), arg(nameLength)))
	err := c.catalogue("keys", code, func(cell func(int) string) error {
		name := cell(4)
		at, err := strconv.Atoi(cell(5))
		parts = append(parts, part{name, at})
		return err
	})
	if err != nil {
		return nil, false
	}
	slices.SortFunc(parts, func(a, b part) int { return a.at - b.at })
	for _, one := range parts {
		names = append(names, one.name)
	}
	return names, true
}

// indexes adds the table's indexes, and how many rows it has by the driver's own count.
func (c *connection) indexes(t *Table, atSchema *uint16, schemaLength int, atName *uint16, nameLength int) {
	by := map[string]int{}
	c.begin()
	code := went(c.statistics.Call(c.stmt, 0, 0, uintptr(unsafe.Pointer(atSchema)), arg(schemaLength),
		uintptr(unsafe.Pointer(atName)), arg(nameLength), indexAll, quick))
	err := c.catalogue("indexes", code, func(cell func(int) string) error {
		notUnique, name := cell(4), cell(6)
		if kind, err := strconv.Atoi(cell(7)); err == nil && kind == statOfTable {
			if rows, err := strconv.ParseUint(cell(11), 10, 64); err == nil {
				t.Rows = &rows
			}
			return nil
		}
		at, _ := strconv.Atoi(cell(8)) //nolint:errcheck // 0: no place in it
		column, filter := cell(9), cell(13)
		i, known := by[name]
		if !known {
			i = len(t.Indexes)
			by[name] = i
			t.Indexes = append(t.Indexes, Index{Name: name, Unique: notUnique == "0"})
		}
		one := &t.Indexes[i]
		if column == "" || filter != "" || at != len(one.Columns)+1 { // an expression; not of every row; out of order
			one.Unique = false
		}
		one.Columns = append(one.Columns, column)
		return nil
	})
	if err != nil {
		t.Indexes = nil
	}
}

func (c *connection) foreign(atSchema *uint16, schemaLength int, atName *uint16, nameLength int) (found []Reference) {
	c.begin()
	code := went(c.foreignKeys.Call(c.stmt, 0, 0, 0, 0, 0, 0, 0, 0, uintptr(unsafe.Pointer(atSchema)), arg(schemaLength),
		uintptr(unsafe.Pointer(atName)), arg(nameLength)))
	err := c.catalogue("foreign keys", code, func(cell func(int) string) error {
		to := Place{Schema: cell(2), Name: cell(3)}
		referred, column := cell(4), cell(8)
		if at := cell(9); at == "1" || len(found) == 0 {
			found = append(found, Reference{To: to})
		}
		last := &found[len(found)-1]
		last.Columns, last.Referred = append(last.Columns, column), append(last.Referred, referred)
		return nil
	})
	if err != nil {
		return nil
	}
	return found
}

// how a type of ODBC is read.
type reader func(c *connection, column int, most uint64) (Cell, error)

func readerOf(kind int) reader {
	switch is := kindOf(kind); is {
	case Truth:
		return readBit
	case Float:
		if kind == typeFloat {
			return readFloat
		}
		return readDouble
	case Day:
		return readDate
	case Clock:
		return readTime
	case Moment:
		return readTimestamp
	case Bytes:
		return readBinary
	default:
		if kind == typeFixed || kind == typeFixedWide {
			return readFixed
		}
		return readAs(is)
	}
}

func readAs(kind Kind) reader {
	return func(c *connection, column int, most uint64) (Cell, error) {
		text, there, err := c.text(column, most)
		if err != nil || !there {
			return Cell{}, err
		}
		return Cell{Kind: kind, Text: text}, nil
	}
}

// readFixed is text of a fixed width without the spaces that fill it up.
func readFixed(c *connection, column int, most uint64) (Cell, error) {
	cell, err := readAs(Text)(c, column, most)
	cell.Text = strings.TrimRight(cell.Text, " ")
	return cell, err
}

func readBit(c *connection, column int, _ uint64) (Cell, error) {
	var bit byte
	there, err := c.fixed(column, typeBit, unsafe.Pointer(&bit), 1)
	if err != nil || !there {
		return Cell{}, err
	}
	return Cell{Kind: Truth, Text: strconv.FormatBool(bit != 0)}, nil
}

func readDouble(c *connection, column int, _ uint64) (Cell, error) {
	var number float64
	there, err := c.fixed(column, typeDouble, unsafe.Pointer(&number), 8)
	if err != nil || !there {
		return Cell{}, err
	}
	return Cell{Kind: Float, Text: strconv.FormatFloat(number, 'g', -1, 64)}, nil
}

func readFloat(c *connection, column int, _ uint64) (Cell, error) {
	var number float32
	there, err := c.fixed(column, typeFloat, unsafe.Pointer(&number), 4)
	if err != nil || !there {
		return Cell{}, err
	}
	return Cell{Kind: Float, Text: strconv.FormatFloat(float64(number), 'g', -1, 32)}, nil
}

// How ODBC has a date, a time of day and both.
type (
	odbcDate struct {
		year       int16
		month, day uint16
	}
	odbcTime      struct{ hour, minute, second uint16 }
	odbcTimestamp struct {
		odbcDate
		odbcTime
		billionths uint32
	}
)

// words are the day, and what is said after it, and after its time, of one before the year 1.
func (d odbcDate) words() (day, era string) {
	year := int(d.year)
	if year < 0 {
		year, era = -year, " BC"
	}
	return fmt.Sprintf("%04d-%02d-%02d", year, d.month, d.day), era
}

func readDate(c *connection, column int, _ uint64) (Cell, error) {
	var at odbcDate
	there, err := c.fixed(column, typeDate, unsafe.Pointer(&at), unsafe.Sizeof(at))
	if err != nil || !there {
		return Cell{}, err
	}
	day, era := at.words()
	return Cell{Kind: Day, Text: day + era}, nil
}

func readTime(c *connection, column int, _ uint64) (Cell, error) {
	var at odbcTime
	there, err := c.fixed(column, typeTime, unsafe.Pointer(&at), unsafe.Sizeof(at))
	if err != nil || !there {
		return Cell{}, err
	}
	return Cell{Kind: Clock, Text: fmt.Sprintf("%02d:%02d:%02d", at.hour, at.minute, at.second)}, nil
}

func readTimestamp(c *connection, column int, _ uint64) (Cell, error) {
	var at odbcTimestamp
	there, err := c.fixed(column, typeTimestamp, unsafe.Pointer(&at), unsafe.Sizeof(at))
	if err != nil || !there {
		return Cell{}, err
	}
	day, era := at.words()
	text := day + fmt.Sprintf(" %02d:%02d:%02d", at.hour, at.minute, at.second)
	if at.billionths != 0 {
		text += fmt.Sprintf(".%06d", at.billionths/1000)
	}
	return Cell{Kind: Moment, Text: text + era}, nil
}

func readBinary(c *connection, column int, most uint64) (Cell, error) {
	raw, there, err := c.bytes(column, typeBinary, 0, most/2)
	if err != nil || !there {
		return Cell{}, err
	}
	return Cell{Kind: Bytes, Raw: raw}, nil
}

// held is a bound value in memory.
type held struct {
	kind   int // of ODBC's types in C
	at     unsafe.Pointer
	length int    // in bytes, or sqlNull
	size   uint64 // letters
}

// hold has a value ready for a driver. A number goes as text, which every driver takes for one. A date and a time do not:
// some drivers know their words and some, Office's for Access among them, only their numbers; and a floating-point
// number would lose its last digits.
func (c *connection) hold(one Bound) (*held, error) {
	if one.Text == nil {
		kind := typeWide
		if c.narrow {
			kind = typeNarrow
		}
		return &held{kind: kind, at: unsafe.Pointer(new(uint16)), length: sqlNull}, nil
	}
	text := *one.Text
	switch kindOf(one.Type) {
	case Float:
		if number, err := strconv.ParseFloat(text, 64); err == nil {
			return &held{kind: typeDouble, at: unsafe.Pointer(&number), length: 8}, nil
		}
	case Moment, Day, Clock:
		at, form, err := momentOf(text)
		if err != nil {
			return nil, &Trouble{State: "22007", During: "bind"}
		}
		day := odbcDate{int16(at.Year()), uint16(at.Month()), uint16(at.Day())}        //nolint:gosec // a year of four digits
		clock := odbcTime{uint16(at.Hour()), uint16(at.Minute()), uint16(at.Second())} //nolint:gosec // all below 60
		switch form {
		case Day:
			return &held{kind: typeDate, at: unsafe.Pointer(&day), length: int(unsafe.Sizeof(day))}, nil
		case Clock:
			return &held{kind: typeTime, at: unsafe.Pointer(&clock), length: int(unsafe.Sizeof(clock))}, nil
		default:
			both := odbcTimestamp{day, clock, uint32(at.Nanosecond())} //nolint:gosec // below a billion
			return &held{kind: typeTimestamp, at: unsafe.Pointer(&both), length: int(unsafe.Sizeof(both))}, nil
		}
	default:
	}
	if c.narrow {
		raw, all := toSystem(text)
		if !all { // it would be compared with another text
			return nil, &Trouble{State: "22018", During: "bind"}
		}
		length := len(raw)
		raw = append(raw, 0)
		return &held{kind: typeNarrow, at: unsafe.Pointer(&raw[0]), length: length, size: uint64(length)}, nil
	}
	wide, length := wideOf(text)
	//nolint:gosec // a length
	return &held{kind: typeWide, at: unsafe.Pointer(&wide[0]), length: 2 * length, size: uint64(length)}, nil
}

// momentOf reads a date, a time of day or both, and says which it was.
func momentOf(text string) (at time.Time, form Kind, err error) {
	for _, one := range []struct {
		form   Kind
		layout string
	}{{Moment, "2006-01-02 15:04:05"}, {Moment, "2006-01-02T15:04:05"}, {Day, time.DateOnly}, {Clock, time.TimeOnly}} {
		if at, err = time.Parse(one.layout, text); err == nil {
			return at, one.form, nil
		}
	}
	return at, 0, err
}

// Ask is Source's: one SELECT, whose values are bound, and asked.Rows of its rows at the most.
func (c *connection) Ask(asked *Ask, take func([]Cell) error) error {
	defer c.letGo()
	err := c.run(asked)
	if !c.narrow && len(asked.Bound) > 0 && refusesWide(err) {
		c.narrow = true
		err = c.run(asked)
	}
	if err != nil {
		return err
	}
	return c.rows(asked, take)
}

func (c *connection) run(asked *Ask) error {
	c.begin()
	_, _, _ = c.setStmtAttr.Call(c.stmt, stmtQueryTimeout, uintptr(max(1, asked.Within/time.Second)), 0)
	most := uintptr(min(asked.Rows, math.MaxInt32))
	_, _, _ = c.setStmtAttr.Call(c.stmt, stmtMaxRows, most, 0) // a help to the driver: the rows are counted below
	wide, length := wideOf(asked.Text)
	if !good(went(c.prepare.Call(c.stmt, uintptr(unsafe.Pointer(&wide[0])), arg(length)))) {
		return c.failed("prepare")
	}
	// What is bound is read when the statement runs.
	var pinned runtime.Pinner
	defer pinned.Unpin()
	for i, one := range asked.Bound {
		held, err := c.hold(one)
		if err != nil {
			return err
		}
		pinned.Pin(held.at)
		pinned.Pin(&held.length)
		code := went(c.bindParam.Call(c.stmt, arg(i+1), paramInput, arg(held.kind), arg(one.Type),
			uintptr(max(one.Size, held.size, 1)), arg(one.Digits), uintptr(held.at), arg(held.length),
			uintptr(unsafe.Pointer(&held.length))))
		if !good(code) {
			return c.failed("bind")
		}
	}
	if code := went(c.execute.Call(c.stmt)); code != sqlNoData && !good(code) {
		return c.failed("execute")
	}
	return nil
}

// rows hands take the rows of the statement that ran.
func (c *connection) rows(asked *Ask, take func([]Cell) error) error {
	columns, err := c.result()
	if err != nil {
		return err
	}
	readers := make([]reader, len(columns))
	for i, one := range columns {
		readers[i] = readerOf(one.kind)
	}
	row := make([]Cell, len(columns))
	for range asked.Rows {
		more, err := c.next()
		if err != nil || !more {
			return err
		}
		for i, read := range readers {
			if row[i], err = read(c, i+1, asked.Largest); err != nil {
				return err
			}
		}
		if err := take(row); err != nil {
			return err
		}
	}
	return nil
}
