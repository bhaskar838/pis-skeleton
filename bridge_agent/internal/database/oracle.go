package database

import (
	"cmp"
	"context"
	"database/sql/driver"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"maps"
	"net"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	go_ora "github.com/sijms/go-ora/v2"
	"github.com/sijms/go-ora/v2/configurations"
	"github.com/sijms/go-ora/v2/network"

	"dcs-pis.app/bridge/agent/internal/lan"
	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	// oracleMost is how many rows Oracle sends at a time. The driver holds them all before it hands over the first, so of a
	// table whose rows can be large they are fewer: what may come to oracleHeld bytes.
	oracleMost = 1000
	oracleHeld = 32 << 20
	// oracleLargest is how large a value may be where a job does not say.
	oracleLargest uint64 = 1 << 20
	// oracleTooLarge is what Oracle is asked to send in place of a CLOB or a BLOB larger than the job wants: scanned papers
	// would cross the office's network, and be held in memory, to be thrown away.
	oracleTooLarge = "DCS left this value out: it is larger than was asked for"
	// oracleGrace is how long Oracle has to end a statement once it is told to.
	oracleGrace = 5 * time.Second
	// oracleDials is how many addresses are tried before the database is given up: each may name another.
	oracleDials = 8
	// noSuchService: the listener knows no database by that name, or by that SID.
	noSuchService = 12514
	unknownOption = 2248
)

// oracleFetches is the first release that has FETCH FIRST. A test raises it, to read as a server before it is read.
var oracleFetches = 12

// oracle is Oracle Database, over its own protocol (go-ora): one schema, as DCS's own connector reads it (ADR-0185), and
// also from the releases before 12.1, which that one does not speak to (ADR-0187).
type oracle struct{}

func (oracle) kind() bridgev1.DatabaseEngine { return bridgev1.DatabaseEngine_DATABASE_ENGINE_ORACLE }

func (oracle) title() string { return "Oracle" }

func (oracle) port() uint16 { return 1521 }

// open signs in to the database by its service name, or by its SID, which is what older software has it by. A listener
// that speaks TLS alone gets it, unchecked as in postgres.open (P5-Q8); the driver does what Oracle's own encryption asks.
func (oracle) open(ctx context.Context, at reach, within limits) (session, error) {
	s := &oracleSession{at: at, within: within, rows: oracleMost}
	var said *network.OracleError
	err := s.connect(ctx)
	if errors.Is(err, errNoListener) && ctx.Err() == nil {
		s.secured = true
		if err = s.connect(ctx); err != nil && !errors.As(err, &said) {
			err = errNoListener
		}
	}
	if errors.As(err, &said) && said.ErrCode == noSuchService {
		s.sid = true
		err = s.connect(ctx)
	}
	if err != nil {
		return nil, oracleUnopened(ctx, err)
	}
	if err := s.settle(ctx); err != nil {
		s.close()
		return nil, err
	}
	return s, nil
}

// ------------------------------------------------------------------------------------------------- what the driver does

var (
	errNoListener = errors.New("what answers there is no Oracle listener")
	errGarbled    = errors.New("the driver cannot read what the server answers")
)

// guarded has the driver do something: it panics where an answer is not as the protocol has it.
func guarded(do func() error) (err error) {
	defer func() {
		if recover() != nil {
			err = errGarbled
		}
	}()
	return do()
}

// line is the connection the driver speaks through, which it would wait at for ever: here each answer has its time.
type line struct {
	mu    sync.Mutex
	conn  net.Conn      // nil: nobody answered yet
	dials int           // how many addresses the driver was sent to
	each  time.Duration // how long an answer may take
	over  time.Time     // when nothing is waited for any more; zero: no such time is known
}

// dial connects to an address of the office. The first may send the driver on to another: a cluster does.
func (l *line) dial(ctx context.Context, address string, secured bool) (net.Conn, error) {
	if l.dials++; l.dials > oracleDials {
		return nil, errNoListener
	}
	conn, err := lan.Dialer(dialling).DialContext(ctx, "tcp", address)
	if err != nil {
		return nil, err
	}
	l.close()
	l.mu.Lock()
	defer l.mu.Unlock()
	l.conn = conn
	return &wire{Conn: conn, line: l, heard: secured}, nil
}

func (l *line) allow(each time.Duration) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.each = each
}

func (l *line) wait(conn net.Conn) error {
	l.mu.Lock()
	defer l.mu.Unlock()
	until := time.Now().Add(l.each)
	if !l.over.IsZero() && l.over.Before(until) {
		until = l.over
	}
	return conn.SetDeadline(until)
}

// end waits that long for whatever is still to come, and no longer.
func (l *line) end(within time.Duration) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.over = time.Now().Add(within)
	if l.conn != nil {
		_ = l.conn.SetDeadline(l.over) //nolint:errcheck // it is over already
	}
}

func (l *line) close() {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.conn != nil {
		_ = l.conn.Close() //nolint:errcheck // it is over either way
	}
}

// wire is one connection of a line. The driver takes whatever answers for a listener, and the length of an answer from its
// first bytes: so those are looked at first.
type wire struct {
	net.Conn
	line  *line
	heard bool // the first answer was looked at, or is TLS's
	first []byte
}

func (w *wire) Read(into []byte) (int, error) {
	if err := w.line.wait(w.Conn); err != nil {
		return 0, err
	}
	if !w.heard {
		var head [8]byte // a length, a checksum, and what kind of answer it is
		if _, err := io.ReadFull(w.Conn, head[:]); err != nil {
			if errors.Is(err, os.ErrDeadlineExceeded) {
				return 0, err
			}
			return 0, errNoListener
		}
		size, kind := int(head[0])<<8|int(head[1]), network.PacketType(head[4])
		if size < len(head) || !slices.Contains(listenersAnswers, kind) {
			return 0, errNoListener
		}
		w.heard, w.first = true, head[:]
	}
	if len(w.first) > 0 {
		n := copy(into, w.first)
		w.first = w.first[n:]
		return n, nil
	}
	return w.Conn.Read(into)
}

var listenersAnswers = []network.PacketType{network.ACCEPT, network.REFUSE, network.REDIRECT, network.RESEND}

func (w *wire) Write(from []byte) (int, error) {
	if err := w.line.wait(w.Conn); err != nil {
		return 0, err
	}
	return w.Conn.Write(from)
}

// The driver sets no times of its own.
func (*wire) SetDeadline(time.Time) error      { return nil }
func (*wire) SetReadDeadline(time.Time) error  { return nil }
func (*wire) SetWriteDeadline(time.Time) error { return nil }

// ---------------------------------------------------------------------------------------------------------- the session

type oracleSession struct {
	at           reach
	within       limits
	secured, sid bool // how it is reached
	rows         int  // that Oracle sends at a time

	conn  *go_ora.Connection
	line  *line
	wrote *dialect
	tx    driver.Tx // nil: none began
}

func (s *oracleSession) words() *dialect { return s.wrote }

func (s *oracleSession) answers(ctx context.Context) error {
	return s.query(ctx, s.wrote.probe(), func([]value) error { return nil })
}

// connect signs in, the way s says. Nothing of this computer's own is told but the agent's name.
func (s *oracleSession) connect(ctx context.Context) error {
	config, err := configurations.ParseConfig("oracle://none:none@localhost:1/none")
	if err != nil {
		return err
	}
	config.UserID, config.Password = s.at.User, s.at.Password
	config.Servers = []configurations.ServerAddr{{Addr: s.at.Computer, Port: int(s.at.Port)}}
	config.ServiceName, config.SID = s.at.Database, ""
	if s.sid {
		config.ServiceName, config.SID = "", s.at.Database
	}
	const agent = "dcs-bridge"
	config.ClientInfo = configurations.ClientInfo{
		ProgramName: agent, ProgramPath: agent, DriverName: agent, HostName: agent, OSUserName: agent,
		Language: "AMERICAN", Territory: "AMERICA", PID: os.Getpid(),
	}
	config.PrefetchRows = s.rows
	if s.secured {
		config.Protocol, config.SSL = "tcps", true
		config.TLSConfig = everyTLS()
	}
	ctx, cancel := context.WithTimeout(ctx, 2*dialling)
	defer cancel()
	to := &line{each: dialling}
	config.RegisterDial(func(_ context.Context, _, address string) (net.Conn, error) {
		return to.dial(ctx, address, s.secured)
	})
	conn, err := go_ora.NewConnection("", config)
	if err != nil {
		return err
	}
	defer context.AfterFunc(ctx, func() { to.end(0) })()
	// The driver's own way to give up while it signs in is not safe: what ends it is the line
	err = guarded(func() error { return conn.OpenWithContext(context.Background()) }) //nolint:contextcheck // see above
	if err != nil {
		to.close()
		return err
	}
	to.allow(s.within.statement + oracleGrace)
	s.conn, s.line, s.tx = conn, to, nil
	version, _ := strconv.ParseUint(conn.SessionProperties["AUTH_VERSION_NO"], 10, 32) //nolint:errcheck // 0: an old one
	s.wrote = oracleWords(s.within.value, int(version>>24) < oracleFetches)            //nolint:gosec // 8 bits of it
	return nil
}

// close hangs up: Oracle takes back a transaction nobody ends.
func (s *oracleSession) close() {
	s.line.end(time.Second)
	_ = guarded(s.conn.Close) //nolint:errcheck // it is over either way
	s.line.close()
}

var oraclePlain = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9_$#]*$`)

// oracleName is the name of a schema as Oracle keeps it: a plain one in capitals, one in double quotes as it is.
func oracleName(typed string) string {
	if oraclePlain.MatchString(typed) {
		return strings.ToUpper(typed)
	}
	return strings.ReplaceAll(typed, `"`, "")
}

// settle gives the session fixed ways of comparing and writing, the owner's schema, and has a server that can (23ai) refuse
// to write anything at all.
func (s *oracleSession) settle(ctx context.Context) error {
	said := []string{
		"ALTER SESSION SET NLS_SORT = BINARY NLS_COMP = BINARY NLS_NUMERIC_CHARACTERS = '.,' NLS_CALENDAR = 'GREGORIAN'" +
			" TIME_ZONE = '+00:00'",
	}
	if s.at.Schema != "" {
		said = append(said, `ALTER SESSION SET CURRENT_SCHEMA = "`+oracleName(s.at.Schema)+`"`)
	}
	for _, statement := range said {
		if err := s.tell(ctx, statement); err != nil {
			return err
		}
	}
	err := s.tell(ctx, "ALTER SESSION SET READ_ONLY = TRUE")
	if errors.Is(err, oracleNumber(unknownOption)) {
		return nil
	}
	return err
}

func (s *oracleSession) tell(ctx context.Context, statement string) error {
	return s.during(ctx, func(ctx context.Context) error {
		_, err := s.conn.ExecContext(ctx, statement, nil)
		return err
	})
}

// begin ends the transaction there is, and starts one that can only read.
func (s *oracleSession) begin(ctx context.Context) error {
	err := s.during(ctx, func(context.Context) (err error) {
		if s.tx != nil { // as the driver does it: a session that may only read refuses the statement (ORA-28193)
			if err := s.tx.Rollback(); err != nil {
				return err
			}
		}
		s.tx, err = s.conn.Begin() // which says nothing to Oracle: the driver commits no statement by itself any more
		return err
	})
	if err != nil {
		return err
	}
	return s.tell(ctx, "SET TRANSACTION READ ONLY")
}

// during has the driver do one thing that Oracle has the statement's time for. When that is over, or ctx is, the driver has
// Oracle end it (ORA-01013), and the line is cut if it does not.
func (s *oracleSession) during(ctx context.Context, do func(ctx context.Context) error) error {
	line := s.line
	defer context.AfterFunc(ctx, func() { line.end(oracleGrace) })()
	within, cancel := context.WithTimeout(ctx, s.within.statement)
	defer cancel()
	return oracleSaid(ctx, guarded(func() error { return do(within) }))
}

// ask hands take a statement's rows as the driver has them. The row is take's until it returns.
func (s *oracleSession) ask(
	ctx context.Context, text string, bound []driver.NamedValue, take func(row []driver.Value) error,
) error {
	var rows driver.Rows
	var row []driver.Value
	err := s.during(ctx, func(ctx context.Context) (err error) {
		if rows, err = s.conn.QueryContext(ctx, text, bound); err == nil {
			row = make([]driver.Value, len(rows.Columns()))
		}
		return err
	})
	if err != nil {
		return err
	}
	defer func() { _ = guarded(rows.Close) }() //nolint:errcheck // it was read
	line := s.line
	defer context.AfterFunc(ctx, func() { line.end(oracleGrace) })()
	for {
		err := guarded(func() error { return rows.Next(row) }) // the next ones may have to come first: as long as an answer may take
		if ctx.Err() == nil && errors.Is(err, io.EOF) {
			return nil
		}
		if err := oracleSaid(ctx, err); err != nil {
			return err
		}
		if err := take(row); err != nil {
			return err
		}
	}
}

// query is a transaction of its own, which can only read. Oracle shows one the database as it was when it began, and keeps
// what changed since for minutes (ORA-01555), not for as long as a large table takes.
func (s *oracleSession) query(ctx context.Context, asked statement, take func([]value) error) error {
	if asked.rows > 1 { // a table's own
		if fits := oracleRows(asked.gives, s.within.value); fits < s.rows {
			s.close()
			s.rows = fits // which the driver is told when it connects
			if err := s.connect(ctx); err != nil {
				return oracleUnopened(ctx, err)
			}
			if err := s.settle(ctx); err != nil {
				return err
			}
		}
	}
	if err := s.begin(ctx); err != nil {
		return err
	}
	bound := make([]driver.NamedValue, 0, len(asked.values))
	for i, v := range asked.values {
		bound = append(bound, driver.NamedValue{Ordinal: i + 1, Value: oracleBound(v, asked.columns[i].base)})
	}
	var kept []value
	return s.ask(ctx, asked.text, bound, func(row []driver.Value) error {
		kept = kept[:0]
		for i, raw := range row {
			base := ""
			if i < len(asked.gives) {
				base = asked.gives[i].base
			}
			kept = append(kept, oracleKept(raw, base))
		}
		return take(kept)
	})
}

// stream is one statement too: Oracle sends its rows as they are asked for.
func (s *oracleSession) stream(ctx context.Context, asked statement, take func([]value) error) error {
	return s.query(ctx, asked, take)
}

// oracleRows is how many rows of those columns may come at a time.
func oracleRows(gives []column, largest uint64) int {
	wide := uint64(1)
	for _, of := range gives {
		if slices.Contains(oracleLarge, of.base) {
			wide += cmp.Or(largest, oracleLargest)
		} else {
			wide += of.wide
		}
	}
	return int(max(1, min(oracleMost, oracleHeld/wide))) //nolint:gosec // at most oracleMost
}

// ------------------------------------------------------------------------------------------------------------- errors

// oracleNumber is an error of Oracle in the words that hold nothing of what the database holds.
type oracleNumber int

func (n oracleNumber) Error() string { return fmt.Sprintf("Oracle answered with ORA-%05d", int(n)) }

// oracleUnopened is why there is no session. A database that says nothing at all is not there.
func oracleUnopened(ctx context.Context, err error) error {
	if ctx.Err() == nil && errors.Is(err, os.ErrDeadlineExceeded) {
		return work.Fail(bridgev1.JobReason_JOB_REASON_UNREACHABLE, err)
	}
	return oracleSaid(ctx, err)
}

// oracleSaid is err as the engine wants it. The driver's own words may hold a value it stumbled over.
func oracleSaid(ctx context.Context, err error) error {
	var said *network.OracleError
	var lost net.Error
	switch {
	case ctx.Err() != nil:
		return context.Cause(ctx)
	case err == nil:
		return nil
	case errors.As(err, &said):
		return work.Fail(oracleReason(said.ErrCode), oracleNumber(said.ErrCode))
	case errors.Is(err, os.ErrDeadlineExceeded):
		return tooLate()
	case errors.Is(err, errNoListener), errors.As(err, &lost):
		return work.Fail(bridgev1.JobReason_JOB_REASON_UNREACHABLE, err)
	case errors.Is(err, driver.ErrBadConn), errors.Is(err, io.EOF):
		return work.Fail(bridgev1.JobReason_JOB_REASON_UNREACHABLE, errors.New("the connection was lost"))
	default:
		return work.Fail(bridgev1.JobReason_JOB_REASON_SOURCE_ERROR, errGarbled)
	}
}

func oracleReason(number int) bridgev1.JobReason {
	switch number {
	case 1005, 1017, 1031, 1045, 28000, 28001, 28040, 41900: // a wrong password, an account locked; not allowed to
		return bridgev1.JobReason_JOB_REASON_UNAUTHORIZED
	case 1013, 1555: // told to end; the server no longer has the rows as they were
		return bridgev1.JobReason_JOB_REASON_TIMED_OUT
	case 904, 942: // dropped while it was read
		return bridgev1.JobReason_JOB_REASON_TABLE_NOT_FOUND
	case 18, 20, 2391, 12516, 12518, 12519, 12520, // no room for one more
		1435, 12505, noSuchService, // no such schema, no such database
		28, 1012, 1033, 1034, 1089, 1090, 1109, 2396, 2399, 3113, 3114, 3135, 12528, 12537, 12541, 12564: // not open; gone
		return bridgev1.JobReason_JOB_REASON_UNREACHABLE
	default:
		return bridgev1.JobReason_JOB_REASON_SOURCE_ERROR
	}
}

// ---------------------------------------------------------------------------------------- how a value leaves and goes back

const oracleSecond = `SYYYY-MM-DD"T"HH24:MI:SS` // the year with its sign: a minus, or a space

// oracleDates are the types asked for as text, and what reads such a text again: the driver would make a date one of this
// computer's, which has no year before 1.
var oracleDates = map[string]struct{ reads, format string }{
	"date":                           {"TO_DATE", oracleSecond},
	"timestamp":                      {"TO_TIMESTAMP", oracleSecond + ".FF9"},
	"timestamp with time zone":       {"TO_TIMESTAMP_TZ", oracleSecond + ".FF9TZH:TZM"},
	"timestamp with local time zone": {"TO_TIMESTAMP", oracleSecond + ".FF9"}, // in the session's zone: UTC
}

var oracleSpans = map[string]string{
	"interval day to second": "TO_DSINTERVAL", "interval year to month": "TO_YMINTERVAL",
}

// oracleLarge are the types whose values have no small limit.
var oracleLarge = []string{"clob", "nclob", "blob", "long", "long raw", "json"}

// oracleWords are Oracle's, for values up to largest bytes. An old server has no FETCH FIRST.
func oracleWords(largest uint64, old bool) *dialect {
	d := &dialect{
		open: `"`, shut: `"`, place: func(n int) string { return ":" + strconv.Itoa(n) }, limit: fetchLast, nothing: " FROM DUAL",
		asks: func(of column, written string) string {
			return oracleAsks(of.base, written, cmp.Or(largest, oracleLargest))
		},
		binds: func(of column, place string) string {
			if date, is := oracleDates[of.base]; is {
				return date.reads + "(" + place + ", '" + date.format + "')"
			}
			if reads, is := oracleSpans[of.base]; is {
				return reads + "(" + place + ")"
			}
			return place
		},
	}
	if old {
		d.limit = around
	}
	return d
}

func oracleAsks(base, written string, largest uint64) string {
	if date, is := oracleDates[base]; is {
		return "TO_CHAR(" + written + ", '" + date.format + "')"
	}
	if _, is := oracleSpans[base]; is {
		return "TO_CHAR(" + written + ")"
	}
	// Its length counts characters, of a byte at the least each, or bytes, which DCS keeps as two digits each
	unless := func(length uint64, instead, otherwise string) string {
		return fmt.Sprintf("CASE WHEN (LENGTH(%s) > %d) THEN %s ELSE %s END", otherwise, length, instead, otherwise)
	}
	switch base {
	case "clob":
		return unless(largest, "TO_CLOB('"+oracleTooLarge+"')", written)
	case "nclob":
		return unless(largest, "TO_NCLOB('"+oracleTooLarge+"')", written)
	case "blob":
		return unless(largest/2, "TO_BLOB(HEXTORAW('"+hex.EncodeToString([]byte(oracleTooLarge))+"'))", written)
	case "json":
		return unless(largest, "TO_CLOB('"+oracleTooLarge+"')", "JSON_SERIALIZE("+written+" RETURNING CLOB)")
	default: // a LONG is in no expression
		return written
	}
}

// oracleKept is a value of that type as DCS keeps it.
func oracleKept(raw driver.Value, base string) value {
	switch v := raw.(type) {
	case nil:
		return nil
	case bool:
		return v
	case float32:
		return float(strconv.FormatFloat(float64(v), 'g', -1, 32))
	case float64:
		return float(strconv.FormatFloat(v, 'g', -1, 64))
	case []byte:
		if base == "blob" && string(v) == oracleTooLarge {
			return tooLarge{}
		}
		return hexed(v)
	case string:
		return oracleText(v, base)
	default:
		return fmt.Sprint(v)
	}
}

func oracleText(text, base string) value {
	switch base {
	case "whole number":
		if digits.MatchString(text) {
			return whole(text)
		}
		return decimal(text)
	case "number", "float":
		return decimal(text)
	case "boolean":
		return text == "1" || strings.EqualFold(text, "true")
	case "date", "timestamp", "timestamp with time zone":
		return oracleMoment(text)
	case "timestamp with local time zone":
		return oracleMoment(text) + "+00:00"
	case "interval day to second", "interval year to month":
		return oracleSpan(text)
	case "clob", "nclob", "json":
		if text == oracleTooLarge {
			return tooLarge{}
		}
		if base == "json" {
			return document(text)
		}
	}
	return text
}

// oracleMoment is a date-time without the fraction it does not have, with six digits, and with nine only where the last
// three say something.
func oracleMoment(text string) string {
	text = strings.TrimSpace(text)
	at := strings.IndexByte(text, '.')
	if at < 0 || len(text) < at+10 {
		return text
	}
	fraction, rest := text[at+1:at+10], text[at+10:]
	switch {
	case fraction == "000000000":
		return text[:at] + rest
	case strings.HasSuffix(fraction, "000"):
		return text[:at+7] + rest
	default:
		return text
	}
}

var (
	oracleDays  = regexp.MustCompile(`^([+-])0*(\d+) (\d+):(\d+):(\d+)(?:\.(\d+))?$`)
	oracleYears = regexp.MustCompile(`^([+-])0*(\d+)-(\d+)$`)
)

// oracleSpan is +000000003 04:05:06.500000000 as P3DT4H5M6.5S, and -000000001-02 as -P1Y2M.
func oracleSpan(text string) string {
	part := func(number, unit string) string {
		if number = strings.TrimLeft(number, "0"); number == "" {
			return ""
		}
		return number + unit
	}
	sign, days, clock, nothing := "", "", "", ""
	if found := oracleYears.FindStringSubmatch(text); found != nil {
		sign, days, nothing = found[1], part(found[2], "Y")+part(found[3], "M"), "P0M"
	} else if found := oracleDays.FindStringSubmatch(text); found != nil {
		sign, days, nothing = found[1], part(found[2], "D"), "PT0S"
		clock = part(found[3], "H") + part(found[4], "M")
		if fraction := strings.TrimRight(found[6], "0"); fraction == "" {
			clock += part(found[5], "S")
		} else {
			clock += cmp.Or(strings.TrimLeft(found[5], "0"), "0") + "." + fraction + "S"
		}
	} else {
		return text
	}
	if days+clock == "" {
		return nothing
	}
	if clock != "" {
		clock = "T" + clock
	}
	return strings.TrimPrefix(sign, "+") + "P" + days + clock
}

// oracleBound is a value as Oracle compares it with a column of that type. A number goes as its digits: Oracle makes the
// text one, and not the column's number a text.
func oracleBound(v value, base string) driver.Value {
	text := ""
	switch v := v.(type) {
	case bool:
		return v
	case whole:
		text = string(v)
	case string:
		text = v
	default:
		return nil
	}
	if _, is := oracleDates[base]; is {
		return oracleWhen(text, base)
	}
	switch base {
	case "raw":
		if digits, is := strings.CutPrefix(text, `\x`); is {
			if raw, err := hex.DecodeString(digits); err == nil {
				return raw
			}
		}
	case "nvarchar2", "nchar": // of the database's other character set, which has them all
		return go_ora.NVarChar(text)
	}
	return text
}

// oracleWhen is a moment as oracleDates' formats have it: whole, with a fraction of nine digits and an offset where the
// type has them.
func oracleWhen(text, base string) string {
	zoned := base == "timestamp with time zone"
	if at, err := time.Parse(time.RFC3339Nano, text); err == nil && !zoned {
		text = at.UTC().Format("2006-01-02T15:04:05.999999999")
	}
	day, clock, _ := strings.Cut(text, "T")
	offset := "+00:00"
	if at := strings.IndexAny(clock, "+-Z"); at >= 0 {
		if clock[at] != 'Z' {
			offset = clock[at:]
		}
		clock = clock[:at]
	}
	clock, fraction, _ := strings.Cut(clock, ".")
	if clock == "" {
		clock = "00:00:00"
	}
	text = day + "T" + clock
	if base != "date" {
		text += "." + (fraction + "000000000")[:9]
	}
	if zoned {
		text += offset
	}
	return text
}

// ------------------------------------------------------------------------------------------------- what a schema holds

// The connector's own queries of the data dictionary (dcs_connector_oracle.catalog): contracts/examples/bridge/oracle_plans.json
// holds both to be the same. Each is about the schema the session was set to.
const (
	oracleHere   = "SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA')"
	oracleTables = `SELECT name, kind, estimated FROM (
		SELECT t.table_name AS name, t.num_rows AS estimated,
		CASE WHEN EXISTS (SELECT 1 FROM all_mviews m WHERE m.owner = t.owner AND m.mview_name = t.table_name)
		THEN 'VIEW' ELSE 'TABLE' END AS kind
		FROM all_tables t WHERE t.owner = ` + oracleHere + ` AND t.temporary = 'N' AND t.nested = 'NO' AND t.secondary = 'N'
		AND t.dropped = 'NO' AND (t.iot_type IS NULL OR t.iot_type = 'IOT')
		AND NOT EXISTS (SELECT 1 FROM all_mview_logs l WHERE l.log_owner = t.owner AND l.log_table = t.table_name)
		UNION ALL SELECT v.view_name, NULL, 'VIEW' FROM all_views v WHERE v.owner = ` + oracleHere + `
		) WHERE name IS NOT NULL`
	oracleColumns = `SELECT name, field, kind, made_by, bytes_, chars, counted, digits, scale, nullable, place FROM (
		SELECT c.table_name AS name, c.column_name AS field, c.data_type AS kind, c.data_type_owner AS made_by,
		c.data_length AS bytes_, c.char_length AS chars, c.char_used AS counted, c.data_precision AS digits,
		c.data_scale AS scale, c.nullable AS nullable, c.column_id AS place
		FROM all_tab_columns c WHERE c.owner = ` + oracleHere + ` AND c.column_id IS NOT NULL) WHERE name IS NOT NULL`
	oracleKeys = `SELECT name, index_name, kind, unique_, field, place FROM (
		SELECT k.table_name AS name, k.constraint_name AS index_name, k.constraint_type AS kind, 1 AS unique_,
		c.column_name AS field, c.position AS place FROM all_constraints k JOIN all_cons_columns c
		ON c.owner = k.owner AND c.constraint_name = k.constraint_name
		WHERE k.owner = ` + oracleHere + ` AND k.constraint_type IN ('P', 'U') AND k.status = 'ENABLED'
		AND k.validated = 'VALIDATED') WHERE name IS NOT NULL`
	oracleIndexes = `SELECT name, index_name, unique_, field, place FROM (
		SELECT i.table_name AS name, i.index_name AS index_name,
		CASE i.uniqueness WHEN 'UNIQUE' THEN 1 ELSE 0 END AS unique_, c.column_name AS field,
		c.column_position AS place FROM all_indexes i JOIN all_ind_columns c
		ON c.index_owner = i.owner AND c.index_name = i.index_name
		WHERE i.table_owner = ` + oracleHere + ` AND i.status <> 'UNUSABLE') WHERE name IS NOT NULL`
	oracleLinks = `SELECT name, link_name, field, other_schema, other_table, other_field, place FROM (
		SELECT k.table_name AS name, k.constraint_name AS link_name, c.column_name AS field,
		CASE WHEN r.owner = k.owner THEN NULL ELSE r.owner END AS other_schema, r.table_name AS other_table,
		o.column_name AS other_field, c.position AS place FROM all_constraints k
		JOIN all_constraints r ON r.owner = k.r_owner AND r.constraint_name = k.r_constraint_name
		JOIN all_cons_columns c ON c.owner = k.owner AND c.constraint_name = k.constraint_name
		JOIN all_cons_columns o ON o.owner = r.owner AND o.constraint_name = r.constraint_name
		AND o.position = c.position WHERE k.owner = ` + oracleHere + ` AND k.constraint_type = 'R') WHERE name IS NOT NULL`
)

// tables are the tables and views of the schema.
func (s *oracleSession) tables(ctx context.Context, most int) ([]*table, int, error) {
	found, err := s.find(ctx, "")
	if err != nil {
		return nil, 0, err
	}
	more := max(0, len(found)-most)
	return found[:len(found)-more], more, nil
}

func (s *oracleSession) table(ctx context.Context, at place) (*table, error) {
	if at.namespace != "" || at.name == "" {
		return nil, nil
	}
	found, err := s.find(ctx, at.name)
	if err != nil || len(found) == 0 {
		return nil, err
	}
	return found[0], nil
}

// oracleRow is a row of the dictionary's: words, and "" for none.
type oracleRow []string

func (s *oracleSession) catalogue(ctx context.Context, text, name string) (rows []oracleRow, err error) {
	var bound []driver.NamedValue
	if name != "" {
		text += " AND name = :1"
		bound = append(bound, driver.NamedValue{Ordinal: 1, Value: name})
	}
	err = s.ask(ctx, text, bound, func(row []driver.Value) error {
		words := make(oracleRow, len(row))
		for i, v := range row {
			words[i], _ = v.(string)
		}
		rows = append(rows, words)
		return nil
	})
	return rows, err
}

// inPlace puts the rows of columns in the order of the tables they are in: their last word.
func inPlace(rows []oracleRow) []oracleRow {
	at := func(row oracleRow) int {
		n, _ := strconv.Atoi(row[len(row)-1]) //nolint:errcheck // a number Oracle gives
		return n
	}
	slices.SortStableFunc(rows, func(a, b oracleRow) int { return at(a) - at(b) })
	return rows
}

// find describes the schema's tables, or the one of that name.
func (s *oracleSession) find(ctx context.Context, name string) ([]*table, error) {
	var asked [5][]oracleRow
	for i, text := range []string{oracleTables, oracleColumns, oracleKeys, oracleIndexes, oracleLinks} {
		rows, err := s.catalogue(ctx, text, name)
		if err != nil {
			return nil, err
		}
		asked[i] = rows
	}
	by := map[string]*table{}
	for _, row := range asked[0] {
		t := &table{place: place{name: row[0]}, view: row[1] == "VIEW"}
		if rows, err := strconv.ParseUint(row[2], 10, 64); err == nil {
			t.rows = &rows
		}
		by[row[0]] = t
	}
	for _, row := range inPlace(asked[1]) {
		if of := oracleColumn(row); by[row[0]] != nil && of != nil {
			by[row[0]].columns = append(by[row[0]].columns, *of)
		}
	}
	for _, held := range oracleGrouped(inPlace(asked[2]), by) {
		if of := by[held.of]; held.apart && held.kind == "P" {
			of.primary = held.names
		} else if held.apart {
			of.keys = append(of.keys, held.names)
		}
	}
	for _, index := range oracleGrouped(inPlace(asked[3]), by) {
		of := by[index.of]
		if i := slices.IndexFunc(of.columns, func(c column) bool { return c.name == index.first }); i >= 0 {
			of.columns[i].indexed = true
		}
		if index.apart && index.kind == "1" {
			of.keys = append(of.keys, index.names)
		}
	}
	oracleReferences(inPlace(asked[4]), by)
	var all []*table
	for _, name := range slices.Sorted(maps.Keys(by)) {
		if len(by[name].columns) > 0 {
			all = append(all, by[name])
		}
	}
	return all, nil
}

// oracleHeldBy is what a constraint or an index holds a table's rows to.
type oracleHeldBy struct {
	of, kind string
	first    string
	names    []string
	apart    bool // it tells the rows apart: DCS reads all of its columns, and none can be empty
}

// oracleGrouped are the constraints or indexes of rows that each name one column of one.
func oracleGrouped(rows []oracleRow, by map[string]*table) (all []*oracleHeldBy) {
	of := map[[2]string]*oracleHeldBy{}
	for _, row := range rows {
		t, field := by[row[0]], row[len(row)-2]
		if t == nil {
			continue
		}
		at := [2]string{row[0], row[1]}
		if of[at] == nil {
			of[at] = &oracleHeldBy{of: row[0], kind: row[2], first: field, apart: true}
			all = append(all, of[at])
		}
		is, there := t.column(field)
		of[at].names, of[at].apart = append(of[at].names, field), of[at].apart && there && !is.nullable
	}
	return all
}

func oracleReferences(rows []oracleRow, by map[string]*table) {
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

var (
	oracleSizes  = regexp.MustCompile(`\(\d+\)`) // the numbers inside "timestamp(6) with time zone"
	oracleUnread = []string{"bfile", "vector", "xmltype", "sdo_geometry"}
)

// oracleColumn is a column from its row of oracleColumns; nil: one whose values DCS does not read.
func oracleColumn(row oracleRow) *column {
	words, bytes, chars, digits, scale := row[2], row[4], row[5], row[7], row[8]
	base := strings.ToLower(oracleSizes.ReplaceAllString(words, ""))
	if row[3] != "" || slices.Contains(oracleUnread, base) {
		return nil
	}
	switch base {
	case "number":
		if scale == "0" || strings.HasPrefix(scale, "-") {
			base = "whole number"
		}
		switch {
		case digits != "" && scale != "" && scale != "0":
			words = "NUMBER(" + digits + "," + scale + ")"
		case digits != "":
			words = "NUMBER(" + digits + ")"
		case base == "whole number":
			words = "INTEGER"
		}
	case "varchar2", "char":
		if words += "(" + bytes + ")"; row[6] == "C" {
			words = row[2] + "(" + chars + " CHAR)"
		}
	case "nvarchar2", "nchar":
		words += "(" + chars + ")"
	case "raw":
		words += "(" + bytes + ")"
	}
	wide, _ := strconv.ParseUint(bytes, 10, 64) //nolint:errcheck // a number Oracle gives
	return &column{
		name: row[1], base: base, declared: words, nullable: row[9] == "Y", cursor: oracleCursor(base), wide: wide,
	}
}

func oracleCursor(base string) bridgev1.CursorKind {
	switch base {
	case "whole number":
		return bridgev1.CursorKind_CURSOR_KIND_INTEGER
	case "number", "float", "binary_float", "binary_double":
		return bridgev1.CursorKind_CURSOR_KIND_NUMBER
	case "date", "timestamp", "timestamp with time zone", "timestamp with local time zone":
		return bridgev1.CursorKind_CURSOR_KIND_DATETIME
	case "raw", "long raw", "blob":
		return bridgev1.CursorKind_CURSOR_KIND_STRING
	default:
		return bridgev1.CursorKind_CURSOR_KIND_UNSPECIFIED
	}
}
