package database

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"errors"
	"io"
	"net"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

func TestMySQLWritesItsValues(t *testing.T) {
	hexed := func(digits string) string { return "_utf8mb4 x'" + digits + "'" }
	for _, one := range []struct {
		base string
		is   value
		want string
	}{
		{"int", whole("41"), "41"},
		{"bigint", "18446744073709551615", "18446744073709551615"}, // more than the protocol's number holds
		{"bigint", "1 OR 1=1", hexed("31204f5220313d31")},
		{"", whole("7;"), hexed("373b")},
		{"decimal", "-12345678901234567890.0000000001", "-12345678901234567890.0000000001"},
		{"decimal", "1.2E-7", "CAST(" + hexed("312e32452d37") + " AS DECIMAL(65, 30))"},
		{"double", "1.5e-07", "1.5e-07"},
		{"double", "Infinity", hexed("496e66696e697479")},
		{"varchar", `'\`, hexed("275c")},
		{"varchar", "", hexed("")},
		{"varbinary", `\x00ff`, "x'00ff'"},
		{"varbinary", `\xzz`, hexed("5c787a7a")},
		{"timestamp", "2026-03-02T09:30:00.250000+05:30", hexed(hexOf("2026-03-02 04:00:00.25"))},
		{"datetime", "2026-03-02T09:30:00.250000", hexed(hexOf("2026-03-02 09:30:00.250000"))},
		{"datetime", "2026-02-31 10:00:00", hexed(hexOf("2026-02-31 10:00:00"))},
		{"date", noDate("0000-00-00"), hexed(hexOf("0000-00-00"))},
		{"tinyint", true, "TRUE"},
		{"varchar", nil, "NULL"},
	} {
		if got := mysqlLiteral(one.is, one.base); got != one.want {
			t.Errorf("%v of a %s is written %s, not %s", one.is, one.base, got, one.want)
		}
	}
}

func hexOf(text string) string { return strings.TrimPrefix(hexed([]byte(text)), `\x`) }

// A name may hold what stands for a value.
func TestMySQLWritesAStatement(t *testing.T) {
	of := &table{place: place{name: "what? `x`"}, columns: []column{{name: "id?", base: "int"}, {name: "stage", base: "enum"}}}
	page := mysqlWords.page(of, []string{"id?", "stage"}, changes{}, []value{whole("3"), "new"}, 10)
	stage := "CAST(`what? ``x```.`stage` AS CHAR) COLLATE utf8mb4_bin"
	want := "SELECT `what? ``x```.`id?`, `what? ``x```.`stage` FROM `what? ``x```" +
		" WHERE `what? ``x```.`id?` > 3 OR `what? ``x```.`id?` = 3 AND " + stage + " > _utf8mb4 x'6e6577'" +
		" ORDER BY `what? ``x```.`id?` ASC, " + stage + " ASC LIMIT 10"
	if got := mysqlWritten(page); got != want {
		t.Errorf("written:\n%s\nnot\n%s", got, want)
	}
}

func TestMySQLKeepsItsValues(t *testing.T) {
	for _, one := range []struct{ of, raw, want string }{
		{"UNSIGNED BIGINT", "18446744073709551615", "18446744073709551615"},
		{"BIT", "\x02\x01", "513"},
		{"DECIMAL", "0000001.50", `"1.50"`},
		{"DECIMAL", "0.000000120000000000", `"1.20000000000E-7"`},
		{"FLOAT", "1.67772e+07", `"16777200.0"`},
		{"DATE", "2026-02-31", `"2026-02-31"`},
		{"DATE", "0000-00-00", "null"},
		{"DATETIME", "0000-00-00 00:00:00.000", "null"},
		{"DATETIME", "2026-02-31 10:00:00.500", `"2026-02-31 10:00:00.500"`},
		{"DATETIME", "0000-01-01 10:00:00", `"0000-01-01 10:00:00"`},
		{"DATETIME", "2026-03-02 09:30:00.5", `"2026-03-02T09:30:00.500000"`},
		{"TIMESTAMP", "2026-03-02 09:30:00", `"2026-03-02T09:30:00+00:00"`},
		{"TIME", "-27:15:00", `"-27:15:00"`},
		{"VARBINARY", "\x00\xff", `"\\x00ff"`},
		{"VARCHAR", "", `""`},
		{"UUID", "a0ee", `"a0ee"`},
	} {
		var into bytes.Buffer
		if write(&into, mysqlKindOf(one.of).keep([]byte(one.raw))); into.String() != one.want {
			t.Errorf("a %s %q is kept as %s, not %s", one.of, one.raw, into.String(), one.want)
		}
	}
}

func TestMySQLSaysWhy(t *testing.T) {
	for number, want := range map[uint16]bridgev1.JobReason{
		1045: bridgev1.JobReason_JOB_REASON_UNAUTHORIZED, 1142: bridgev1.JobReason_JOB_REASON_UNAUTHORIZED,
		3024: bridgev1.JobReason_JOB_REASON_TIMED_OUT, 1969: bridgev1.JobReason_JOB_REASON_TIMED_OUT,
		1146: bridgev1.JobReason_JOB_REASON_TABLE_NOT_FOUND, 1049: bridgev1.JobReason_JOB_REASON_UNREACHABLE,
		1792: bridgev1.JobReason_JOB_REASON_SOURCE_ERROR,
	} {
		if got := mysqlReason(number); got != want {
			t.Errorf("%d is %s, not %s", number, got, want)
		}
	}
}

// oldServer is a server of that version, as much of one as signing in and beginning needs. It offers TLS and cannot do it.
type oldServer struct {
	net.Listener
	version string
	refuses uint16 // who signs in; 0: nobody
	unknown string // a variable it does not have

	mu      sync.Mutex
	tls     int // how often it was asked for TLS
	settled []string
}

func packet(into io.Writer, number byte, payload string) error {
	size := binary.LittleEndian.AppendUint32(nil, uint32(len(payload))) //nolint:gosec // short
	_, err := into.Write(append(append(size[:3:3], number), payload...))
	return err
}

func refusal(number uint16, state string) string {
	return "\xff" + string(binary.LittleEndian.AppendUint16(nil, number)) + "#" + state + "their words"
}

func (s *oldServer) serve(t *testing.T) {
	for {
		conn, err := s.Accept()
		if err != nil {
			return
		}
		go func() {
			defer conn.Close() //nolint:errcheck // a test's
			if err := s.speak(conn); err != nil && !errors.Is(err, io.EOF) && !errors.Is(err, net.ErrClosed) {
				t.Logf("the server: %v", err)
			}
		}()
	}
}

func (s *oldServer) speak(conn net.Conn) error {
	const fine = "\x00\x00\x00\x02\x00\x00\x00"
	from := bufio.NewReader(conn)
	hear := func() (string, byte, error) {
		var head [4]byte
		if _, err := io.ReadFull(from, head[:]); err != nil {
			return "", 0, err
		}
		said := make([]byte, int(head[0])|int(head[1])<<8|int(head[2])<<16)
		_, err := io.ReadFull(from, said)
		return string(said), head[3], err
	}
	greeting := "\x0a" + s.version + "\x00\x01\x00\x00\x00saltsalt\x00" + "\x09\xaa\x2d\x02\x00\x08\x00\x15" +
		strings.Repeat("\x00", 10) + "saltsaltsalt\x00mysql_native_password\x00"
	if err := packet(conn, 0, greeting); err != nil {
		return err
	}
	said, number, err := hear()
	if err != nil {
		return err
	}
	if len(said) == 32 { // the question for TLS, and what comes next is of no kind it knows
		s.mu.Lock()
		defer s.mu.Unlock()
		s.tls++
		return nil
	}
	if s.refuses != 0 {
		return packet(conn, number+1, refusal(s.refuses, "28000"))
	}
	if err := packet(conn, number+1, fine); err != nil {
		return err
	}
	for {
		said, _, err := hear()
		if err != nil || said[0] != 3 {
			return err
		}
		s.mu.Lock()
		s.settled = append(s.settled, said[1:])
		s.mu.Unlock()
		answers := []string{fine}
		switch {
		case said[1:] == "SELECT VERSION()":
			answers = []string{
				"\x01", "\x03def\x00\x00\x00\x01v\x00\x0c\x2d\x00\xff\x00\x00\x00\xfd\x00\x00\x00\x00\x00", "\xfe\x00\x00\x02\x00",
				string([]byte{byte(len(s.version))}) + s.version, //nolint:gosec // a few letters
				"\xfe\x00\x00\x02\x00",
			}
		case s.unknown != "" && strings.Contains(said, s.unknown):
			answers = []string{refusal(unknownVariable, "HY000")}
		}
		for i, one := range answers {
			if err := packet(conn, byte(i+1), one); err != nil { //nolint:gosec // a few
				return err
			}
		}
	}
}

func signInTo(t *testing.T, s *oldServer) error {
	t.Helper()
	var err error
	if s.Listener, err = new(net.ListenConfig).Listen(t.Context(), "tcp", "127.0.0.1:0"); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = s.Close() })
	go s.serve(t)
	port := s.Addr().(*net.TCPAddr).Port                                                                 //nolint:forcetypeassert,errcheck // it is one
	at := reach{Computer: "127.0.0.1", Port: uint16(port), Database: "shop", User: "dcs", Password: "x"} //nolint:gosec // a port
	is, err := mysqlEngine{}.open(t.Context(), at, limits{statement: 1500 * time.Millisecond, lock: time.Second})
	if err == nil {
		is.close()
	}
	return err
}

// Servers nobody has made for ten years, in offices that still have them.
func TestMySQLOfOldServers(t *testing.T) {
	for _, one := range []struct {
		version, unknown string
		timer, begin     string
	}{
		{"5.5.62-log", "max_execution_time", "SET SESSION max_execution_time = 1500", "START TRANSACTION"},
		{"5.7.44", "", "SET SESSION max_execution_time = 1500", "START TRANSACTION READ ONLY"},
		{"10.11.6-MariaDB-log", "", "SET SESSION max_statement_time = 2", "START TRANSACTION READ ONLY"},
	} {
		t.Run(one.version, func(t *testing.T) {
			s := &oldServer{version: one.version, unknown: one.unknown}
			if err := signInTo(t, s); err != nil {
				t.Fatal(err)
			}
			s.mu.Lock()
			defer s.mu.Unlock()
			if s.tls != 1 {
				t.Errorf("it was asked for TLS %d times", s.tls)
			}
			if s.settled[0] != "SET NAMES utf8mb4" || !slices.Contains(s.settled, one.timer) || s.settled[len(s.settled)-1] != one.begin {
				t.Errorf("it was told %q", s.settled)
			}
		})
	}
}

func TestMySQLThatRefuses(t *testing.T) {
	s := &oldServer{version: "5.7.44", refuses: 1045}
	err := signInTo(t, s)
	var why *work.Failure
	if !errors.As(err, &why) || why.Reason != bridgev1.JobReason_JOB_REASON_UNAUTHORIZED {
		t.Fatalf("signing in: %v", err)
	}
	if strings.Contains(err.Error(), "their words") || !strings.Contains(err.Error(), "1045") {
		t.Errorf("it says %v", err)
	}
}
