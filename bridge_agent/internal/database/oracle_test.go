package database

import (
	"bytes"
	"context"
	"database/sql/driver"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net"
	"os"
	"reflect"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	go_ora "github.com/sijms/go-ora/v2"
	"github.com/sijms/go-ora/v2/network"

	"dcs-pis.app/bridge/agent/internal/lan"
	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const oraclePlans = "../../../contracts/examples/bridge/oracle_plans.json"

// How each type's values are asked for, and how they go back, is as DCS's own connector has it: the fixture is made of
// that one's (connectors/oracle/tests/test_oracle_plans.py).
func TestOracleAsksAsTheConnectorDoes(t *testing.T) {
	text, err := os.ReadFile(oraclePlans)
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Largest   uint64
		Catalogue map[string]string
		Kinds     map[string]struct{ Whole, Highest, After, Old string }
	}
	if err := json.Unmarshal(text, &fixture); err != nil {
		t.Fatal(err)
	}
	plain := func(is statement) string { return places.ReplaceAllString(is.text, "?") }
	for base, want := range fixture.Kinds {
		of := &table{place: place{name: "T"}, columns: []column{{name: "C", base: base}}}
		d, old := oracleWords(fixture.Largest, false), oracleWords(fixture.Largest, true)
		for what, pair := range map[string][2]string{
			"whole": {plain(d.all(of, 10)), want.Whole}, "highest": {plain(d.highest(of, "C", nil)), want.Highest},
			"after": {plain(d.page(of, []string{"C"}, changes{}, []value{"x"}, 10)), want.After},
			"old":   {plain(old.page(of, []string{"C"}, changes{}, []value{"x"}, 10)), want.Old},
		} {
			if pair[0] != pair[1] {
				t.Errorf("%s of a %s:\n%s\nnot\n%s", what, base, pair[0], pair[1])
			}
		}
	}
	if len(fixture.Kinds) < 25 {
		t.Errorf("%d types were compared", len(fixture.Kinds))
	}
	own := map[string]string{
		"tables": oracleTables, "columns": oracleColumns, "keys": oracleKeys, "indexes": oracleIndexes, "links": oracleLinks,
	}
	tight := func(text string) string {
		return strings.NewReplacer("( ", "(", " )", ")").Replace(strings.Join(strings.Fields(text), " "))
	}
	for name, text := range own {
		if got, want := tight(text), tight(fixture.Catalogue[name]); got != want {
			t.Errorf("%s:\n%s\nnot\n%s", name, got, want)
		}
	}
}

func TestOracleKeepsItsValues(t *testing.T) {
	left := hexed([]byte(oracleTooLarge))
	for _, one := range []struct {
		base string
		raw  driver.Value
		want string
	}{
		{"whole number", "99999999999999999999999999999999999999", "99999999999999999999999999999999999999"},
		{"whole number", "-7", "-7"},
		{"number", "12.3", `"12.3"`},
		{"number", "0.0000001", `"1E-7"`},
		{"binary_float", float32(0.1), `"0.1"`},
		{"binary_float", float32(math.Inf(-1)), `"-Infinity"`},
		{"binary_double", 1e300, `"1e+300"`},
		{"binary_double", math.NaN(), `"NaN"`},
		{"date", " 2026-03-02T09:30:00", `"2026-03-02T09:30:00"`},
		{"date", "-0044-03-15T00:00:00", `"-0044-03-15T00:00:00"`},
		{"timestamp", " 2026-03-02T09:30:00.000000000", `"2026-03-02T09:30:00"`},
		{"timestamp", " 2026-03-02T09:30:00.120000000", `"2026-03-02T09:30:00.120000"`},
		{"timestamp", " 2026-03-02T09:30:00.123456789", `"2026-03-02T09:30:00.123456789"`},
		{"timestamp with time zone", " 2026-03-02T09:30:00.250000000+05:30", `"2026-03-02T09:30:00.250000+05:30"`},
		{"timestamp with local time zone", " 2026-03-02T04:00:00.000000000", `"2026-03-02T04:00:00+00:00"`},
		{"interval day to second", "+000100000 04:05:06.123456789", `"P100000DT4H5M6.123456789S"`},
		{"interval day to second", "-01 00:00:30.000000", `"-P1DT30S"`},
		{"interval day to second", "+00 00:00:00.500000", `"PT0.5S"`},
		{"interval day to second", "+00 00:00:00.000000", `"PT0S"`},
		{"interval year to month", "-01-02", `"-P1Y2M"`},
		{"interval year to month", "+00-00", `"P0M"`},
		{"interval year to month", "of their own", `"of their own"`},
		{"varchar2", "ab  ", `"ab  "`},
		{"raw", []byte{0, 255}, `"\\x00ff"`},
		{"boolean", "1", "true"},
		{"boolean", "0", "false"},
		{"boolean", true, "true"},
		{"json", `{"a": 1.50}`, `"{\"a\":1.50}"`},
		{"json", "12", "12"},
		{"json", oracleTooLarge, "tooLarge"},
		{"clob", oracleTooLarge, "tooLarge"},
		{"nclob", oracleTooLarge, "tooLarge"},
		{"blob", []byte(oracleTooLarge), "tooLarge"},
		{"varchar2", oracleTooLarge, `"` + oracleTooLarge + `"`}, // the owner's own
		{"raw", []byte(oracleTooLarge), `"\` + left + `"`},
		{"clob", nil, "null"},
	} {
		kept := oracleKept(one.raw, one.base)
		var into bytes.Buffer
		if _, is := kept.(tooLarge); is {
			into.WriteString("tooLarge")
		} else {
			write(&into, kept)
		}
		if into.String() != one.want {
			t.Errorf("a %s %v is kept as %s, not %s", one.base, one.raw, into.String(), one.want)
		}
	}
}

func TestOracleBindsWhatItKept(t *testing.T) {
	for _, one := range []struct {
		base string
		is   value
		want driver.Value
	}{
		{"whole number", whole("41"), "41"},
		{"number", "1E-7", "1E-7"},
		{"binary_double", "NaN", "NaN"},
		{"boolean", true, true},
		{"raw", `\x00ff`, []byte{0, 255}},
		{"raw", `\xzz`, `\xzz`},
		{"varchar2", `\x00ff`, `\x00ff`},
		{"nvarchar2", "न", go_ora.NVarChar("न")},
		{"date", "-0044-03-15T00:00:00", "-0044-03-15T00:00:00"},
		{"date", "2026-03-02T09:30:00.750000+05:30", "2026-03-02T04:00:00"},
		{"timestamp", "2026-03-02T09:30:00.123456789", "2026-03-02T09:30:00.123456789"},
		{"timestamp", "2026-03-02T09:30:00+05:30", "2026-03-02T04:00:00.000000000"},
		{"timestamp", "2026-03-02", "2026-03-02T00:00:00.000000000"},
		{"timestamp with time zone", "2026-03-02T09:30:00.250000+05:30", "2026-03-02T09:30:00.250000000+05:30"},
		{"timestamp with time zone", "2026-03-02T09:30:00Z", "2026-03-02T09:30:00.000000000+00:00"},
		{"timestamp with time zone", "2026-03-02T09:30:00", "2026-03-02T09:30:00.000000000+00:00"},
		{"timestamp with local time zone", "2026-03-02T09:30:00.5+05:30", "2026-03-02T04:00:00.500000000"},
		{"interval day to second", "-P1DT30S", "-P1DT30S"},
		{"varchar2", nil, nil},
	} {
		if got := oracleBound(one.is, one.base); !reflect.DeepEqual(got, one.want) {
			t.Errorf("%v of a %s is bound as %v, not %v", one.is, one.base, got, one.want)
		}
	}
}

func TestOracleRowsAtATime(t *testing.T) {
	id := column{base: "number", wide: 22}
	for _, one := range []struct {
		of      []column
		largest uint64
		want    int
	}{
		{[]column{id}, 0, oracleMost},
		{slices.Repeat([]column{{base: "varchar2", wide: 32767}}, 100), 0, 10},
		{[]column{id, {base: "blob", wide: 4000}}, 0, 31},
		{[]column{id, {base: "blob", wide: 4000}}, 1 << 30, 1},
		{[]column{id, {base: "clob", wide: 4000}}, 16, oracleMost},
	} {
		if got := oracleRows(one.of, one.largest); got != one.want {
			t.Errorf("%d rows of %v at a time, not %d", got, one.of[0], one.want)
		}
	}
}

func TestOracleNamesASchema(t *testing.T) {
	for typed, want := range map[string]string{
		"sales": "SALES", "Sales$2": "SALES$2", `"Sales"`: "Sales", "Head Office": "Head Office", `x" --`: "x --",
	} {
		if got := oracleName(typed); got != want {
			t.Errorf("%s is %s, not %s", typed, got, want)
		}
	}
}

func TestOracleSaysWhy(t *testing.T) {
	const words = "their words"
	over, cancel := context.WithCancelCause(t.Context())
	cancel(errLong)
	for _, one := range []struct {
		err  error
		want bridgev1.JobReason
	}{
		{&network.OracleError{ErrCode: 1017, ErrMsg: words}, bridgev1.JobReason_JOB_REASON_UNAUTHORIZED},
		{&network.OracleError{ErrCode: 1013, ErrMsg: words}, bridgev1.JobReason_JOB_REASON_TIMED_OUT},
		{&network.OracleError{ErrCode: 942, ErrMsg: words}, bridgev1.JobReason_JOB_REASON_TABLE_NOT_FOUND},
		{&network.OracleError{ErrCode: 12505, ErrMsg: words}, bridgev1.JobReason_JOB_REASON_UNREACHABLE},
		{&network.OracleError{ErrCode: 600, ErrMsg: words}, bridgev1.JobReason_JOB_REASON_SOURCE_ERROR},
		{errors.New(words), bridgev1.JobReason_JOB_REASON_SOURCE_ERROR},
		{driver.ErrBadConn, bridgev1.JobReason_JOB_REASON_UNREACHABLE},
		{io.EOF, bridgev1.JobReason_JOB_REASON_UNREACHABLE},
		{&net.OpError{Op: "dial", Err: errors.New("refused")}, bridgev1.JobReason_JOB_REASON_UNREACHABLE},
		{&net.OpError{Op: "read", Err: os.ErrDeadlineExceeded}, bridgev1.JobReason_JOB_REASON_TIMED_OUT},
	} {
		err := oracleSaid(t.Context(), one.err)
		var why *work.Failure
		if !errors.As(err, &why) || why.Reason != one.want || strings.Contains(err.Error(), words) {
			t.Errorf("%v is %v", one.err, err)
		}
		if err := oracleSaid(over, one.err); !errors.Is(err, errLong) {
			t.Errorf("a job that is over ends with %v", err)
		}
	}
	if oracleSaid(t.Context(), nil) != nil {
		t.Error("no error is one")
	}
	if err := guarded(func() error { panic(words) }); !errors.Is(err, errGarbled) {
		t.Errorf("the driver stumbles: %v", err)
	}
}

// stands answers each connection with one after another of answers, and hangs up unless silent.
func stands(t *testing.T, silent bool, answers ...string) (reach, *atomic.Int32) {
	t.Helper()
	listener, err := new(net.ListenConfig).Listen(t.Context(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = listener.Close() })
	port := uint16(listener.Addr().(*net.TCPAddr).Port) //nolint:gosec,forcetypeassert,errcheck // a port
	var came atomic.Int32
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			n := int(came.Add(1)) - 1
			go func() {
				defer conn.Close() //nolint:errcheck // a test's
				if _, err := conn.Read(make([]byte, 4096)); err != nil {
					return
				}
				if _, err := io.WriteString(conn, answers[min(n, len(answers)-1)]); err != nil || !silent {
					return
				}
				<-t.Context().Done()
			}()
		}
	}()
	return reach{Computer: "127.0.0.1", Port: port, Database: "shop", User: "dcs", Password: "x"}, &came
}

// tns is an answer of a listener.
func tns(kind network.PacketType, rest string) string {
	size := 8 + len(rest)
	return string([]byte{byte(size >> 8), byte(size), 0, 0, byte(kind), 0, 0, 0}) + rest //nolint:gosec // short
}

func TestOracleThatIsNotThere(t *testing.T) {
	refused := func(code string) string {
		words := "(DESCRIPTION=(ERR=" + code + ")(VSNNUM=0)(ERROR_STACK=(ERROR=(CODE=" + code + ")(EMFI=4))))"
		return tns(network.REFUSE, "\x22\x00"+string([]byte{0, byte(len(words))})+words) //nolint:gosec // short
	}
	for name, one := range map[string]struct {
		answers []string
		came    int32
		says    string
	}{
		"another program":      {[]string{"HTTP/1.1 400 Bad Request\r\n\r\n"}, 2, "no Oracle listener"},
		"one that hangs up":    {[]string{""}, 2, "no Oracle listener"},
		"a packet of no size":  {[]string{"\x00\x00\x00\x00\x02\x00\x00\x00"}, 2, "no Oracle listener"},
		"no such service":      {[]string{refused("12514"), refused("12505")}, 2, "ORA-12505"},
		"a listener that says": {[]string{refused("12528")}, 1, "ORA-12528"},
	} {
		t.Run(name, func(t *testing.T) {
			at, came := stands(t, false, one.answers...)
			_, err := oracle{}.open(t.Context(), at, limits{statement: time.Second})
			var why *work.Failure
			if !errors.As(err, &why) || why.Reason != bridgev1.JobReason_JOB_REASON_UNREACHABLE {
				t.Fatalf("%v", err)
			}
			if came.Load() != one.came || !strings.Contains(err.Error(), one.says) {
				t.Errorf("it was asked %d times: %v", came.Load(), err)
			}
		})
	}
	t.Run("nobody", func(t *testing.T) {
		at, _ := stands(t, false, "")
		at.Port = 1 // nobody's
		state := stateOf(t.Context(), func(ctx context.Context, within limits) (session, error) { return oracle{}.open(ctx, at, within) })
		if state != bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE {
			t.Errorf("%v", state)
		}
	})
}

// A listener may send the agent on, as a cluster's does: within the office, and not for ever.
func TestOracleThatSendsOn(t *testing.T) {
	to := func(computer string, port uint16) string {
		words := fmt.Sprintf("(DESCRIPTION=(ADDRESS=(PROTOCOL=tcp)(HOST=%s)(PORT=%d))(CONNECT_DATA=(SERVICE_NAME=shop)))", computer, port)
		return tns(network.REDIRECT, string([]byte{0, byte(len(words))})+words) //nolint:gosec // short
	}
	last, cameLast := stands(t, false, "HTTP/1.1 400 Bad Request\r\n\r\n")
	round := []string{""}
	itself, cameRound := stands(t, false, round...)
	round[0] = to(itself.Computer, itself.Port)
	for name, one := range map[string]struct {
		answer string
		says   error
	}{
		"to another computer": {to(last.Computer, last.Port), errNoListener},
		"to the internet":     {to("203.0.113.9", 1521), lan.ErrFar},
	} {
		at, came := stands(t, false, one.answer)
		_, err := oracle{}.open(t.Context(), at, limits{statement: time.Second})
		var why *work.Failure
		if !errors.As(err, &why) || why.Reason != bridgev1.JobReason_JOB_REASON_UNREACHABLE || !errors.Is(err, one.says) {
			t.Errorf("%s: %v", name, err)
		}
		if came.Load() == 0 {
			t.Errorf("%s: nobody was asked", name)
		}
	}
	if cameLast.Load() != 1 {
		t.Errorf("the other computer was asked %d times", cameLast.Load())
	}
	if _, err := (oracle{}).open(t.Context(), itself, limits{statement: time.Second}); !errors.Is(err, errNoListener) {
		t.Errorf("round and round: %v", err)
	}
	if came := cameRound.Load(); came < oracleDials || came > oracleDials+1 { // once more to see whether it speaks TLS
		t.Errorf("round and round: asked %d times", came)
	}
}

// A server that says nothing is not waited for once the job is over.
func TestOracleThatSaysNothing(t *testing.T) {
	at, _ := stands(t, true, "")
	ctx, cancel := context.WithTimeoutCause(t.Context(), 100*time.Millisecond, errLong)
	defer cancel()
	began := time.Now()
	if _, err := (oracle{}).open(ctx, at, limits{statement: time.Minute}); !errors.Is(err, errLong) {
		t.Errorf("%v", err)
	}
	if long := time.Since(began); long > 3*time.Second {
		t.Errorf("it took %s", long)
	}
}

// An answer has its time, and what is over is not waited for.
func TestOracleLine(t *testing.T) {
	ours, theirs := net.Pipe()
	defer theirs.Close() //nolint:errcheck // a test's
	l := &line{conn: ours, each: 20 * time.Millisecond}
	w := &wire{Conn: ours, line: l, heard: true}
	if err := errors.Join(w.SetDeadline(time.Time{}), w.SetReadDeadline(time.Time{}), w.SetWriteDeadline(time.Time{})); err != nil {
		t.Fatal(err)
	}
	if _, err := w.Read(make([]byte, 1)); !errors.Is(err, os.ErrDeadlineExceeded) {
		t.Errorf("reading: %v", err)
	}
	if _, err := w.Write([]byte("x")); !errors.Is(err, os.ErrDeadlineExceeded) {
		t.Errorf("writing: %v", err)
	}
	l.allow(time.Hour)
	time.AfterFunc(20*time.Millisecond, func() { l.end(0) })
	if _, err := w.Read(make([]byte, 1)); !errors.Is(err, os.ErrDeadlineExceeded) {
		t.Errorf("once it is over: %v", err)
	}
	if _, err := w.Read(make([]byte, 1)); !errors.Is(err, os.ErrDeadlineExceeded) {
		t.Errorf("after that: %v", err)
	}
}
