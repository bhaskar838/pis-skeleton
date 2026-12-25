package database

import (
	"context"
	"crypto/tls"
	"database/sql"
	"encoding/hex"
	"errors"
	"fmt"
	"maps"
	"math"
	"net"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/go-sql-driver/mysql"

	"dcs-pis.app/bridge/agent/internal/lan"
	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// mysqlEngine is MySQL or MariaDB: one reader for both. What differs is asked of the server, so an owner who takes one for
// the other still gets a database that is read (ADR-0184).
type mysqlEngine struct {
	is   bridgev1.DatabaseEngine
	name string
}

func (e mysqlEngine) kind() bridgev1.DatabaseEngine { return e.is }

func (e mysqlEngine) title() string { return e.name }

func (mysqlEngine) port() uint16 { return 3306 }

// open signs in, with TLS where the server has it, as postgres.open does (P5-Q8). Servers of an office can be old: one
// whose TLS nothing speaks any more is read without.
func (mysqlEngine) open(ctx context.Context, at reach, within limits) (session, error) {
	s, answered, err := mysqlSignIn(ctx, at, within, everyTLS())
	var said *mysql.MySQLError
	if err != nil && answered && !errors.Is(err, context.DeadlineExceeded) && ctx.Err() == nil &&
		!errors.As(err, &said) && !mysqlUnsupported(err) {
		s, _, err = mysqlSignIn(ctx, at, within, nil)
	}
	if err != nil {
		return nil, mysqlSaid(ctx, err)
	}
	if err := s.begin(ctx); err != nil {
		s.close()
		return nil, err
	}
	return s, nil
}

// everyTLS is TLS with a server of an office, which can be old.
func everyTLS() *tls.Config {
	var ciphers []uint16
	for _, suite := range append(tls.CipherSuites(), tls.InsecureCipherSuites()...) {
		ciphers = append(ciphers, suite.ID)
	}
	return &tls.Config{
		InsecureSkipVerify: true, //nolint:gosec // nobody issues certificates in an office
		MinVersion:         tls.VersionTLS10,
		CipherSuites:       ciphers,
	}
}

// mysqlSignIn also says whether anybody answered at that address.
func mysqlSignIn(ctx context.Context, at reach, within limits, secured *tls.Config) (_ *mysqlSession, answered bool, err error) {
	config := mysql.NewConfig()
	config.User, config.Passwd, config.DBName = at.User, at.Password, at.Database
	config.Net, config.Addr = "tcp", net.JoinHostPort(at.Computer, strconv.Itoa(int(at.Port)))
	config.TLS, config.AllowFallbackToPlaintext = secured, true
	config.Logger = &mysql.NopLogger{} // its words may hold the user's
	config.ConnectionAttributes = "program_name:dcs-bridge"
	config.DialFunc = func(ctx context.Context, network, address string) (net.Conn, error) {
		conn, err := lan.Dialer(dialling).DialContext(ctx, network, address)
		answered = err == nil
		return conn, err
	}
	if err := config.Apply(mysql.Charset("utf8mb4", "")); err != nil {
		return nil, false, err
	}
	connector, err := mysql.NewConnector(config)
	if err != nil {
		return nil, false, err
	}
	ctx, cancel := context.WithTimeout(ctx, 2*dialling)
	defer cancel()
	s := &mysqlSession{pool: sql.OpenDB(connector), within: within}
	if s.conn, err = s.pool.Conn(ctx); err != nil {
		_ = s.pool.Close() //nolint:errcheck // it holds nothing
		return nil, answered, err
	}
	return s, answered, nil
}

// mysqlUnsupported is a way of signing in that the agent does not have: the password itself unencrypted, one hashed as
// before version 4.1, a server's own plugin.
func mysqlUnsupported(err error) bool {
	for _, one := range []error{mysql.ErrCleartextPassword, mysql.ErrOldPassword, mysql.ErrNativePassword, mysql.ErrUnknownPlugin} {
		if errors.Is(err, one) {
			return true
		}
	}
	return false
}

// mysqlNumber is an error of MySQL in the words that hold nothing of what the database holds.
type mysqlNumber uint16

func (n mysqlNumber) Error() string { return fmt.Sprintf("MySQL answered with error %d", uint16(n)) }

// mysqlSaid is err as the engine wants it.
func mysqlSaid(ctx context.Context, err error) error {
	if ctx.Err() != nil {
		return context.Cause(ctx)
	}
	var said *mysql.MySQLError
	switch {
	case errors.As(err, &said):
		return work.Fail(mysqlReason(said.Number), mysqlNumber(said.Number))
	case mysqlUnsupported(err):
		return work.Fail(bridgev1.JobReason_JOB_REASON_UNAUTHORIZED, err)
	default: // nobody there, or not MySQL
		return work.Fail(bridgev1.JobReason_JOB_REASON_UNREACHABLE, err)
	}
}

func mysqlReason(number uint16) bridgev1.JobReason {
	switch number {
	case 1044, 1045, 1130, 1142, 1143, 1227, 1370, 1698, 1820, 1862, 3118, 4151: // a wrong password; not allowed to
		return bridgev1.JobReason_JOB_REASON_UNAUTHORIZED
	case 1205, 1317, 1969, 3024: // a lock's wait, a statement's time
		return bridgev1.JobReason_JOB_REASON_TIMED_OUT
	case 1054, 1146: // dropped while it was read
		return bridgev1.JobReason_JOB_REASON_TABLE_NOT_FOUND
	case 1040, 1049, 1053, 1129, 1152, 1158, 1159, 1160, 1161, 1203, 1226, 1927:
		return bridgev1.JobReason_JOB_REASON_UNREACHABLE // no such database, no room for one more, shutting down
	default:
		return bridgev1.JobReason_JOB_REASON_SOURCE_ERROR
	}
}

type mysqlSession struct {
	pool    *sql.DB
	conn    *sql.Conn // the pool's one
	within  limits
	mariadb bool
}

func (*mysqlSession) words() *dialect { return mysqlWords }

func (s *mysqlSession) answers(ctx context.Context) error {
	return s.query(ctx, mysqlWords.probe(), func([]value) error { return nil })
}

// close hangs up: MySQL takes back a transaction nobody ends.
func (s *mysqlSession) close() {
	_ = s.conn.Close() //nolint:errcheck // it is over either way
	_ = s.pool.Close() //nolint:errcheck // it is over either way
}

const (
	unknownVariable = 1193
	// mysqlMode lets a date of zeros, or 31 February, still be compared, and says nothing else.
	mysqlMode = "ALLOW_INVALID_DATES"
)

func seconds(d time.Duration) int { return max(1, int(math.Ceil(d.Seconds()))) }

// begin starts the one transaction, which can only read, with fixed limits and forms. A server too old for a limit goes
// without it: the agent has its own (raw). One too old for a transaction that only reads (before MySQL 5.6 and MariaDB
// 10.0) gets one that is never committed.
func (s *mysqlSession) begin(ctx context.Context) error {
	version := ""
	err := s.raw(ctx, "SELECT VERSION()", false, func(_ []*sql.ColumnType, row []sql.RawBytes) error {
		version = string(row[0])
		return nil
	})
	if err != nil {
		return err
	}
	s.mariadb = strings.Contains(strings.ToLower(version), "mariadb")
	if err := s.allow(ctx, s.within.statement); err != nil {
		return err
	}
	lock, quiet := seconds(s.within.lock), seconds(max(idle, s.within.statement))
	only, begin := ", READ ONLY", "START TRANSACTION READ ONLY"
	if versionOf(version) < 506 {
		only, begin = "", "START TRANSACTION"
	}
	for _, statement := range []string{
		fmt.Sprintf("SET SESSION lock_wait_timeout = %d", lock),
		fmt.Sprintf("SET SESSION innodb_lock_wait_timeout = %d", lock),
		fmt.Sprintf("SET SESSION wait_timeout = %d", quiet),
		fmt.Sprintf("SET SESSION net_write_timeout = %d", quiet),
		"SET SESSION time_zone = '+00:00'",
		"SET SESSION sql_mode = '" + mysqlMode + "'",
		"SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED" + only,
		begin,
	} {
		if err := s.set(ctx, statement); err != nil {
			return err
		}
	}
	return nil
}

func (s *mysqlSession) set(ctx context.Context, statement string) error {
	ctx, cancel := s.patient(ctx)
	defer cancel()
	_, err := s.conn.ExecContext(ctx, statement)
	var said *mysql.MySQLError
	if err == nil || errors.As(err, &said) && said.Number == unknownVariable {
		return nil
	}
	return mysqlSaid(ctx, err)
}

// allow has the server end a statement after that long.
func (s *mysqlSession) allow(ctx context.Context, long time.Duration) error {
	if s.mariadb {
		return s.set(ctx, fmt.Sprintf("SET SESSION max_statement_time = %d", seconds(long)))
	}
	return s.set(ctx, fmt.Sprintf("SET SESSION max_execution_time = %d", max(1, long.Milliseconds())))
}

func (s *mysqlSession) patience() time.Duration { return s.within.statement + late }

func tooLate() error {
	return work.Fail(bridgev1.JobReason_JOB_REASON_TIMED_OUT, errors.New("no answer"))
}

// patient is ctx for one statement: a server that has gone away says nothing at all.
func (s *mysqlSession) patient(ctx context.Context) (context.Context, context.CancelFunc) {
	return context.WithTimeoutCause(ctx, s.patience(), tooLate())
}

// raw asks for a statement's rows as the driver has them, their numbers as text. With slow, it is each row that is waited
// for, and not all of them: take may be slow.
func (s *mysqlSession) raw(
	ctx context.Context, text string, slow bool, take func(types []*sql.ColumnType, row []sql.RawBytes) error,
) error {
	ctx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	timer := time.AfterFunc(s.patience(), func() { cancel(tooLate()) })
	defer timer.Stop()
	rows, err := s.conn.QueryContext(ctx, text)
	if err != nil {
		return mysqlSaid(ctx, err)
	}
	defer func() {
		cancel(nil) // first: closing rows that were not all read would read them
		_ = rows.Close()
	}()
	types, err := rows.ColumnTypes()
	if err != nil {
		return mysqlSaid(ctx, err)
	}
	row, into := make([]sql.RawBytes, len(types)), make([]any, len(types))
	for i := range row {
		into[i] = &row[i]
	}
	for rows.Next() {
		if err := rows.Scan(into...); err != nil {
			return mysqlSaid(ctx, err)
		}
		if slow {
			timer.Stop()
		}
		if err := take(types, row); err != nil {
			return err
		}
		if slow {
			timer.Reset(s.patience())
		}
	}
	if err := rows.Err(); err != nil {
		return mysqlSaid(ctx, err)
	}
	return nil
}

func (s *mysqlSession) query(ctx context.Context, asked statement, take func([]value) error) error {
	return s.raw(ctx, mysqlWritten(asked), false, mysqlKept(take))
}

// stream is one statement too: MySQL has no cursors a client may read through. Its time is the longest a session may be
// quiet, for the server counts the time its rows are taken in with it.
func (s *mysqlSession) stream(ctx context.Context, asked statement, take func([]value) error) error {
	if err := s.allow(ctx, max(idle, s.within.statement)); err != nil {
		return err
	}
	return s.raw(ctx, mysqlWritten(asked), true, mysqlKept(take))
}

// mysqlKept hands take a row's values as DCS keeps them.
func mysqlKept(take func([]value) error) func([]*sql.ColumnType, []sql.RawBytes) error {
	var kinds []mysqlKind
	var row []value
	return func(types []*sql.ColumnType, texts []sql.RawBytes) error {
		if kinds == nil {
			for _, of := range types {
				kinds = append(kinds, mysqlKindOf(of.DatabaseTypeName()))
			}
			row = make([]value, len(types))
		}
		for i, text := range texts {
			row[i] = nil
			if text != nil {
				row[i] = kinds[i].keep(text)
			}
		}
		return take(row)
	}
}

// ---------------------------------------------------------------------------------------------- what a statement binds

var mysqlDigits = regexp.MustCompile(`^-?[0-9]+(\.[0-9]+)?$`)

// mysqlWritten is a statement with its values in it. The driver would send them apart, as text: MySQL compares a text with
// an exact number as if both were floating-point ones, and pages of a decimal key would lose rows. So a number is written
// as one, once it is seen to be one, and any other value as the hexadecimal digits of its bytes: nothing of it can be read
// as a word of the statement, and nothing has to be escaped.
func mysqlWritten(asked statement) string {
	var text strings.Builder
	from := 0
	for i, at := range asked.at {
		text.WriteString(asked.text[from:at])
		text.WriteString(mysqlLiteral(asked.values[i], asked.columns[i].base))
		from = at + len("?")
	}
	text.WriteString(asked.text[from:])
	return text.String()
}

func mysqlLiteral(v value, base string) string {
	text := ""
	switch v := v.(type) {
	case bool:
		return strings.ToUpper(strconv.FormatBool(v))
	case whole:
		if mysqlDigits.MatchString(string(v)) {
			return string(v)
		}
		text = string(v)
	case string:
		text = v
	case noDate:
		text = string(v)
	default:
		return "NULL"
	}
	switch mysqlKindOf(strings.ToUpper(base)) {
	case mysqlWhole, mysqlBits:
		if mysqlDigits.MatchString(text) {
			return text
		}
	case mysqlDecimal: // 1.2E-7 too, which as a number of a statement would be a floating-point one
		if mysqlDigits.MatchString(text) {
			return text
		}
		return "CAST(" + mysqlQuoted(text) + " AS DECIMAL(65, 30))"
	case mysqlFloat:
		if number, err := strconv.ParseFloat(text, 64); err == nil && !math.IsInf(number, 0) && !math.IsNaN(number) {
			return strconv.FormatFloat(number, 'e', -1, 64)
		}
	case mysqlRaw:
		if digits, is := strings.CutPrefix(text, `\x`); is {
			if raw, err := hex.DecodeString(digits); err == nil {
				return "x'" + hex.EncodeToString(raw) + "'"
			}
		}
	case mysqlMoment, mysqlInstant:
		if at, err := time.Parse(time.RFC3339Nano, text); err == nil {
			text = at.UTC().Format("2006-01-02 15:04:05.999999")
		} else if len(text) > 10 && text[10] == 'T' {
			text = text[:10] + " " + text[11:]
		}
	case mysqlText:
	}
	return mysqlQuoted(text)
}

func mysqlQuoted(text string) string { return "_utf8mb4 x'" + hex.EncodeToString([]byte(text)) + "'" }

// mysqlOrdered: an ENUM or a SET is put in order by its place in the declaration, and compared as its text.
func mysqlOrdered(of column, written string) string {
	if of.base == "enum" || of.base == "set" {
		return "CAST(" + written + " AS CHAR) COLLATE utf8mb4_bin"
	}
	return written
}

// ------------------------------------------------------------------------------------------------- what a database holds

const mysqlDatabase = " WHERE TABLE_SCHEMA = DATABASE()"

// tables are the tables and views of the database the owner named. MariaDB keeps its sequences among them.
func (s *mysqlSession) tables(ctx context.Context, most int) ([]*table, int, error) {
	found, err := s.find(ctx, "")
	if err != nil {
		return nil, 0, err
	}
	more := max(0, len(found)-most)
	return found[:len(found)-more], more, nil
}

func (s *mysqlSession) table(ctx context.Context, at place) (*table, error) {
	if at.namespace != "" {
		return nil, nil
	}
	found, err := s.find(ctx, " AND TABLE_NAME = "+mysqlQuoted(at.name))
	if err != nil {
		return nil, err
	}
	for _, one := range found { // some servers find Orders for orders
		if one.place == at {
			return one, nil
		}
	}
	return nil, nil
}

func (s *mysqlSession) find(ctx context.Context, among string) (found []*table, err error) {
	by := map[string]*table{}
	var asked mysqlCatalogue = func(text string, take func(row []sql.RawBytes) error) error {
		return s.raw(ctx, text, false, func(_ []*sql.ColumnType, row []sql.RawBytes) error { return take(row) })
	}
	err = asked(`SELECT TABLE_NAME, TABLE_TYPE, TABLE_ROWS FROM information_schema.TABLES`+mysqlDatabase+among,
		func(row []sql.RawBytes) error {
			is := string(row[1])
			if is == "SEQUENCE" || is == "TEMPORARY" {
				return nil
			}
			t := &table{place: place{name: string(row[0])}, view: strings.HasSuffix(is, "VIEW")}
			if rows, err := strconv.ParseUint(string(row[2]), 10, 64); err == nil {
				t.rows = &rows
			}
			by[t.place.name] = t
			return nil
		})
	if err != nil || len(by) == 0 {
		return nil, err
	}
	err = asked(`SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, COLUMN_TYPE, IS_NULLABLE, EXTRA
		FROM information_schema.COLUMNS`+mysqlDatabase+among+` ORDER BY TABLE_NAME, ORDINAL_POSITION`,
		func(row []sql.RawBytes) error {
			base := strings.ToLower(string(row[2]))
			t := by[string(row[0])]
			if t == nil || base == "vector" { // a model's numbers
				return nil
			}
			t.columns = append(t.columns, column{
				name: string(row[1]), base: base, declared: string(row[3]), nullable: strings.EqualFold(string(row[4]), "YES"),
				cursor: mysqlKindOf(strings.ToUpper(base)).cursor(),
				moved:  strings.Contains(strings.ToLower(string(row[5])), "on update current_timestamp"),
			})
			return nil
		})
	if err == nil {
		err = mysqlIndexes(asked, among, by)
	}
	if err == nil {
		err = mysqlReferences(asked, among, by)
	}
	if err != nil {
		return nil, err
	}
	return mysqlSorted(by), nil
}

// mysqlSorted are the tables that have a column the agent reads, by name.
func mysqlSorted(by map[string]*table) (all []*table) {
	for _, name := range slices.Sorted(maps.Keys(by)) {
		if len(by[name].columns) > 0 {
			all = append(all, by[name])
		}
	}
	return all
}

type mysqlCatalogue func(text string, take func(row []sql.RawBytes) error) error

// mysqlIndexes finds the tables' keys. An index with an expression in it, or a column the agent does not read, tells no rows
// apart that DCS could, and neither does one whose columns may be empty.
func mysqlIndexes(asked mysqlCatalogue, among string, by map[string]*table) error {
	type index struct {
		at    place // its table's name, and its own
		names []string
		holds bool // every row of its table to its columns
	}
	var all []*index
	err := asked(`SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, COLUMN_NAME FROM information_schema.STATISTICS`+
		mysqlDatabase+among+` ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX`,
		func(row []sql.RawBytes) error {
			t := by[string(row[0])]
			if t == nil {
				return nil
			}
			of := place{string(row[0]), string(row[1])}
			first := len(all) == 0 || all[len(all)-1].at != of
			if first {
				all = append(all, &index{at: of, holds: string(row[2]) == "0"})
			}
			is := all[len(all)-1]
			i := slices.IndexFunc(t.columns, func(c column) bool { return row[3] != nil && c.name == string(row[3]) })
			if i < 0 {
				is.holds = false
				return nil
			}
			t.columns[i].indexed = t.columns[i].indexed || first
			is.names, is.holds = append(is.names, t.columns[i].name), is.holds && !t.columns[i].nullable
			return nil
		})
	for _, one := range all {
		switch of := by[one.at.namespace]; {
		case !one.holds:
		case one.at.name == "PRIMARY":
			of.primary = one.names
		default:
			of.keys = append(of.keys, one.names)
		}
	}
	return err
}

// mysqlReferences finds the tables' foreign keys.
func mysqlReferences(asked mysqlCatalogue, among string, by map[string]*table) error {
	last := place{}
	return asked(`SELECT TABLE_NAME, CONSTRAINT_NAME, COLUMN_NAME,
			CASE WHEN REFERENCED_TABLE_SCHEMA = DATABASE() THEN '' ELSE REFERENCED_TABLE_SCHEMA END,
			REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME
		FROM information_schema.KEY_COLUMN_USAGE`+mysqlDatabase+among+` AND REFERENCED_TABLE_NAME IS NOT NULL
		ORDER BY TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION`,
		func(row []sql.RawBytes) error {
			t := by[string(row[0])]
			if t == nil {
				return nil
			}
			if at := (place{string(row[0]), string(row[1])}); at != last {
				last = at
				t.foreign = append(t.foreign, reference{to: place{string(row[3]), string(row[4])}})
			}
			f := &t.foreign[len(t.foreign)-1]
			f.columns, f.referred = append(f.columns, string(row[2])), append(f.referred, string(row[5]))
			return nil
		})
}

// -------------------------------------------------------------------------------------------------------------- values

// mysqlKind is how a type's values are kept.
type mysqlKind int

const (
	mysqlText mysqlKind = iota
	mysqlWhole
	mysqlBits
	mysqlDecimal
	mysqlFloat
	mysqlDay
	mysqlMoment  // a date and a time of nowhere in particular
	mysqlInstant // in UTC, as the session asks for it
	mysqlRaw
)

var mysqlKinds = map[string]mysqlKind{
	"TINYINT": mysqlWhole, "SMALLINT": mysqlWhole, "MEDIUMINT": mysqlWhole, "INT": mysqlWhole, "BIGINT": mysqlWhole,
	"YEAR": mysqlWhole, "BIT": mysqlBits, "DECIMAL": mysqlDecimal, "FLOAT": mysqlFloat, "DOUBLE": mysqlFloat,
	"DATE": mysqlDay, "DATETIME": mysqlMoment, "TIMESTAMP": mysqlInstant, "BINARY": mysqlRaw, "VARBINARY": mysqlRaw,
	"TINYBLOB": mysqlRaw, "BLOB": mysqlRaw, "MEDIUMBLOB": mysqlRaw, "LONGBLOB": mysqlRaw, "GEOMETRY": mysqlRaw,
}

// mysqlKindOf is a type's, by the name the catalogue or the driver has for it. Any other is text: a TIME may be 27 hours.
func mysqlKindOf(name string) mysqlKind { return mysqlKinds[strings.TrimPrefix(name, "UNSIGNED ")] }

func (k mysqlKind) cursor() bridgev1.CursorKind {
	switch k {
	case mysqlWhole, mysqlBits:
		return bridgev1.CursorKind_CURSOR_KIND_INTEGER
	case mysqlDecimal, mysqlFloat:
		return bridgev1.CursorKind_CURSOR_KIND_NUMBER
	case mysqlDay, mysqlMoment, mysqlInstant:
		return bridgev1.CursorKind_CURSOR_KIND_DATETIME
	case mysqlRaw:
		return bridgev1.CursorKind_CURSOR_KIND_STRING
	default:
		return bridgev1.CursorKind_CURSOR_KIND_UNSPECIFIED
	}
}

// keep is a value of that kind as DCS keeps it.
func (k mysqlKind) keep(raw []byte) value {
	switch k {
	case mysqlWhole:
		return whole(raw)
	case mysqlBits:
		number := uint64(0)
		for _, b := range raw { // 64 of them at the most
			number = number<<8 | uint64(b)
		}
		return whole(strconv.FormatUint(number, 10))
	case mysqlDecimal:
		text := string(raw)
		for len(text) > 1 && text[0] == '0' && text[1] != '.' { // ZEROFILL
			text = text[1:]
		}
		return decimal(text)
	case mysqlFloat:
		return float(string(raw))
	case mysqlRaw:
		return hexed(raw)
	case mysqlDay, mysqlMoment, mysqlInstant:
		return k.when(string(raw))
	default:
		return string(raw)
	}
}

// when is a date, or a date and a time. MySQL holds some no calendar has: those of zeros say there is none, and 31 February
// stays as it is written.
func (k mysqlKind) when(text string) value {
	if strings.HasPrefix(text, "0000-00-00") && strings.Trim(text, "0-: .") == "" {
		return noDate(text)
	}
	if k == mysqlDay || len(text) < 19 {
		return text
	}
	if day, err := time.Parse(time.DateTime, text[:19]); err != nil || day.Year() == 0 {
		return text
	}
	at := moment(text)
	if k == mysqlInstant {
		at += "+00:00"
	}
	return at
}
