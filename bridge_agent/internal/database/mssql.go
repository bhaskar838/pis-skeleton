package database

import (
	"context"
	"crypto/tls"
	"database/sql"
	"database/sql/driver"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	mssql "github.com/microsoft/go-mssqldb"
	"github.com/microsoft/go-mssqldb/msdsn"

	"dcs-pis.app/bridge/agent/internal/lan"
	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	// mssqlDials is how many addresses are tried before the database is given up: each may send the agent on to another.
	mssqlDials = 8
	// mssqlLongest is SET TEXTSIZE's highest.
	mssqlLongest = 1<<31 - 1
)

// mssqlNoDatabase are the numbers of a database that cannot be opened, though the password was right. The server refuses
// the sign-in with it (4060), or signs in to another database instead: the user's usual one (4063) or its own (4061). The
// driver takes any error for a refusal, so nothing of another database is read. 4062 and 4064 are of the user's usual one.
var mssqlNoDatabase = []int32{4060, 4061, 4062, 4063, 4064}

// sqlServer is Microsoft SQL Server, 2005 and every release since, over its own protocol (go-mssqldb), as DCS's own
// connector reads it (ADR-0186, ADR-0188). It has no transaction that only reads: the session sends SELECTs alone, and what
// it began is never committed.
type sqlServer struct{}

func (sqlServer) kind() bridgev1.DatabaseEngine { return bridgev1.DatabaseEngine_DATABASE_ENGINE_MSSQL }

func (sqlServer) title() string { return "SQL Server" }

func (sqlServer) port() uint16 { return 1433 }

// open signs in, always over TLS, unchecked as in postgres.open (P5-Q8): every release since 2005 has it, with a
// certificate it made itself if its owner gave it none.
func (sqlServer) open(ctx context.Context, at reach, within limits) (session, error) {
	s := &mssqlSession{within: within}
	if err := s.connect(ctx, at); err != nil {
		return nil, mssqlUnopened(ctx, err)
	}
	if err := s.settle(ctx); err != nil {
		s.close()
		return nil, err
	}
	return s, nil
}

var (
	mssqlInstance = regexp.MustCompile(`^[\pL_#][\pL\pN_#$]{0,15}$`)
	errInstance   = errors.New("not an instance's name")
)

// mssqlNamed is a server as people type it, and as Microsoft's own programs show it: PC, PC\SQLEXPRESS or PC,1433.
func mssqlNamed(typed string) (computer, instance, port string, err error) {
	computer, port, _ = strings.Cut(typed, ",")
	computer, instance, named := strings.Cut(computer, `\`)
	computer, instance = strings.TrimSpace(computer), strings.TrimSpace(instance)
	if named && !mssqlInstance.MatchString(instance) {
		return "", "", "", errInstance
	}
	if computer == "." || strings.EqualFold(computer, "(local)") {
		computer = thisComputer
	}
	if strings.EqualFold(instance, "MSSQLSERVER") || strings.TrimSpace(port) != "" { // the one without a name; found already
		instance = ""
	}
	return computer, instance, port, nil
}

// ---------------------------------------------------------------------------------------------------------- the session

type mssqlSession struct {
	pooled
	within limits
	newer  map[string]bool // what this server's catalogue has of what not all have; nil: not asked yet
}

func (*mssqlSession) words() *dialect { return mssqlWords }

// release has nothing to end: each statement is a transaction of its own.
func (*mssqlSession) release(context.Context) error { return nil }

func (s *mssqlSession) answers(ctx context.Context) error {
	return s.query(ctx, mssqlWords.probe(), func([]value) error { return nil })
}

// mssqlDialer is how the driver reaches the server, and what tells it where an instance is.
type mssqlDialer func(ctx context.Context, network, address string) (net.Conn, error)

// DialContext is mssql.Dialer's.
func (d mssqlDialer) DialContext(ctx context.Context, network, address string) (net.Conn, error) {
	return d(ctx, network, address)
}

// HostName has the driver leave it to this dialer to find a computer by its name (mssql.HostDialer).
func (mssqlDialer) HostName() string { return "" }

var errSentRound = errors.New("the server sends the agent round and round")

// connect signs in. The driver waits for a server's first answers for ever: here they have their time.
func (s *mssqlSession) connect(ctx context.Context, at reach) error {
	const agent = "dcs-bridge"
	secured := everyTLS()
	secured.MaxVersion = tls.VersionTLS12 //nolint:gosec // the last one a server's greeting can carry
	where := at.Instance
	if at.Port != 0 {
		where = strconv.Itoa(int(at.Port))
	}
	connector := mssql.NewConnectorConfig(msdsn.Config{
		Host: at.Computer, Port: uint64(at.Port), Instance: at.Instance, Protocols: []string{"tcp"},
		Database: at.Database, User: at.User, Password: at.Password,
		ServerSPN:  "MSSQLSvc/" + at.Computer + ":" + where, // for a user of Windows, OFFICE\name
		Encryption: msdsn.EncryptionRequired, TLSConfig: secured,
		AppName: agent, Workstation: agent, NoTraceID: true, DisableRetry: true, DialTimeout: dialling,
	})
	signing, cancel := context.WithTimeout(ctx, 2*dialling)
	defer cancel()
	dials, keep := 0, func() bool { return true }
	connector.Dialer = mssqlDialer(func(ctx context.Context, network, address string) (net.Conn, error) {
		if dials++; dials > mssqlDials {
			return nil, errSentRound
		}
		conn, err := lan.Dialer(dialling).DialContext(ctx, network, address)
		if err != nil {
			return nil, err
		}
		keep()
		keep = context.AfterFunc(signing, func() { _ = conn.Close() }) //nolint:errcheck // it is over either way
		return conn, nil
	})
	s.pooled = pooled{pool: sql.OpenDB(connector), said: mssqlSaid, patience: s.within.statement}
	var err error
	s.conn, err = s.pool.Conn(signing)
	keep()
	if err != nil {
		_ = s.pool.Close() //nolint:errcheck // it holds nothing
	}
	return err
}

// settle has the session wait for others' locks no longer than it may, give way where it stands in the way of the owner's
// own programs, and cut a value above the job's limit where it is sure to be above it still: it is left out here.
func (s *mssqlSession) settle(ctx context.Context) error {
	longest := uint64(mssqlLongest)
	if s.within.value > 0 {
		longest = min(2*min(s.within.value, mssqlLongest)+4, mssqlLongest)
	}
	ctx, cancel := s.patient(ctx)
	defer cancel()
	_, err := s.conn.ExecContext(ctx, fmt.Sprintf(
		"SET LOCK_TIMEOUT %d; SET DEADLOCK_PRIORITY LOW; SET TRANSACTION ISOLATION LEVEL READ COMMITTED; SET TEXTSIZE %d; "+
			"BEGIN TRANSACTION", max(1, s.within.lock.Milliseconds()), longest))
	if err != nil {
		return mssqlSaid(ctx, err)
	}
	return nil
}

func (s *mssqlSession) query(ctx context.Context, asked statement, take func([]value) error) error {
	return s.ask(ctx, asked, false, take)
}

// stream is one statement too: SQL Server sends its rows as they are taken in, and keeps no lock on those it sent.
func (s *mssqlSession) stream(ctx context.Context, asked statement, take func([]value) error) error {
	return s.ask(ctx, asked, true, take)
}

func (s *mssqlSession) ask(ctx context.Context, asked statement, slow bool, take func([]value) error) error {
	bound := make([]any, 0, len(asked.values))
	for i, v := range asked.values {
		bound = append(bound, mssqlBound(v, asked.columns[i].base))
	}
	var kept []value
	return scanned(ctx, &s.pooled, asked.text, bound, slow, func(_ []*sql.ColumnType, row []any) error {
		kept = kept[:0]
		for i, raw := range row {
			base := ""
			if i < len(asked.gives) {
				base = asked.gives[i].base
			}
			kept = append(kept, mssqlKept(raw, base))
		}
		return take(kept)
	})
}

// ------------------------------------------------------------------------------------------------------------- errors

// mssqlNumber is an error of SQL Server in the words that hold nothing of what the database holds.
type mssqlNumber int32

func (n mssqlNumber) Error() string {
	return fmt.Sprintf("SQL Server answered with error %d", int32(n))
}

// mssqlUnopened is why there is no session: whatever answers but does not speak as SQL Server does is none.
func mssqlUnopened(ctx context.Context, err error) error {
	var said mssql.Error
	if ctx.Err() != nil || errors.As(err, &said) {
		return mssqlSaid(ctx, err)
	}
	return work.Fail(bridgev1.JobReason_JOB_REASON_UNREACHABLE, err)
}

// mssqlSaid is err as the engine wants it. The driver's own words may hold a value it stumbled over.
func mssqlSaid(ctx context.Context, err error) error {
	var said mssql.Error
	var lost net.Error
	switch {
	case ctx.Err() != nil:
		return context.Cause(ctx)
	case errors.As(err, &said):
		number, reason := mssqlReason(append(said.All, said))
		return work.Fail(reason, mssqlNumber(number))
	case errors.As(err, &lost), errors.Is(err, driver.ErrBadConn), errors.Is(err, io.EOF), errors.Is(err, net.ErrClosed):
		return work.Fail(bridgev1.JobReason_JOB_REASON_UNREACHABLE, errors.New("the connection was lost"))
	default:
		return work.Fail(bridgev1.JobReason_JOB_REASON_SOURCE_ERROR, errGarbled)
	}
}

// mssqlReason is that of the first error that has one: SQL Server says several at a time.
func mssqlReason(all []mssql.Error) (int32, bridgev1.JobReason) {
	for _, one := range all {
		if slices.Contains(mssqlNoDatabase, one.Number) {
			return one.Number, bridgev1.JobReason_JOB_REASON_UNREACHABLE
		}
	}
	for _, one := range all {
		if reason, known := mssqlReasons[one.Number]; known {
			return one.Number, reason
		}
	}
	return all[len(all)-1].Number, bridgev1.JobReason_JOB_REASON_SOURCE_ERROR
}

var mssqlReasons = func() map[int32]bridgev1.JobReason {
	all := map[int32]bridgev1.JobReason{}
	for reason, numbers := range map[bridgev1.JobReason][]int32{
		bridgev1.JobReason_JOB_REASON_UNAUTHORIZED: {
			18450, 18452, 18456, 18470, 18486, 18487, 18488, // a wrong password; an account locked; no user but Windows' own
			229, 230, 262, 297, 300, 371, 916, 17892, // not allowed to
		},
		bridgev1.JobReason_JOB_REASON_TABLE_NOT_FOUND: {207, 208}, // dropped while it was read
		// a lock's wait; a deadlock the agent gave way in; a wait for memory
		bridgev1.JobReason_JOB_REASON_TIMED_OUT: {1205, 1222, 8628, 8645, 8651},
		bridgev1.JobReason_JOB_REASON_UNREACHABLE: {
			911, 10928, 10929, 10936, 17809, // no such database; no room for one more
			596, 6005, 17142, 17187, 18401, // shutting down, starting; ended by its administrator
			921, 922, 924, 927, 942, 945, 952, 976, 978, 983, // a database nobody may use now
		},
	} {
		for _, number := range numbers {
			all[number] = reason
		}
	}
	return all
}()

// ---------------------------------------------------------------------------------------- how a value leaves and goes back

// What the agent reads of each type is what the connector does (dcs_connector_mssql.catalog), and so is how it asks for it
// and binds it: contracts/examples/bridge/mssql_plans.json holds both to be the same.

// mssqlKind is how a type's values are kept.
type mssqlKind int

const (
	mssqlUnread mssqlKind = iota
	mssqlWhole
	mssqlTruth
	mssqlDecimal
	mssqlFloat
	mssqlDay
	mssqlMoment // asked for as text: the driver would make it one of its own, and an old one is not exact
	mssqlText
	mssqlRaw
)

var mssqlKinds = map[string]mssqlKind{
	"tinyint": mssqlWhole, "smallint": mssqlWhole, "int": mssqlWhole, "bigint": mssqlWhole, "bit": mssqlTruth,
	"decimal": mssqlDecimal, "numeric": mssqlDecimal, "money": mssqlDecimal, "smallmoney": mssqlDecimal,
	"float": mssqlFloat, "real": mssqlFloat, "date": mssqlDay,
	"datetime": mssqlMoment, "smalldatetime": mssqlMoment, "datetime2": mssqlMoment, "datetimeoffset": mssqlMoment,
	"char": mssqlText, "varchar": mssqlText, "text": mssqlText, "nchar": mssqlText, "nvarchar": mssqlText, "ntext": mssqlText,
	"xml": mssqlText, "json": mssqlText, "time": mssqlText, "uniqueidentifier": mssqlText, mssqlAny: mssqlText,
	"hierarchyid": mssqlText, "geometry": mssqlText, "geography": mssqlText,
	"binary": mssqlRaw, "varbinary": mssqlRaw, "image": mssqlRaw, mssqlMoved: mssqlRaw,
}

const (
	mssqlAny   = "sql_variant"
	mssqlMoved = "timestamp" // rowversion's older name, and the catalogue's
)

func (k mssqlKind) cursor() bridgev1.CursorKind {
	switch k {
	case mssqlWhole:
		return bridgev1.CursorKind_CURSOR_KIND_INTEGER
	case mssqlDecimal, mssqlFloat:
		return bridgev1.CursorKind_CURSOR_KIND_NUMBER
	case mssqlDay, mssqlMoment:
		return bridgev1.CursorKind_CURSOR_KIND_DATETIME
	case mssqlRaw:
		return bridgev1.CursorKind_CURSOR_KIND_STRING
	default:
		return bridgev1.CursorKind_CURSOR_KIND_UNSPECIFIED
	}
}

// mssqlVariant are the types a sql_variant may be of whose text its server would write another way than a column's of
// their own.
var mssqlVariant = []struct{ kind, as, style string }{
	{"binary", "varbinary(max)", "2"},
	{"varbinary", "varbinary(max)", "2"},
	{"datetime", "datetime", "126"},
	{"smalldatetime", "smalldatetime", "126"},
	{"datetime2", "datetime2", "126"},
	{"datetimeoffset", "datetimeoffset", "126"},
	{"date", "date", "23"},
	{"float", "float", "2"},
	{"real", "float", "2"},
	{"money", "money", "2"},
	{"smallmoney", "money", "2"},
}

func mssqlAsks(of column, written string) string {
	const text = "nvarchar(max)"
	switch of.base {
	case "datetime", "smalldatetime", "datetime2", "datetimeoffset":
		return "CONVERT(varchar(34), " + written + ", 126)"
	case "time":
		return "CONVERT(varchar(16), " + written + ")"
	case "hierarchyid", "geometry", "geography", "json":
		return "CONVERT(" + text + ", " + written + ")"
	case mssqlAny:
		var all strings.Builder
		all.WriteString("CASE SQL_VARIANT_PROPERTY(" + written + ", 'BaseType')")
		for _, one := range mssqlVariant {
			all.WriteString(" WHEN '" + one.kind + "' THEN ")
			if one.as == "varbinary(max)" {
				all.WriteString("N'0x' + ")
			}
			all.WriteString("CONVERT(" + text + ", CONVERT(" + one.as + ", " + written + "), " + one.style + ")")
		}
		all.WriteString(" ELSE CONVERT(" + text + ", " + written + ") END")
		return all.String()
	default:
		return written
	}
}

// mssqlBinds casts a value to its column's own type. A varchar above all: as the driver sends it, it would be compared by
// other rules than the column is ordered by, and pages would leave rows out.
func mssqlBinds(of column, place string) string {
	if of.base == "" {
		return place
	}
	if of.sorted != "" {
		place += " COLLATE " + of.sorted
	}
	as := of.declared
	if of.base == mssqlMoved {
		as = "binary(8)"
	}
	return "CONVERT(" + as + ", " + place + ")"
}

// mssqlUnder asks for the lowest rowversion a transaction still under way holds, or may yet get.
func mssqlUnder(of column) statement {
	if of.base != mssqlMoved {
		return statement{}
	}
	return statement{
		text: "SELECT MIN_ACTIVE_ROWVERSION() AS [MIN_ACTIVE_ROWVERSION_1]", gives: []column{of}, rows: 1,
	}
}

// mssqlKept is a value of that type as DCS keeps it.
func mssqlKept(raw any, base string) value {
	switch v := raw.(type) {
	case nil:
		return nil
	case int64:
		return whole(strconv.FormatInt(v, 10))
	case bool:
		return v
	case float64:
		size := 64
		if base == "real" {
			size = 32
		}
		return float(strconv.FormatFloat(v, 'g', -1, size))
	case time.Time: // a date's
		return v.Format(time.DateOnly)
	case []byte:
		if mssqlKinds[base] == mssqlDecimal {
			return decimal(string(v))
		}
		var name mssql.UniqueIdentifier
		if base == "uniqueidentifier" && name.Scan(v) == nil {
			return name.String()
		}
		return hexed(v)
	case string:
		if base == "time" || mssqlKinds[base] == mssqlMoment {
			return mssqlClock(v)
		}
		return v
	default:
		return fmt.Sprint(v)
	}
}

var mssqlFraction = regexp.MustCompile(`\.\d{1,7}`)

// mssqlClock is a date and time, or a time, without the fraction it does not have, with six digits, and with the seventh only
// where it says something.
func mssqlClock(text string) string {
	return mssqlFraction.ReplaceAllStringFunc(text, func(fraction string) string {
		digits := (fraction + "0000000")[:8]
		switch {
		case digits == ".0000000":
			return ""
		case digits[7] == '0':
			return digits[:7]
		default:
			return digits
		}
	})
}

var (
	mssqlDigits = regexp.MustCompile(`^-?[0-9]+(\.[0-9]+)?$`)
	mssqlSmall  = regexp.MustCompile(`^(-?)([0-9])(?:\.([0-9]+))?E-([0-9]{1,2})$`)
)

// mssqlPlain is a decimal's text in digits alone, as SQL Server reads one: 1.2E-7 is 0.00000012.
func mssqlPlain(text string) string {
	found := mssqlSmall.FindStringSubmatch(text)
	if mssqlDigits.MatchString(text) || found == nil {
		return text
	}
	power, err := strconv.Atoi(found[4])
	if err != nil || power == 0 {
		return text
	}
	return found[1] + "0." + strings.Repeat("0", power-1) + found[2] + found[3]
}

// mssqlBound is a value as it is bound to be compared with a column of that type (mssqlBinds).
func mssqlBound(v value, base string) any {
	text := ""
	switch v := v.(type) {
	case bool:
		return v
	case whole:
		text = string(v)
		if number, err := strconv.ParseInt(text, 10, 64); err == nil {
			return number
		}
	case string:
		text = v
	default:
		return nil
	}
	switch mssqlKinds[base] {
	case mssqlWhole:
		if number, err := strconv.ParseInt(text, 10, 64); err == nil {
			return number
		}
	case mssqlDecimal:
		return mssqlPlain(text)
	case mssqlFloat:
		if number, err := strconv.ParseFloat(text, 64); err == nil {
			return number
		}
	case mssqlMoment:
		return mssqlWhen(text, base)
	case mssqlRaw:
		if digits, is := strings.CutPrefix(text, `\x`); is {
			if raw, err := hex.DecodeString(digits); err == nil {
				return raw
			}
		}
	default:
	}
	return text
}

// mssqlWhen is a moment with no more of a second than the type reads: an older one takes a longer fraction for no date.
func mssqlWhen(text, base string) string {
	most := map[string]int{"smalldatetime": 0, "datetime": 3}
	digits, short := most[base]
	if !short {
		return text
	}
	return mssqlFraction.ReplaceAllStringFunc(text, func(fraction string) string {
		if digits == 0 {
			return ""
		}
		return fraction[:min(len(fraction), 1+digits)]
	})
}

// ------------------------------------------------------------------------------------------------- what a database holds

// The connector's own queries of the catalogue (dcs_connector_mssql.catalog), each about one schema.
const (
	mssqlOwn    = "o.type IN ('U', 'V') AND o.is_ms_shipped = 0"
	mssqlHere   = "o.schema_id = SCHEMA_ID(@p1) AND " + mssqlOwn
	mssqlOne    = " AND o.name = @p2"
	mssqlSpaces = `SELECT s.name AS name FROM sys.schemas AS s WHERE s.name NOT IN ('sys', 'INFORMATION_SCHEMA')
		AND EXISTS (SELECT 1 FROM sys.objects AS o WHERE o.schema_id = s.schema_id AND ` + mssqlOwn + `) ORDER BY s.name`
	mssqlTables = `SELECT o.name AS name, CASE o.type WHEN 'V' THEN 1 ELSE 0 END AS seen,
		(SELECT SUM(p.rows) FROM sys.partitions AS p WHERE p.object_id = o.object_id AND p.index_id IN (0, 1))
		AS estimated FROM sys.objects AS o WHERE ` + mssqlHere
	mssqlKnown = `SELECT c.name FROM sys.all_columns AS c WHERE c.object_id = OBJECT_ID('sys.columns')
		AND c.name IN ('encryption_type', 'graph_type', 'generated_always_type')`
	// The agent's own beside it: SQL Server 2005 has no index of some rows only.
	mssqlOlder   = " OR c.object_id = OBJECT_ID('sys.indexes') AND c.name = '" + mssqlFilter + "'"
	mssqlFilter  = "has_filter"
	mssqlColumns = `SELECT o.name AS name, c.name AS field, CASE WHEN t.name IS NULL OR t.is_user_defined = 1 OR t.name = 'sysname'
		THEN TYPE_NAME(c.system_type_id) ELSE t.name END AS kind,
		CASE WHEN t.is_assembly_type = 1 AND t.is_user_defined = 1 THEN 1 ELSE 0 END AS foreign_,
		c.max_length AS bytes_, c.precision AS digits, c.scale AS scale, c.collation_name AS sorted_by,
		c.is_nullable AS nullable, c.column_id AS place, {newer} FROM sys.columns AS c
		JOIN sys.objects AS o ON o.object_id = c.object_id LEFT JOIN sys.types AS t ON t.user_type_id = c.user_type_id
		WHERE ` + mssqlHere
	mssqlIndexes = `SELECT o.name AS name, i.name AS index_name, i.is_primary_key AS first_,
		CASE WHEN i.is_unique = 1 AND i.has_filter = 0 AND i.is_disabled = 0 THEN 1 ELSE 0 END AS unique_,
		c.name AS field, k.key_ordinal AS place FROM sys.indexes AS i
		JOIN sys.objects AS o ON o.object_id = i.object_id
		JOIN sys.index_columns AS k ON k.object_id = i.object_id AND k.index_id = i.index_id AND k.key_ordinal > 0
		JOIN sys.columns AS c ON c.object_id = k.object_id AND c.column_id = k.column_id
		WHERE i.type IN (1, 2, 7) AND i.is_hypothetical = 0 AND ` + mssqlHere
	mssqlLinks = `SELECT o.name AS name, f.name AS link_name, c.name AS field,
		CASE OBJECT_SCHEMA_NAME(f.referenced_object_id) WHEN SCHEMA_NAME(o.schema_id) THEN NULL
		ELSE OBJECT_SCHEMA_NAME(f.referenced_object_id) END AS other_schema,
		OBJECT_NAME(f.referenced_object_id) AS other_table,
		COL_NAME(f.referenced_object_id, k.referenced_column_id) AS other_field, k.constraint_column_id AS place
		FROM sys.foreign_keys AS f JOIN sys.objects AS o ON o.object_id = f.parent_object_id
		JOIN sys.foreign_key_columns AS k ON k.constraint_object_id = f.object_id
		JOIN sys.columns AS c ON c.object_id = k.parent_object_id AND c.column_id = k.parent_column_id
		WHERE COL_NAME(f.referenced_object_id, k.referenced_column_id) IS NOT NULL AND ` + mssqlHere
)

// mssqlNewer is what newer servers say of a column, and what it is called here: that only its owner's own programs can
// decrypt it, that a graph keeps it for itself, that the server writes it.
var mssqlNewer = [][2]string{{"encryption_type", "secret"}, {"graph_type", "own"}, {"generated_always_type", "made"}}

// catalogue are the rows of a query about a schema, or about its table of that name.
func (s *mssqlSession) catalogue(ctx context.Context, text string, about ...string) (rows []catalogued, err error) {
	var bound []any
	for _, one := range about {
		if one != "" {
			bound = append(bound, one)
		}
	}
	if len(bound) == 2 {
		text += mssqlOne
	}
	err = scanned(ctx, &s.pooled, text, bound, false, func(_ []*sql.ColumnType, row []any) error {
		words := make(catalogued, len(row))
		for i, raw := range row {
			switch v := raw.(type) {
			case nil:
			case bool:
				if words[i] = "0"; v {
					words[i] = "1"
				}
			default:
				words[i] = fmt.Sprint(v)
			}
		}
		if len(bound) < 2 || words[0] == about[1] { // some servers find Orders for orders
			rows = append(rows, words)
		}
		return nil
	})
	return rows, err
}

// tables are the tables and views of the database, a schema's after another's.
func (s *mssqlSession) tables(ctx context.Context, most int) (all []*table, more int, err error) {
	spaces, err := s.catalogue(ctx, mssqlSpaces)
	if err != nil {
		return nil, 0, err
	}
	for _, space := range spaces {
		found, err := s.find(ctx, space[0], "")
		if err != nil {
			return nil, 0, err
		}
		all = append(all, found...)
	}
	more = max(0, len(all)-most)
	return all[:len(all)-more], more, nil
}

func (s *mssqlSession) table(ctx context.Context, at place) (*table, error) {
	if at.namespace == "" || at.name == "" {
		return nil, nil
	}
	found, err := s.find(ctx, at.namespace, at.name)
	if err != nil || len(found) == 0 {
		return nil, err
	}
	return found[0], nil
}

// columnsOf asks for a schema's columns, and of each what this server can say.
func (s *mssqlSession) columnsOf(ctx context.Context, space, name string) ([]catalogued, error) {
	if s.newer == nil {
		known, err := s.catalogue(ctx, mssqlKnown+mssqlOlder)
		if err != nil {
			return nil, err
		}
		s.newer = map[string]bool{}
		for _, row := range known {
			s.newer[row[0]] = true
		}
	}
	var newer []string
	for _, one := range mssqlNewer {
		if s.newer[one[0]] {
			newer = append(newer, "c."+one[0]+" AS "+one[1])
		} else {
			newer = append(newer, "NULL AS "+one[1])
		}
	}
	return s.catalogue(ctx, strings.Replace(mssqlColumns, "{newer}", strings.Join(newer, ", "), 1), space, name)
}

// find describes a schema's tables, or the one of that name.
func (s *mssqlSession) find(ctx context.Context, space, name string) ([]*table, error) {
	tables, err := s.catalogue(ctx, mssqlTables, space, name)
	if err != nil {
		return nil, err
	}
	by := map[string]*table{}
	for _, row := range tables {
		t := &table{place: place{space, row[0]}, view: row[1] == "1"}
		if rows, err := strconv.ParseUint(row[2], 10, 64); err == nil {
			t.rows = &rows
		}
		by[row[0]] = t
	}
	columns, err := s.columnsOf(ctx, space, name)
	if err != nil {
		return nil, err
	}
	for _, row := range inPlace(columns, 9) {
		if of := mssqlColumn(row); by[row[0]] != nil && of != nil {
			by[row[0]].columns = append(by[row[0]].columns, *of)
		}
	}
	asked := mssqlIndexes
	if !s.newer[mssqlFilter] {
		asked = strings.Replace(asked, "i."+mssqlFilter+" = 0 AND ", "", 1)
	}
	indexes, err := s.catalogue(ctx, asked, space, name)
	if err != nil {
		return nil, err
	}
	for _, index := range grouped(inPlace(indexes, 5), by) {
		of := by[index.of]
		of.index(index.first)
		switch vague := func(name string) bool { c, _ := of.column(name); return c.base == mssqlAny }; {
		case !index.apart || index.is[1] != "1" || slices.ContainsFunc(index.names, vague):
		case index.is[0] == "1":
			of.primary = index.names
		default:
			of.keys = append(of.keys, index.names)
		}
	}
	links, err := s.catalogue(ctx, mssqlLinks, space, name)
	if err != nil {
		return nil, err
	}
	referring(inPlace(links, 6), by)
	return described(by), nil
}

var mssqlCollation = regexp.MustCompile(`^[A-Za-z0-9_]+$`)

// mssqlColumn is a column from its row of mssqlColumns; nil: one whose values DCS does not read.
func mssqlColumn(row catalogued) *column {
	base, bytes, digits, scale := strings.ToLower(row[2]), row[4], row[5], row[6]
	kind := mssqlKinds[base]
	if kind == mssqlUnread || row[3] == "1" || row[10] != "" || row[11] != "" {
		return nil
	}
	is := &column{
		name: row[1], base: base, declared: base, nullable: row[8] == "1", cursor: kind.cursor(),
		moved: base == mssqlMoved || row[12] == "1", // a temporal table's: when the transaction that wrote the row began
	}
	sized := func(each int) {
		size, _ := strconv.Atoi(bytes) //nolint:errcheck // a number the server gives
		if is.declared += "(max)"; size >= 0 {
			is.declared = base + "(" + strconv.Itoa(size/each) + ")"
		}
	}
	switch base {
	case "char", "varchar", "binary", "varbinary":
		sized(1)
	case "nchar", "nvarchar":
		sized(2)
	case "decimal", "numeric":
		is.declared += "(" + digits + "," + scale + ")"
	case "datetime2", "datetimeoffset", "time":
		is.declared += "(" + scale + ")"
	case mssqlMoved:
		is.declared = "rowversion"
	}
	if (base == "char" || base == "varchar") && mssqlCollation.MatchString(row[7]) {
		is.sorted = row[7]
	}
	return is
}
