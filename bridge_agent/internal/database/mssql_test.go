// Some old servers show a certificate with a negative number: the program reads those (ADR-0188), and so do its tests.
//go:debug x509negativeserial=1

package database

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/rsa"
	"crypto/tls"
	"crypto/x509"
	"database/sql/driver"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/big"
	"net"
	"os"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	mssql "github.com/microsoft/go-mssqldb"

	"dcs-pis.app/bridge/agent/internal/settings"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const mssqlPlans = "../../../contracts/examples/bridge/mssql_plans.json"

// How each type's values are asked for and compared, and what is asked of the catalogue, is as DCS's own connector has it:
// the fixture is made of that one's (connectors/mssql/tests/test_mssql_plans.py).
func TestMSSQLAsksAsTheConnectorDoes(t *testing.T) {
	text, err := os.ReadFile(mssqlPlans)
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Newer     map[string]string
		Catalogue map[string]string
		Kinds     map[string]struct{ Declared, Collation, Whole, Highest, After, Since, Bound string }
	}
	if err := json.Unmarshal(text, &fixture); err != nil {
		t.Fatal(err)
	}
	plain := func(is statement) string { return places.ReplaceAllString(is.text, "?") }
	for base, want := range fixture.Kinds {
		of := &table{place: place{name: "T"}, columns: []column{
			{name: "C", base: base, declared: want.Declared, sorted: want.Collation}, {name: "K", base: "int", declared: "int"},
		}}
		d, under := mssqlWords, mssqlUnder(of.columns[0])
		among := changes{since: "x"}
		if under.text != "" {
			among.below = "y"
		}
		highest, since := d.highest(of, "C", among.below), d.page(of, []string{"C", "K"}, among, []value{"x", whole("1")}, 10)
		for what, pair := range map[string][2]string{
			"whole": {plain(d.all(of, 10)), want.Whole}, "highest": {plain(highest), want.Highest},
			"after": {plain(d.page(of, []string{"C"}, changes{}, []value{"x"}, 10)), want.After},
			"since": {plain(since), want.Since}, "bound": {under.text, want.Bound},
		} {
			if pair[0] != pair[1] {
				t.Errorf("%s of a %s:\n%s\nnot\n%s", what, base, pair[0], pair[1])
			}
		}
		for _, is := range []statement{highest, since} {
			if len(is.columns) != len(is.values) || strings.Count(plain(is), "?") != len(is.values) {
				t.Errorf("%s: %d values, of %d columns: %s", base, len(is.values), len(is.columns), is.text)
			}
		}
	}
	if len(fixture.Kinds) != len(mssqlKinds) {
		t.Errorf("%d types were compared, and the agent reads %d", len(fixture.Kinds), len(mssqlKinds))
	}
	newer := map[string]string{}
	for _, one := range mssqlNewer {
		newer[one[0]] = one[1]
	}
	if !reflect.DeepEqual(newer, fixture.Newer) {
		t.Errorf("newer servers are asked for %v, not %v", newer, fixture.Newer)
	}
	tight := func(text string) string {
		return strings.NewReplacer("( ", "(", " )", ")").Replace(strings.Join(strings.Fields(text), " "))
	}
	own := map[string]string{
		"spaces": mssqlSpaces, "tables": mssqlTables, "known": mssqlKnown, "columns": mssqlColumns, "indexes": mssqlIndexes,
		"links": mssqlLinks, "one": mssqlOne,
	}
	for name, text := range own {
		want := strings.NewReplacer(":space", "@p1", ":name", "@p2").Replace(fixture.Catalogue[name])
		if got, want := tight(text), tight(want); got != want {
			t.Errorf("%s:\n%s\nnot\n%s", name, got, want)
		}
	}
	if len(own) != len(fixture.Catalogue) {
		t.Errorf("%d queries of the catalogue were compared", len(own))
	}
}

func TestMSSQLKeepsItsValues(t *testing.T) {
	for _, one := range []struct {
		base string
		raw  any
		want string
	}{
		{"bigint", int64(-7), "-7"},
		{"bit", true, "true"},
		{"money", []byte("1234.5600"), `"1234.5600"`},
		{"decimal", []byte("0.0000001"), `"1E-7"`},
		{"decimal", []byte("-0.0500"), `"-0.0500"`},
		{"float", 1e300, `"1e+300"`},
		{"float", 100.0, `"100.0"`},
		{"real", float64(float32(0.1)), `"0.1"`},
		{"date", time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC), `"2026-03-02"`},
		{"date", time.Date(1, 1, 1, 0, 0, 0, 0, time.UTC), `"0001-01-01"`},
		{"datetime", "2026-03-02T09:30:00.123", `"2026-03-02T09:30:00.123000"`},
		{"datetime", "2026-03-02T09:30:00", `"2026-03-02T09:30:00"`},
		{"datetime2", "2026-03-02T09:30:00.1200000", `"2026-03-02T09:30:00.120000"`},
		{"datetime2", "2026-03-02T09:30:00.1234567", `"2026-03-02T09:30:00.1234567"`},
		{"datetimeoffset", "2026-03-02T09:30:00.0000000+05:30", `"2026-03-02T09:30:00+05:30"`},
		{"time", "09:30:00.0000001", `"09:30:00.0000001"`},
		{"time", "09:30:00.0000000", `"09:30:00"`},
		{"nvarchar", "मुंबई 1.50 ", `"मुंबई 1.50 "`},
		{"sql_variant", "2026-03-02T09:30:00.1200000", `"2026-03-02T09:30:00.1200000"`}, // as its server wrote it
		{"uniqueidentifier", []byte("\xff\x19\x96\x6f\x86\x8b\x11\xd0\xb4\x2d\x00\xc0\x4f\xc9\x64\xff"), `"6F9619FF-8B86-D011-B42D-00C04FC964FF"`},
		{"binary", []byte{0, 255}, `"\\x00ff"`},
		{"timestamp", []byte{0, 0, 0, 0, 0, 0, 7, 209}, `"\\x00000000000007d1"`},
		{"varbinary", []byte{}, `"\\x"`},
		{"nvarchar", nil, "null"},
	} {
		var into bytes.Buffer
		write(&into, mssqlKept(one.raw, one.base))
		if into.String() != one.want {
			t.Errorf("a %s %v is kept as %s, not %s", one.base, one.raw, into.String(), one.want)
		}
	}
}

func TestMSSQLBindsWhatItKept(t *testing.T) {
	const moment = "2026-03-02T09:30:00.1234567"
	for _, one := range []struct {
		base string
		is   value
		want any
	}{
		{"int", whole("41"), int64(41)},
		{"bigint", "41", int64(41)},
		{"bit", true, true},
		{"money", "1234.5600", "1234.5600"},
		{"decimal", "1.2E-7", "0.00000012"},
		{"decimal", "-1E-38", "-0." + strings.Repeat("0", 37) + "1"},
		{"decimal", "a word", "a word"}, // the server says what it thinks of it
		{"decimal", whole("99999999999999999999999999999999999999"), "99999999999999999999999999999999999999"},
		{"float", "1e+300", 1e300},
		{"real", "0.1", 0.1},
		{"date", "2026-03-02", "2026-03-02"},
		{"datetime", "2026-03-02T09:30:00.123000", "2026-03-02T09:30:00.123"},
		{"smalldatetime", "2026-03-02T09:30:00.500000", "2026-03-02T09:30:00"},
		{"datetime2", moment, moment},
		{"datetimeoffset", moment + "+05:30", moment + "+05:30"},
		{"timestamp", `\x00000000000007d1`, []byte{0, 0, 0, 0, 0, 0, 7, 209}},
		{"binary", `\xzz`, `\xzz`},
		{"nvarchar", `\x00ff`, `\x00ff`},
		{"varchar", nil, nil},
	} {
		if got := mssqlBound(one.is, one.base); !reflect.DeepEqual(got, one.want) {
			t.Errorf("%v of a %s is bound as %v, not %v", one.is, one.base, got, one.want)
		}
	}
}

func TestMSSQLNamesAServer(t *testing.T) {
	for typed, want := range map[string][3]string{
		"PC": {"PC", "", ""}, `PC\SQLEXPRESS`: {"PC", "SQLEXPRESS", ""}, ` PC \ MARG$1 `: {"PC", "MARG$1", ""},
		"PC,1433": {"PC", "", "1433"}, `PC\SQLEXPRESS,1434`: {"PC", "", "1434"}, `.\TALLY`: {thisComputer, "TALLY", ""},
		"(LOCAL)": {thisComputer, "", ""}, `PC\mssqlserver`: {"PC", "", ""}, "": {"", "", ""},
	} {
		computer, instance, port, err := mssqlNamed(typed)
		if got := [3]string{computer, instance, port}; err != nil || got != want {
			t.Errorf("%s is %q (%v), not %q", typed, got, err, want)
		}
	}
	it, kind := New(), strconv.Itoa(int(bridgev1.DatabaseEngine_DATABASE_ENGINE_MSSQL))
	for _, one := range []struct {
		computer, port, want string
		at                   reach
	}{
		{"", "", "SQL Server “shop” on localhost:1433, as dcs", reach{Computer: "localhost", Port: 1433}},
		{`.\SQLEXPRESS`, "", `SQL Server “shop” on localhost\SQLEXPRESS, as dcs`, reach{Computer: "localhost", Instance: "SQLEXPRESS"}},
		{`PC\SQLEXPRESS`, "1444", "SQL Server “shop” on PC:1444, as dcs", reach{Computer: "PC", Port: 1444}},
		{`PC,1445`, "", "SQL Server “shop” on PC:1445, as dcs", reach{Computer: "PC", Port: 1445}},
	} {
		of, err := it.Offer(typed(map[string]string{"engine": kind, "computer": one.computer, "port": one.port}))
		if err != nil || it.Place(of) != one.want {
			t.Errorf("%s: %s, %v", one.computer, it.Place(of), err)
			continue
		}
		at, err := reachOf(of)
		if one.at.Database, one.at.User, one.at.Password = "shop", "dcs", " secret "; err != nil || at != one.at {
			t.Errorf("%s: %+v, %v", one.computer, at, err)
		}
	}
	for _, wrong := range []map[string]string{
		{"computer": `PC\`}, {"computer": `PC\SQL;EXPRESS`}, {"computer": `PC\a name much too long`}, {"computer": `PC\1ST`},
		{"computer": "PC,none"}, {"computer": `203.0.113.9\SQLEXPRESS`}, {"schema": "dbo"},
	} {
		wrong["engine"] = kind
		var words *settings.Invalid
		if _, err := it.Offer(typed(wrong)); !errors.As(err, &words) {
			t.Errorf("%v: %v", wrong, err)
		}
	}
	// a backslash names nothing of another database's
	if _, err := it.Offer(typed(map[string]string{"computer": `PC\SQLEXPRESS`})); err == nil {
		t.Error("a PostgreSQL has no instances")
	}
}

// saidOf is a row of mssqlColumns: the table's name and the column's, its type, then what is not usual about it.
func saidOf(kind string, more map[int]string) catalogued {
	row := catalogued{"T", "C", kind, "0", "4", "10", "0", "", "0", "1", "", "", "0"}
	for at, word := range more {
		row[at] = word
	}
	return row
}

func TestMSSQLColumns(t *testing.T) {
	const integer, day = bridgev1.CursorKind_CURSOR_KIND_INTEGER, bridgev1.CursorKind_CURSOR_KIND_DATETIME
	for _, one := range []struct {
		kind string
		more map[int]string
		want column
	}{
		{"int", nil, column{declared: "int", cursor: integer}},
		{"INT", map[int]string{8: "1"}, column{declared: "int", nullable: true, cursor: integer}},
		{"nvarchar", map[int]string{4: "80", 7: "Latin1_General_CI_AS"}, column{declared: "nvarchar(40)"}},
		{"nvarchar", map[int]string{4: "-1"}, column{declared: "nvarchar(max)"}},
		{"varchar", map[int]string{4: "8", 7: "Latin1_General_CI_AS"}, column{declared: "varchar(8)", sorted: "Latin1_General_CI_AS"}},
		{"char", map[int]string{4: "8", 7: "x; DROP TABLE t"}, column{declared: "char(8)"}},
		{"decimal", map[int]string{5: "14", 6: "2"}, column{declared: "decimal(14,2)", cursor: bridgev1.CursorKind_CURSOR_KIND_NUMBER}},
		{"datetime2", map[int]string{6: "7"}, column{declared: "datetime2(7)", cursor: day}},
		{"datetime2", map[int]string{6: "7", 12: "1"}, column{declared: "datetime2(7)", cursor: day, moved: true}},
		{"timestamp", nil, column{declared: "rowversion", cursor: bridgev1.CursorKind_CURSOR_KIND_STRING, moved: true}},
	} {
		is := mssqlColumn(saidOf(one.kind, one.more))
		one.want.name, one.want.base = "C", strings.ToLower(one.kind)
		if is == nil || !reflect.DeepEqual(*is, one.want) {
			t.Errorf("%s %v is %+v, not %+v", one.kind, one.more, is, one.want)
		}
	}
	for what, row := range map[string]catalogued{
		"one its owner's programs alone can decrypt": saidOf("varbinary", map[int]string{10: "1"}),
		"one a graph keeps for itself":               saidOf("bigint", map[int]string{11: "1"}),
		"one of a program's own type":                saidOf("geometry", map[int]string{3: "1"}),
		"one of a type nobody knew yet":              saidOf("vector", nil),
		"one of a type without a name":               saidOf("", nil),
	} {
		if is := mssqlColumn(row); is != nil {
			t.Errorf("%s: %+v", what, is)
		}
	}
}

func TestMSSQLSaysWhy(t *testing.T) {
	const words = "their words"
	over, cancel := context.WithCancelCause(t.Context())
	cancel(errLong)
	one := func(number int32, before ...int32) error {
		said := mssql.Error{Number: number, Message: words}
		for _, first := range before {
			said.All = append(said.All, mssql.Error{Number: first, Message: words})
		}
		return fmt.Errorf("while reading: %w", said)
	}
	for _, about := range []struct {
		err  error
		want bridgev1.JobReason
		says string
	}{
		{one(18456), bridgev1.JobReason_JOB_REASON_UNAUTHORIZED, "18456"},
		{one(18456, 4060), bridgev1.JobReason_JOB_REASON_UNREACHABLE, "4060"}, // the password was right
		{one(4063), bridgev1.JobReason_JOB_REASON_UNREACHABLE, "4063"},        // signed in to another database
		{one(3621, 229), bridgev1.JobReason_JOB_REASON_UNAUTHORIZED, "229"},   // "the statement has been terminated"
		{one(1222), bridgev1.JobReason_JOB_REASON_TIMED_OUT, "1222"},
		{one(1205), bridgev1.JobReason_JOB_REASON_TIMED_OUT, "1205"},
		{one(208), bridgev1.JobReason_JOB_REASON_TABLE_NOT_FOUND, "208"},
		{one(8134), bridgev1.JobReason_JOB_REASON_SOURCE_ERROR, "8134"},
		{errors.New(words), bridgev1.JobReason_JOB_REASON_SOURCE_ERROR, ""},
		{mssql.StreamError{InnerError: errors.New(words)}, bridgev1.JobReason_JOB_REASON_SOURCE_ERROR, ""},
		{driver.ErrBadConn, bridgev1.JobReason_JOB_REASON_UNREACHABLE, ""},
		{fmt.Errorf("%s: %w", words, io.EOF), bridgev1.JobReason_JOB_REASON_UNREACHABLE, ""},
		{&net.OpError{Op: "read", Err: errors.New(words)}, bridgev1.JobReason_JOB_REASON_UNREACHABLE, ""},
	} {
		err := mssqlSaid(t.Context(), about.err)
		if reasonOf(err) != about.want || strings.Contains(err.Error(), words) || !strings.Contains(err.Error(), about.says) {
			t.Errorf("%v is %v", about.err, err)
		}
		if err := mssqlSaid(over, about.err); !errors.Is(err, errLong) {
			t.Errorf("a job that is over ends with %v", err)
		}
	}
}

func TestMSSQLThatIsNotThere(t *testing.T) {
	at, _ := stands(t, false, "HTTP/1.1 400 Bad Request\r\n\r\n")
	hangs, _ := stands(t, false, "")
	nobody, instance := at, at
	nobody.Port = 1 // nobody's
	// Whoever knows where a computer's instances are does not answer here.
	instance.Port, instance.Instance = 0, "SQLEXPRESS"
	for name, at := range map[string]reach{
		"another program": at, "one that hangs up": hangs, "nobody": nobody, "an instance nobody knows": instance,
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			_, err := sqlServer{}.open(t.Context(), at, limits{statement: time.Second})
			if reasonOf(err) != bridgev1.JobReason_JOB_REASON_UNREACHABLE {
				t.Errorf("%v", err)
			}
		})
	}
}

// A server that says nothing is not waited for once the job is over.
func TestMSSQLThatSaysNothing(t *testing.T) {
	at, _ := stands(t, true, "")
	ctx, cancel := context.WithTimeoutCause(t.Context(), 100*time.Millisecond, errLong)
	defer cancel()
	began := time.Now()
	if _, err := (sqlServer{}).open(ctx, at, limits{statement: time.Minute}); !errors.Is(err, errLong) {
		t.Errorf("%v", err)
	}
	if long := time.Since(began); long > 3*time.Second {
		t.Errorf("it took %s", long)
	}
}

// The password is not sent to a server that would read it unencrypted, or to one that stands in for it and says so.
func TestMSSQLIsNeverToldThePasswordInTheClear(t *testing.T) {
	const off, unsupported = 0, 2
	for _, encryption := range []byte{off, unsupported} {
		listener, err := new(net.ListenConfig).Listen(t.Context(), "tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		defer listener.Close() //nolint:errcheck // a test's
		heard := make(chan []byte, 1)
		go func() {
			var after []byte
			defer func() { heard <- after }()
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			defer conn.Close() //nolint:errcheck // a test's
			if _, err := conn.Read(make([]byte, 4096)); err != nil {
				return
			}
			options := []byte{0, 0, 11, 0, 6, 1, 0, 17, 0, 1, 0xff, 16, 0, 3, 0xe8, 0, 0, encryption}
			said := append([]byte{4, 1, 0, byte(8 + len(options)), 0, 0, 1, 0}, options...) //nolint:gosec // short
			if _, err := conn.Write(said); err != nil {
				return
			}
			after, _ = io.ReadAll(conn) //nolint:errcheck // what there was
		}()
		at := reach{Computer: "127.0.0.1", Database: "shop", User: "dcs", Password: "x"}
		at.Port = uint16(listener.Addr().(*net.TCPAddr).Port) //nolint:gosec,forcetypeassert,errcheck // a port
		_, err = sqlServer{}.open(t.Context(), at, limits{statement: time.Second})
		if reasonOf(err) != bridgev1.JobReason_JOB_REASON_UNREACHABLE || !strings.Contains(err.Error(), "encryption") {
			t.Errorf("%v", err)
		}
		if after := <-heard; len(after) > 0 {
			t.Errorf("it was told %d bytes more", len(after))
		}
	}
}

// A server that was given no certificate makes its own, and old ones gave theirs negative numbers.
func TestMSSQLOfAnOldServerHasAnOddCertificate(t *testing.T) {
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	about := &x509.Certificate{SerialNumber: big.NewInt(0x5a5a5a5a), NotAfter: time.Now().Add(time.Hour)}
	made, err := x509.CreateCertificate(rand.Reader, about, about, key.Public(), key)
	if err != nil {
		t.Fatal(err)
	}
	made = bytes.Replace(made, []byte{0x5a, 0x5a, 0x5a, 0x5a}, []byte{0xda, 0x5a, 0x5a, 0x5a}, 1) // nobody here checks who signed it
	if is, err := x509.ParseCertificate(made); err != nil || is.SerialNumber.Sign() >= 0 {
		t.Fatalf("it is not an odd one: %v", err)
	}
	ours, theirs := net.Pipe()
	defer ours.Close() //nolint:errcheck // a test's
	go func() {
		defer theirs.Close()                //nolint:errcheck // a test's
		_ = tls.Server(theirs, &tls.Config{ //nolint:gosec,errcheck // as old as they are; the other end says what is wrong
			Certificates: []tls.Certificate{{Certificate: [][]byte{made}, PrivateKey: key}},
			MinVersion:   tls.VersionTLS10, MaxVersion: tls.VersionTLS10, CipherSuites: []uint16{tls.TLS_RSA_WITH_3DES_EDE_CBC_SHA},
		}).HandshakeContext(t.Context())
	}()
	if err := tls.Client(ours, everyTLS()).HandshakeContext(t.Context()); err != nil {
		t.Errorf("%v", err)
	}
}

// versions is a stand-in whose table is read by its rows' versions, as SQL Server's are.
type versions struct {
	desk

	under []value // what each question of what is under way gets
	known []statement
}

func (*versions) words() *dialect { return mssqlWords }

func (v *versions) query(ctx context.Context, asked statement, take func([]value) error) error {
	v.known = append(v.known, asked)
	switch {
	case strings.Contains(asked.text, "MIN_ACTIVE"):
		one := v.under[0]
		if len(v.under) > 1 {
			v.under = v.under[1:]
		}
		return take([]value{one})
	case strings.Contains(asked.text, "max("):
		return take([]value{`\x0000000000000007`})
	default:
		return nil
	}
}

type byVersion struct {
	engineOf

	is *versions
}

func (b byVersion) open(context.Context, reach, limits) (session, error) { return b.is, nil }

// A transaction still under way has rows of lower versions than some that are done: those above it wait for the next read.
func TestMSSQLReadsNoVersionThatOthersMayStillPass(t *testing.T) {
	o := &office{of: &table{
		place: place{"dbo", "orders"}, primary: []string{"id"}, columns: []column{
			{name: "id", base: "int", declared: "int", cursor: bridgev1.CursorKind_CURSOR_KIND_INTEGER},
			{name: "version", base: mssqlMoved, declared: "rowversion", cursor: bridgev1.CursorKind_CURSOR_KIND_STRING},
		},
	}}
	read := func(under []value, cursor string, since *bridgev1.Value) (*bridgev1.TableRead, []statement, error) {
		is := &versions{desk: desk{o}, under: under}
		it := &Database{engines: []engine{byVersion{engineOf{o}, is}}}
		spec := job(func(s *bridgev1.ReadTable) { s.Table.Namespace, s.Cursor, s.Since = "dbo", cursor, since })
		end, err := it.Do(t.Context(), settings.Resource{Engine: o.kind(), Reach: json.RawMessage(`{}`)},
			&bridgev1.Job{Spec: &bridgev1.Job_ReadTable{ReadTable: spec}}, &kept{})
		return end.GetTableRead(), is.known, err
	}
	const under = `\x0000000000000008`
	done, asked, err := read([]value{under}, "version", nil)
	if err != nil || done.GetHighWater().GetText() != `\x0000000000000007` || len(asked) != 3 {
		t.Fatalf("%v, %v: %v", done, asked, err)
	}
	if !strings.Contains(asked[0].text, "MIN_ACTIVE_ROWVERSION()") || !slices.Equal(asked[1].values, []value{under}) {
		t.Errorf("the highest is asked for by %v", asked[:2])
	}
	_, asked, err = read([]value{under}, "version", &bridgev1.Value{Kind: &bridgev1.Value_Text{Text: `\x0000000000000003`}})
	if err != nil || len(asked) != 2 || !strings.Contains(asked[1].text, "[version] < CONVERT(binary(8), @p") ||
		!slices.Contains(asked[1].values, value(under)) {
		t.Errorf("changes are asked for by %v: %v", asked, err)
	}
	if _, asked, err = read([]value{under}, "id", nil); err != nil || len(asked) != 2 {
		t.Errorf("a number others cannot pass is asked for by %v: %v", asked, err)
	}
	if _, _, err = read([]value{nil}, "version", nil); reasonOf(err) != bridgev1.JobReason_JOB_REASON_SOURCE_ERROR {
		t.Errorf("a server that does not say what is under way: %v", err)
	}
}
