//go:build windows || (linux && cgo)

package odbc

import (
	"errors"
	"math"
	"slices"
	"time"
	"unicode/utf16"
	"unsafe"
)

// What of ODBC 3 is used, by its names in sql.h and sqlext.h.
const (
	sqlSuccess  = 0
	sqlInfo     = 1 // SQL_SUCCESS_WITH_INFO
	sqlNoData   = 100
	sqlNull     = -1 // SQL_NULL_DATA
	sqlNoTotal  = -4 // SQL_NO_TOTAL
	sqlNTS      = -3 // a string that ends with a zero
	handleEnv   = 1
	handleConn  = 2
	handleStmt  = 3
	attrVersion = 200 // SQL_ATTR_ODBC_VERSION
	version3    = 3
	noPrompt    = 0
	rollback    = 1
	paramInput  = 1

	connAccessMode   = 101
	connAutocommit   = 102
	connLoginTimeout = 103
	connTimeout      = 113
	stmtQueryTimeout = 0
	stmtMaxRows      = 1
	readOnly         = 1

	freeClose  = 0
	freeParams = 3 // SQL_RESET_PARAMS

	infoDriver     = 6
	infoDBMS       = 17
	infoQuote      = 29
	infoSchemaUse  = 91 // SQL_SCHEMA_USAGE
	schemaInSelect = 1  // SQL_SU_DML_STATEMENTS

	indexAll      = 1 // SQL_INDEX_ALL
	quick         = 0 // SQL_QUICK
	statOfTable   = 0 // SQL_TABLE_STAT
	typeBinary    = -2
	typeWide      = -8 // SQL_C_WCHAR
	typeNarrow    = 1  // SQL_C_CHAR
	typeFixed     = 1  // CHAR(n), and by its other name
	typeFixedWide = -8
	typeBit       = -7
	typeDouble    = 8
	typeFloat     = 7
	typeDate      = 91
	typeTime      = 92
	typeTimestamp = 93
)

// manager is a system's ODBC driver manager.
type manager struct {
	allocHandle, freeHandle, setEnvAttr, setConnectAttr, driverConnect, disconnect, getInfo, endTran   *proc
	getDiagRec, tables, columns, primaryKeys, statistics, foreignKeys, setStmtAttr, prepare, bindParam *proc
	execute, numResultCols, describeCol, fetch, getData, freeStmt                                      *proc
}

func managerOf(find func(name string) *proc) *manager {
	return &manager{
		allocHandle: find("SQLAllocHandle"), freeHandle: find("SQLFreeHandle"), setEnvAttr: find("SQLSetEnvAttr"),
		setConnectAttr: find("SQLSetConnectAttrW"), driverConnect: find("SQLDriverConnectW"), disconnect: find("SQLDisconnect"),
		getInfo: find("SQLGetInfoW"), endTran: find("SQLEndTran"), getDiagRec: find("SQLGetDiagRecW"),
		tables: find("SQLTablesW"), columns: find("SQLColumnsW"), primaryKeys: find("SQLPrimaryKeysW"),
		statistics: find("SQLStatisticsW"), foreignKeys: find("SQLForeignKeysW"), setStmtAttr: find("SQLSetStmtAttrW"),
		prepare: find("SQLPrepareW"), bindParam: find("SQLBindParameter"), execute: find("SQLExecute"),
		numResultCols: find("SQLNumResultCols"), describeCol: find("SQLDescribeColW"), fetch: find("SQLFetch"),
		getData: find("SQLGetData"), freeStmt: find("SQLFreeStmt"),
	}
}

// went is a call's return code. SQLRETURN is 16 bits, whatever else is in the register.
func went(r1, _ uintptr, _ error) int16 { return int16(r1) } //nolint:gosec // its lower half

func good(code int16) bool { return code == sqlSuccess || code == sqlInfo }

// arg is a number as an argument.
func arg(n int) uintptr { return uintptr(n) } //nolint:gosec // negative ones as their two's complement, as C has them

// said is why a call on a handle failed: the driver's SQLSTATE and its own number. Its words may hold values, and are
// left with it.
func (m *manager) said(kind int, handle uintptr, during string) *Trouble {
	var state [6]uint16
	var native int32
	var length int16
	code := went(m.getDiagRec.Call(arg(kind), handle, 1, uintptr(unsafe.Pointer(&state[0])),
		uintptr(unsafe.Pointer(&native)), 0, 0, uintptr(unsafe.Pointer(&length))))
	if !good(code) {
		return &Trouble{During: during}
	}
	return &Trouble{State: string(utf16.Decode(state[:5])), Native: native, During: during}
}

// connection is one connection, with one statement at a time.
type connection struct {
	*manager
	env, conn, stmt uintptr
	connected       bool
	narrow          bool // the driver knows no text but the system's own code page
}

// connect signs in as text says, without ever asking a person.
func (m *manager) connect(text string, within time.Duration) (_ *connection, err error) {
	c := &connection{manager: m}
	defer func() {
		if err != nil {
			c.Close()
		}
	}()
	if !good(went(m.allocHandle.Call(handleEnv, 0, uintptr(unsafe.Pointer(&c.env))))) {
		return nil, &Trouble{During: "start"}
	}
	if !good(went(m.setEnvAttr.Call(c.env, attrVersion, version3, 0))) {
		return nil, m.said(handleEnv, c.env, "start")
	}
	if !good(went(m.allocHandle.Call(handleConn, c.env, uintptr(unsafe.Pointer(&c.conn))))) {
		return nil, m.said(handleEnv, c.env, "start")
	}
	// What a driver does not know of these it says, and goes on without.
	seconds := uintptr(max(1, within/time.Second))
	_, _, _ = m.setConnectAttr.Call(c.conn, connLoginTimeout, seconds, 0)
	_, _, _ = m.setConnectAttr.Call(c.conn, connAccessMode, readOnly, 0)
	wide, length := wideOf(text)
	var got int16
	code := went(m.driverConnect.Call(c.conn, 0, uintptr(unsafe.Pointer(&wide[0])), arg(length), 0, 0,
		uintptr(unsafe.Pointer(&got)), noPrompt))
	if !good(code) {
		return nil, m.said(handleConn, c.conn, Connecting)
	}
	c.connected = true
	// In a transaction, which nobody commits (letGo). A driver without transactions has nothing to take back.
	_, _, _ = m.setConnectAttr.Call(c.conn, connAutocommit, 0, 0)
	if !good(went(m.allocHandle.Call(handleStmt, c.conn, uintptr(unsafe.Pointer(&c.stmt))))) {
		return nil, m.said(handleConn, c.conn, Connecting)
	}
	return c, nil
}

// Close is Source's.
func (c *connection) Close() {
	if c.stmt != 0 {
		_, _, _ = c.freeHandle.Call(handleStmt, c.stmt)
	}
	if c.connected {
		_, _, _ = c.endTran.Call(handleConn, c.conn, rollback)
		_, _, _ = c.disconnect.Call(c.conn)
	}
	if c.conn != 0 {
		_, _, _ = c.freeHandle.Call(handleConn, c.conn)
	}
	if c.env != 0 {
		_, _, _ = c.freeHandle.Call(handleEnv, c.env)
	}
	c.stmt, c.conn, c.env, c.connected = 0, 0, 0, false
}

// wideOf is text as ODBC takes it, and its length without the zero at its end.
func wideOf(text string) ([]uint16, int) {
	wide := utf16.Encode([]rune(text))
	return append(wide, 0), len(wide)
}

func (c *connection) infoText(which int) string {
	var buffer [256]uint16
	var length int16
	code := went(c.getInfo.Call(c.conn, arg(which), uintptr(unsafe.Pointer(&buffer[0])), arg(len(buffer)*2),
		uintptr(unsafe.Pointer(&length))))
	if !good(code) {
		return ""
	}
	return string(utf16.Decode(buffer[:min(max(int(length)/2, 0), len(buffer)-1)]))
}

func (c *connection) infoNumber(which int) uint32 {
	var number uint32
	if !good(went(c.getInfo.Call(c.conn, arg(which), uintptr(unsafe.Pointer(&number)), 4, 0))) {
		return 0
	}
	return number
}

func (c *connection) failed(during string) error { return c.said(handleStmt, c.stmt, during) }

// begin makes the statement ready for the next question.
func (c *connection) begin() {
	_, _, _ = c.freeStmt.Call(c.stmt, freeClose)
	_, _, _ = c.freeStmt.Call(c.stmt, freeParams)
}

// letGo ends the transaction, and with it all that the database holds for it, a table's lock above all (ADR-0192).
func (c *connection) letGo() {
	c.begin()
	_, _, _ = c.endTran.Call(handleConn, c.conn, rollback)
}

// optional is a text argument of a catalogue function. nil: whatever it is.
func optional(text *string) (at *uint16, length int) {
	if text == nil {
		return nil, 0
	}
	wide, _ := wideOf(*text)
	return &wide[0], sqlNTS
}

// result is a question's columns.
type resultColumn struct {
	name     string
	kind     int
	size     uint64
	digits   int
	nullable bool
}

func (c *connection) result() ([]resultColumn, error) {
	var count int16
	if !good(went(c.numResultCols.Call(c.stmt, uintptr(unsafe.Pointer(&count))))) {
		return nil, c.failed("describe")
	}
	found := make([]resultColumn, count)
	for i := range found {
		var name [256]uint16
		var length, kind, digits, nullable int16
		var size uintptr
		code := went(c.describeCol.Call(c.stmt, arg(i+1), uintptr(unsafe.Pointer(&name[0])), arg(len(name)),
			uintptr(unsafe.Pointer(&length)), uintptr(unsafe.Pointer(&kind)), uintptr(unsafe.Pointer(&size)),
			uintptr(unsafe.Pointer(&digits)), uintptr(unsafe.Pointer(&nullable))))
		if !good(code) {
			return nil, c.failed("describe")
		}
		found[i] = resultColumn{
			name: string(utf16.Decode(name[:min(max(int(length), 0), len(name)-1)])),
			kind: int(kind), size: uint64(size), digits: int(digits), nullable: nullable != 0,
		}
	}
	return found, nil
}

// next moves to the next row, and says whether there is one.
func (c *connection) next() (bool, error) {
	switch code := went(c.fetch.Call(c.stmt)); {
	case good(code):
		return true, nil
	case code == sqlNoData:
		return false, nil
	default:
		return false, c.failed("read")
	}
}

// fixed is a value of a known size: whether there is one.
func (c *connection) fixed(column, kind int, into unsafe.Pointer, size uintptr) (bool, error) {
	var length int
	code := went(c.getData.Call(c.stmt, arg(column), arg(kind), uintptr(into), size, uintptr(unsafe.Pointer(&length))))
	if !good(code) {
		return false, c.failed("read")
	}
	return length != sqlNull, nil
}

// bytes is a value of any size, as pieces of ODBC's type kind, each with a zero of width bytes at its end. One larger than
// most is cut after it.
func (c *connection) bytes(column, kind, width int, most uint64) ([]byte, bool, error) {
	var all []byte
	buffer := make([]byte, 4096)
	for {
		var length int
		code := went(c.getData.Call(c.stmt, arg(column), arg(kind), uintptr(unsafe.Pointer(&buffer[0])), arg(len(buffer)),
			uintptr(unsafe.Pointer(&length))))
		switch {
		case code == sqlNoData:
			return all, true, nil
		case !good(code):
			return nil, false, c.failed("read")
		case length == sqlNull:
			return nil, false, nil
		}
		if length != sqlNoTotal && length <= len(buffer)-width { // the rest of it
			return append(all, buffer[:length]...), true, nil
		}
		all = append(all, buffer[:len(buffer)-width]...)
		if uint64(len(all)) > most {
			return all, true, nil
		}
		if length != sqlNoTotal { // what was left, that piece included
			buffer = make([]byte, min(length-(len(buffer)-width)+width, 1<<20))
		} else if len(buffer) < 1<<20 {
			buffer = make([]byte, len(buffer)*4)
		}
	}
}

// refusesWide says whether a driver failed because it knows no text but the system's own code page.
func refusesWide(err error) bool {
	var why *Trouble
	return errors.As(err, &why) && slices.Contains([]string{"HY003", "HYC00", "07006", "HY004"}, why.State)
}

// text is a value as the driver writes it.
func (c *connection) text(column int, most uint64) (string, bool, error) {
	if !c.narrow {
		raw, there, err := c.bytes(column, typeWide, 2, 2*min(most, math.MaxInt64/2)+2)
		if err == nil {
			return fromWide(raw), there, nil
		}
		if !refusesWide(err) {
			return "", false, err
		}
		c.narrow = true // it was not asked for a piece yet: such a driver refuses the type itself
	}
	raw, there, err := c.bytes(column, typeNarrow, 1, most)
	return fromSystem(raw), there, err
}

func fromWide(raw []byte) string {
	wide := make([]uint16, len(raw)/2)
	for i := range wide {
		wide[i] = uint16(raw[2*i]) | uint16(raw[2*i+1])<<8
	}
	return string(utf16.Decode(wide))
}
