package database

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5/pgconn"

	"dcs-pis.app/bridge/agent/internal/lan"
	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	// maxMessage is the longest row Postgres may send: it is held in memory whole, on a computer people work on.
	maxMessage = 256 << 20
	// idle is how long Postgres keeps a session that says nothing: longer than the spool may be full.
	idle = 30 * time.Minute
	// late is how much longer than a statement may take its answer is waited for: Postgres itself ends it first.
	late = time.Minute
	// fetched is how many rows a stream takes at a time.
	fetched = 5_000
)

// postgres is PostgreSQL, over the protocol itself (pgconn): text both ways, so that every value has the server's words
// for it and a bound one the type of the column it is compared with.
type postgres struct{}

// forgetPostgres unsets what this computer's own Postgres programs go by (PGSERVICE, PGPASSFILE): none of it may send the
// agent anywhere its owner did not.
func forgetPostgres() {
	for _, variable := range os.Environ() {
		if name, _, _ := strings.Cut(variable, "="); strings.HasPrefix(strings.ToUpper(name), "PG") {
			_ = os.Unsetenv(name) //nolint:errcheck // a name the system gave
		}
	}
}

func (postgres) kind() bridgev1.DatabaseEngine {
	return bridgev1.DatabaseEngine_DATABASE_ENGINE_POSTGRES
}

func (postgres) title() string { return "PostgreSQL" }

func (postgres) port() uint16 { return 5432 }

// open signs in, with TLS where the server has it. Its certificate is nobody's to check in an office's own network, and a
// server without TLS is read all the same (P5-Q8).
func (postgres) open(ctx context.Context, at reach, within limits) (session, error) {
	config, err := pgconn.ParseConfig("host=localhost port=1 dbname=none user=none password=none sslmode=disable")
	if err != nil {
		return nil, err
	}
	config.Host, config.Port, config.Database = at.Computer, at.Port, at.Database
	config.User, config.Password = at.User, at.Password
	config.ConnectTimeout = dialling
	config.DialFunc = lan.Dialer(dialling).DialContext
	config.TLSConfig = &tls.Config{InsecureSkipVerify: true} //nolint:gosec // see above
	config.Fallbacks = []*pgconn.FallbackConfig{{Host: at.Computer, Port: at.Port}}
	config.RuntimeParams = map[string]string{"application_name": "dcs-bridge", "client_encoding": "UTF8"}
	config.MaxProtocolMessageBodyLen = maxMessage
	conn, err := pgconn.ConnectConfig(ctx, config)
	if err != nil {
		return nil, postgresSaid(ctx, err)
	}
	s := &postgresSession{conn: conn, within: within, version: versionOf(conn.ParameterStatus("server_version"))}
	if err := s.begin(ctx); err != nil {
		s.close() //nolint:contextcheck // when ctx is over too
		return nil, err
	}
	return s, nil
}

// versionOf is a server's version as one number: 906 for 9.6, 1600 for 16.3.
func versionOf(text string) int {
	numbers := strings.FieldsFunc(text, func(r rune) bool { return r < '0' || r > '9' })
	if len(numbers) == 0 {
		return 0
	}
	major, _ := strconv.Atoi(numbers[0]) //nolint:errcheck // 0: an old one
	minor := 0
	if major < 10 && len(numbers) > 1 {
		minor, _ = strconv.Atoi(numbers[1]) //nolint:errcheck // 0: an old one
	}
	return major*100 + minor
}

// sqlState is an error of Postgres in the words that hold nothing of what the database holds.
type sqlState string

func (s sqlState) Error() string { return "Postgres answered with SQLSTATE " + string(s) }

// postgresSaid is err as the engine wants it.
func postgresSaid(ctx context.Context, err error) error {
	if ctx.Err() != nil {
		return context.Cause(ctx)
	}
	var said *pgconn.PgError
	if !errors.As(err, &said) { // nobody there, or not Postgres
		var refused *pgconn.ConnectError
		if errors.As(err, &refused) {
			err = refused.Unwrap()
		}
		return work.Fail(bridgev1.JobReason_JOB_REASON_UNREACHABLE, err)
	}
	return work.Fail(stateReason(said.Code), sqlState(said.Code))
}

func stateReason(state string) bridgev1.JobReason {
	switch {
	case strings.HasPrefix(state, "28"), state == "42501": // a wrong password; not allowed to
		return bridgev1.JobReason_JOB_REASON_UNAUTHORIZED
	case state == "57014", state == "55P03": // the statement's time, or the lock's
		return bridgev1.JobReason_JOB_REASON_TIMED_OUT
	case state == "42P01", state == "42703": // dropped while it was read
		return bridgev1.JobReason_JOB_REASON_TABLE_NOT_FOUND
	case state == "3D000", strings.HasPrefix(state, "08"), strings.HasPrefix(state, "53"), strings.HasPrefix(state, "57P"):
		return bridgev1.JobReason_JOB_REASON_UNREACHABLE // no such database, no room for one more, shutting down
	default:
		return bridgev1.JobReason_JOB_REASON_SOURCE_ERROR
	}
}

type postgresSession struct {
	conn    *pgconn.PgConn
	within  limits
	version int
	types   postgresTypes // nil: not asked for yet
}

func (*postgresSession) words() *dialect { return postgresWords }

func (s *postgresSession) answers(ctx context.Context) error {
	return s.query(ctx, postgresWords.probe(), func([]value) error { return nil })
}

// begin starts a transaction, which can only read, with fixed limits and forms. It holds nothing until it is asked.
func (s *postgresSession) begin(ctx context.Context, before ...string) error {
	said := append(before, "BEGIN READ ONLY",
		fmt.Sprintf("SET LOCAL statement_timeout = %d", s.within.statement.Milliseconds()),
		fmt.Sprintf("SET LOCAL lock_timeout = %d", s.within.lock.Milliseconds()),
		"SET LOCAL TimeZone = 'UTC'",
		"SET LOCAL DateStyle = 'ISO'",
		"SET LOCAL IntervalStyle = 'iso_8601'",
		"SET LOCAL bytea_output = 'hex'",
		"SET LOCAL extra_float_digits = 3", // every digit, before version 12 too
	)
	if s.version >= 906 {
		said = append(said, fmt.Sprintf("SET LOCAL idle_in_transaction_session_timeout = %d", idle.Milliseconds()))
	}
	ctx, cancel := s.patient(ctx)
	defer cancel()
	if _, err := s.conn.Exec(ctx, strings.Join(said, "; ")).ReadAll(); err != nil {
		return postgresSaid(ctx, err)
	}
	return nil
}

func (s *postgresSession) release(ctx context.Context) error { return s.begin(ctx, "ROLLBACK") }

// patient is ctx for one statement: a server that has gone away says nothing at all.
func (s *postgresSession) patient(ctx context.Context) (context.Context, context.CancelFunc) {
	return context.WithTimeoutCause(ctx, s.within.statement+late,
		work.Fail(bridgev1.JobReason_JOB_REASON_TIMED_OUT, errors.New("no answer")))
}

// close hangs up: Postgres takes back a transaction nobody ends.
func (s *postgresSession) close() {
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	_ = s.conn.Close(ctx) //nolint:errcheck // it is over either way
}

// raw asks for a statement's rows as the server writes them.
func (s *postgresSession) raw(
	ctx context.Context, text string, bound [][]byte, take func(fields []pgconn.FieldDescription, row [][]byte) error,
) error {
	ctx, cancel := s.patient(ctx)
	defer cancel()
	result := s.conn.ExecParams(ctx, text, bound, nil, nil, nil)
	for result.NextRow() {
		if err := take(result.FieldDescriptions(), result.Values()); err != nil {
			s.close() //nolint:contextcheck // when ctx is over too
			return err
		}
	}
	if _, err := result.Close(); err != nil {
		return postgresSaid(ctx, err)
	}
	return nil
}

func postgresText(values []value) [][]byte {
	bound := make([][]byte, 0, len(values))
	for _, v := range values {
		switch v := v.(type) {
		case string:
			bound = append(bound, []byte(v))
		case whole:
			bound = append(bound, []byte(v))
		case bool:
			bound = append(bound, strconv.AppendBool(nil, v))
		default:
			bound = append(bound, nil)
		}
	}
	return bound
}

func (s *postgresSession) query(ctx context.Context, asked statement, take func([]value) error) error {
	if err := s.learn(ctx); err != nil {
		return err
	}
	return s.raw(ctx, asked.text, postgresText(asked.values), s.kept(take))
}

// kept hands take a row's values as DCS keeps them.
func (s *postgresSession) kept(take func([]value) error) func([]pgconn.FieldDescription, [][]byte) error {
	var kinds []postgresKind
	var row []value
	return func(fields []pgconn.FieldDescription, texts [][]byte) error {
		if kinds == nil {
			for _, field := range fields {
				kinds = append(kinds, s.types.kind(field.DataTypeOID))
			}
			row = make([]value, len(fields))
		}
		for i, text := range texts {
			row[i] = nil
			if text != nil {
				row[i] = kinds[i].keep(string(text))
			}
		}
		return take(row)
	}
}

// stream reads through a cursor: each FETCH is a statement of its own, with its own time.
func (s *postgresSession) stream(ctx context.Context, asked statement, take func([]value) error) error {
	if err := s.learn(ctx); err != nil {
		return err
	}
	declare := "DECLARE dcs NO SCROLL CURSOR FOR " + asked.text
	if err := s.raw(ctx, declare, postgresText(asked.values), nil); err != nil {
		return err
	}
	each := s.kept(take)
	for {
		rows := 0
		err := s.raw(ctx, fmt.Sprintf("FETCH FORWARD %d FROM dcs", fetched), nil,
			func(fields []pgconn.FieldDescription, row [][]byte) error {
				rows++
				return each(fields, row)
			})
		if err != nil || rows < fetched {
			return err
		}
	}
}

// tables are the tables and views of every schema but Postgres's own. A partition is read through the table it is of.
func (s *postgresSession) tables(ctx context.Context, most int) ([]*table, int, error) {
	found, oids, err := s.find(ctx, "", nil)
	if err != nil {
		return nil, 0, err
	}
	more := max(0, len(found)-most)
	found, oids = found[:len(found)-more], oids[:len(oids)-more]
	return found, more, s.describe(ctx, found, oids)
}

func (s *postgresSession) table(ctx context.Context, at place) (*table, error) {
	found, oids, err := s.find(ctx, " AND n.nspname = $1 AND c.relname = $2", []value{at.namespace, at.name})
	if err != nil || len(found) == 0 {
		return nil, err
	}
	return found[0], s.describe(ctx, found, oids)
}

func (s *postgresSession) find(ctx context.Context, among string, bound []value) (found []*table, oids []string, err error) {
	if s.version >= 1000 {
		among = " AND NOT c.relispartition" + among
	}
	err = s.raw(ctx, `
		SELECT c.oid, n.nspname, c.relname, c.relkind IN ('v', 'm'), c.reltuples::bigint, c.relkind
		FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
		WHERE c.relkind IN ('r', 'p', 'f', 'v', 'm') AND n.nspname <> 'information_schema'
		  AND left(n.nspname::text, 3) <> 'pg_'`+among+`
		ORDER BY n.nspname, c.relname`, postgresText(bound),
		func(_ []pgconn.FieldDescription, row [][]byte) error {
			t := &table{place: place{string(row[1]), string(row[2])}, view: string(row[3]) == "t"}
			if rows, err := strconv.ParseUint(string(row[4]), 10, 64); err == nil && string(row[5]) != "v" { // -1: never counted
				t.rows = &rows
			}
			found, oids = append(found, t), append(oids, string(row[0]))
			return nil
		})
	return found, oids, err
}

// describe says what the tables with those oids hold: columns, keys and foreign keys.
func (s *postgresSession) describe(ctx context.Context, found []*table, oids []string) error {
	if len(found) == 0 {
		return nil
	}
	if err := s.learn(ctx); err != nil {
		return err
	}
	those := [][]byte{[]byte("{" + strings.Join(oids, ",") + "}")}
	by := map[string]*table{}
	for i, t := range found {
		by[oids[i]] = t
	}
	numbers := map[*table]map[string]int{} // a column's number in the catalogue, and its place in the table
	err := s.raw(ctx, `
		SELECT a.attrelid, a.attnum, a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod), a.attnotnull, a.atttypid
		FROM pg_catalog.pg_attribute a
		WHERE a.attrelid = ANY ($1::oid[]) AND a.attnum > 0 AND NOT a.attisdropped
		ORDER BY a.attrelid, a.attnum`, those,
		func(_ []pgconn.FieldDescription, row [][]byte) error {
			t := by[string(row[0])]
			if numbers[t] == nil {
				numbers[t] = map[string]int{}
			}
			numbers[t][string(row[1])] = len(t.columns)
			oid, err := strconv.ParseUint(string(row[5]), 10, 32)
			t.columns = append(t.columns, column{
				name: string(row[2]), declared: string(row[3]), nullable: string(row[4]) != "t",
				cursor: s.types.kind(uint32(oid)).cursor(),
			})
			return err
		})
	if err != nil {
		return err
	}
	if err := s.indexes(ctx, those, by, numbers); err != nil {
		return err
	}
	return s.raw(ctx, `
		SELECT k.conrelid, n.nspname, c.relname,
			(SELECT array_to_json(array_agg(a.attname ORDER BY u.n)) FROM unnest(k.conkey) WITH ORDINALITY u(attnum, n)
				JOIN pg_catalog.pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = u.attnum),
			(SELECT array_to_json(array_agg(a.attname ORDER BY u.n)) FROM unnest(k.confkey) WITH ORDINALITY u(attnum, n)
				JOIN pg_catalog.pg_attribute a ON a.attrelid = k.confrelid AND a.attnum = u.attnum)
		FROM pg_catalog.pg_constraint k
		JOIN pg_catalog.pg_class c ON c.oid = k.confrelid JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
		WHERE k.contype = 'f' AND k.conrelid = ANY ($1::oid[]) ORDER BY k.conrelid, k.conname`, those,
		func(_ []pgconn.FieldDescription, row [][]byte) error {
			f := reference{to: place{string(row[1]), string(row[2])}}
			err := errors.Join(json.Unmarshal(row[3], &f.columns), json.Unmarshal(row[4], &f.referred))
			t := by[string(row[0])]
			t.foreign = append(t.foreign, f)
			return err
		})
}

// indexes finds the tables' keys. A partial index, one over an expression and one that was not built hold no table to
// their columns, and neither does one whose columns may be empty.
func (s *postgresSession) indexes(
	ctx context.Context, those [][]byte, by map[string]*table, numbers map[*table]map[string]int,
) error {
	width := "i.indnatts"
	if s.version >= 1100 {
		width = "i.indnkeyatts" // what INCLUDE adds is not of the key
	}
	return s.raw(ctx, `
		SELECT i.indrelid, i.indisprimary, i.indkey, `+width+`,
			i.indisunique AND i.indisvalid AND i.indpred IS NULL AND i.indexprs IS NULL
		FROM pg_catalog.pg_index i WHERE i.indrelid = ANY ($1::oid[])`, those,
		func(_ []pgconn.FieldDescription, row [][]byte) error {
			t := by[string(row[0])]
			of := strings.Fields(string(row[2]))
			if wide, err := strconv.Atoi(string(row[3])); err == nil && wide < len(of) {
				of = of[:wide]
			}
			var names []string
			unique := string(row[4]) == "t"
			for i, number := range of {
				at, there := numbers[t][number]
				if !there { // an expression, or the row's own number
					unique = false
					break
				}
				if i == 0 {
					t.columns[at].indexed = true
				}
				unique = unique && !t.columns[at].nullable
				names = append(names, t.columns[at].name)
			}
			switch {
			case !unique:
			case string(row[1]) == "t":
				t.primary = names
			default:
				t.keys = append(t.keys, names)
			}
			return nil
		})
}

// postgresKind is how a type's values are kept.
type postgresKind int

const (
	asText postgresKind = iota
	asTruth
	asWhole
	asDecimal
	asFloat
	asMoment // a date and a time
	asDay
	asClock
	asDocument
	asBytes
	asBox
	listOf postgresKind = 1 << 8 // added to its elements' kind
)

var postgresKinds = map[uint32]postgresKind{
	16: asTruth, 17: asBytes, 20: asWhole, 21: asWhole, 23: asWhole, 26: asWhole, 114: asDocument, 603: asBox, 700: asFloat,
	701: asFloat, 1082: asDay, 1083: asClock, 1114: asMoment, 1184: asMoment, 1266: asClock, 1700: asDecimal, 3802: asDocument,
}

// postgresTypes are the types of a database that others are made of: a domain's base, a list's elements.
type postgresTypes map[uint32]struct {
	base, element uint32
}

// learn asks for the database's own types, once.
func (s *postgresSession) learn(ctx context.Context) error {
	if s.types != nil {
		return nil
	}
	types := postgresTypes{}
	err := s.raw(ctx, `
		SELECT t.oid, CASE t.typtype WHEN 'd' THEN t.typbasetype ELSE 0 END, CASE t.typlen WHEN -1 THEN t.typelem ELSE 0 END
		FROM pg_catalog.pg_type t WHERE t.typtype = 'd' OR t.typlen = -1 AND t.typelem <> 0`, nil,
		func(_ []pgconn.FieldDescription, row [][]byte) error {
			var numbers [3]uint32
			for i, text := range row {
				number, err := strconv.ParseUint(string(text), 10, 32)
				if err != nil {
					return err
				}
				numbers[i] = uint32(number)
			}
			types[numbers[0]] = struct{ base, element uint32 }{numbers[1], numbers[2]}
			return nil
		})
	if err == nil {
		s.types = types
	}
	return err
}

func (t postgresTypes) kind(oid uint32) postgresKind {
	if kind, known := postgresKinds[oid]; known {
		return kind
	}
	is := t[oid]
	switch {
	case is.base != 0:
		return t.kind(is.base)
	case is.element != 0:
		if of := t.kind(is.element); of&listOf == 0 {
			return of | listOf
		}
	}
	return asText
}

func (k postgresKind) cursor() bridgev1.CursorKind {
	switch k {
	case asWhole:
		return bridgev1.CursorKind_CURSOR_KIND_INTEGER
	case asDecimal, asFloat:
		return bridgev1.CursorKind_CURSOR_KIND_NUMBER
	case asMoment, asDay:
		return bridgev1.CursorKind_CURSOR_KIND_DATETIME
	case asBytes:
		return bridgev1.CursorKind_CURSOR_KIND_STRING
	default:
		return bridgev1.CursorKind_CURSOR_KIND_UNSPECIFIED
	}
}

// keep is a value of that kind, as the server writes it, as DCS keeps it.
func (k postgresKind) keep(text string) value {
	switch k {
	case asTruth:
		return text == "t"
	case asWhole:
		return whole(text)
	case asDecimal:
		return decimal(text)
	case asFloat:
		return float(text)
	case asMoment:
		return moment(text)
	case asClock:
		at, _ := clock(text)
		return at
	case asDocument:
		return document(text)
	case asText, asDay, asBytes, asBox:
		return text
	default:
		if list, ok := (k &^ listOf).list(text); ok {
			return list
		}
		return text
	}
}

// list is a Postgres list ({1,2,NULL}, {{a,"b c"},{...}}) as a JSON one.
func (k postgresKind) list(text string) (string, bool) {
	if strings.HasPrefix(text, "[") { // [2:3]={...}: where its numbering begins
		_, text, _ = strings.Cut(text, "=")
	}
	var into bytes.Buffer
	rest, ok := k.items(&into, text)
	return into.String(), ok && rest == ""
}

// items writes the list text begins with, and gives what comes after it.
func (k postgresKind) items(into *bytes.Buffer, text string) (rest string, ok bool) {
	between := ","
	if k == asBox { // (1,1),(0,0): the one type whose lists have another
		between = ";"
	}
	text, ok = strings.CutPrefix(text, "{")
	if !ok {
		return "", false
	}
	into.WriteByte('[')
	for first := true; ; first = false {
		if after, end := strings.CutPrefix(text, "}"); end && first {
			into.WriteByte(']')
			return after, true
		}
		if !first {
			into.WriteByte(',')
		}
		switch {
		case text == "":
			return "", false
		case text[0] == '{':
			if text, ok = k.items(into, text); !ok {
				return "", false
			}
		case text[0] == '"':
			var item strings.Builder
			at := 1
			for ; at < len(text) && text[at] != '"'; at++ {
				if text[at] == '\\' {
					at++
				}
				if at < len(text) {
					item.WriteByte(text[at])
				}
			}
			if at >= len(text) {
				return "", false
			}
			k.item(into, item.String())
			text = text[at+1:]
		default:
			at := strings.IndexAny(text, between+"}")
			if at < 0 {
				return "", false
			}
			if text[:at] == "NULL" {
				into.WriteString("null")
			} else {
				k.item(into, text[:at])
			}
			text = text[at:]
		}
		if after, end := strings.CutPrefix(text, "}"); end {
			into.WriteByte(']')
			return after, true
		}
		if text, ok = strings.CutPrefix(text, between); !ok {
			return "", false
		}
	}
}

// item is one value in a list: a number and a document as they are, any other text in quotes.
func (k postgresKind) item(into *bytes.Buffer, text string) {
	if k == asDocument && json.Compact(into, []byte(text)) == nil {
		return
	}
	v := k.keep(text)
	if number, is := v.(string); is && (k == asDecimal || k == asFloat) && !strings.ContainsAny(number, "nN") {
		into.WriteString(number) // not NaN, nor Infinity
		return
	}
	write(into, v)
}
