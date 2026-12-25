package database

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5/pgconn"

	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

func TestPostgresLists(t *testing.T) {
	for _, it := range []struct {
		of         postgresKind
		text, want string
	}{
		{asText, `{}`, `[]`},
		{asText, `{a,"b,c",NULL,"NULL","say \"hi\"","back\\slash",""}`, `["a","b,c",null,"NULL","say \"hi\"","back\\slash",""]`},
		{asText, `{{a,b},{c,d}}`, `[["a","b"],["c","d"]]`},
		{asWhole, `[2:3]={1,2}`, `[1,2]`},
		{asDecimal, `{1.10,2.0,NaN,0.0000001}`, `[1.10,2.0,"NaN",1E-7]`},
		{asFloat, `{1,Infinity}`, `[1.0,"Infinity"]`},
		{asTruth, `{t,f,NULL}`, `[true,false,null]`},
		{asBox, `{(1,1),(0,0);(3,3),(2,2);NULL}`, `["(1,1),(0,0)","(3,3),(2,2)",null]`},
		{asMoment, `{"2026-01-01 00:00:00+00",infinity}`, `["2026-01-01T00:00:00+00:00","infinity"]`},
		{asDocument, `{"{\"a\": [1, null]}","\"b\"",null,NULL}`, `[{"a":[1,null]},"b",null,null]`},
	} {
		is, ok := it.of.list(it.text)
		if !ok || is != it.want || !json.Valid([]byte(is)) {
			t.Errorf("%s: %s, not %s", it.text, is, it.want)
		}
	}
	for _, broken := range []string{"", "1 2", "{", "{a", `{"a`, `{"a\`, "{a}b", "{{a}", "{a}{b}", `{"a"b}`} {
		if is := (asText | listOf).keep(broken); is != broken {
			t.Errorf("%s: %v", broken, is)
		}
	}
}

func FuzzPostgresList(f *testing.F) {
	for _, text := range []string{`{a,"b\"",{NULL}}`, `[0:1]={1,2}`, `{{},{}}`} {
		f.Add(text)
	}
	f.Fuzz(func(t *testing.T, text string) {
		if is, ok := asText.list(text); ok && !json.Valid([]byte(is)) {
			t.Errorf("%q: %q", text, is)
		}
	})
}

func TestPostgresTypes(t *testing.T) {
	const amount, amounts, spot, column, vector, boxes = 70001, 70002, 600, 70003, 22, 1020
	types := postgresTypes{amount: {base: 1700}, amounts: {element: amount}, column: {base: amounts}, vector: {element: 21}, boxes: {element: 603}}
	for oid, want := range map[uint32]postgresKind{
		23: asWhole, amount: asDecimal, amounts: asDecimal | listOf, column: asDecimal | listOf, spot: asText, 25: asText,
		vector: asWhole | listOf, 603: asBox, boxes: asBox | listOf,
	} {
		if is := types.kind(oid); is != want {
			t.Errorf("%d: %d, not %d", oid, is, want)
		}
	}
	if is := types.kind(vector).keep("1 2"); is != "1 2" {
		t.Errorf("%v", is)
	}
	for kind, want := range map[postgresKind]bridgev1.CursorKind{
		asWhole: bridgev1.CursorKind_CURSOR_KIND_INTEGER, asDecimal: bridgev1.CursorKind_CURSOR_KIND_NUMBER,
		asFloat: bridgev1.CursorKind_CURSOR_KIND_NUMBER, asDay: bridgev1.CursorKind_CURSOR_KIND_DATETIME,
		asMoment: bridgev1.CursorKind_CURSOR_KIND_DATETIME, asBytes: bridgev1.CursorKind_CURSOR_KIND_STRING,
		asText: 0, asTruth: 0, asClock: 0, asDocument: 0, asWhole | listOf: 0,
	} {
		if kind.cursor() != want {
			t.Errorf("%d: %s", kind, kind.cursor())
		}
	}
}

func TestPostgresVersions(t *testing.T) {
	for text, want := range map[string]int{
		"9.4.26": 904, "9.6.24": 906, "10.23": 1000, "16.3 (Debian 16.3-1.pgdg120+1)": 1600, "18beta1": 1800, "": 0,
	} {
		if versionOf(text) != want {
			t.Errorf("%s: %d", text, versionOf(text))
		}
	}
}

// What Postgres says about an error may hold a value of the database: the log gets the code alone.
func TestWhatPostgresSays(t *testing.T) {
	for state, want := range map[string]bridgev1.JobReason{
		"28P01": bridgev1.JobReason_JOB_REASON_UNAUTHORIZED, "42501": bridgev1.JobReason_JOB_REASON_UNAUTHORIZED,
		"57014": bridgev1.JobReason_JOB_REASON_TIMED_OUT, "55P03": bridgev1.JobReason_JOB_REASON_TIMED_OUT,
		"42P01": bridgev1.JobReason_JOB_REASON_TABLE_NOT_FOUND, "3D000": bridgev1.JobReason_JOB_REASON_UNREACHABLE,
		"57P01": bridgev1.JobReason_JOB_REASON_UNREACHABLE, "53300": bridgev1.JobReason_JOB_REASON_UNREACHABLE,
		"22P02": bridgev1.JobReason_JOB_REASON_SOURCE_ERROR,
	} {
		err := postgresSaid(t.Context(), &pgconn.PgError{Code: state, Message: `invalid input: "a secret"`})
		var why *work.Failure
		if !errors.As(err, &why) || why.Reason != want || strings.Contains(err.Error(), "secret") {
			t.Errorf("%s: %v", state, err)
		}
	}
	gone := errors.New("the job is over")
	ctx, cancel := context.WithCancelCause(t.Context())
	cancel(gone)
	if err := postgresSaid(ctx, &pgconn.PgError{Code: "57014"}); !errors.Is(err, gone) {
		t.Errorf("%v", err)
	}
}

// This computer's own Postgres settings lead the agent nowhere.
func TestTheComputersOwnSettingsAreNotRead(t *testing.T) {
	for name, text := range map[string]string{"PGSERVICE": "payroll", "PGSSLMODE": "no such mode", "PGOPTIONS": "-c x=y"} {
		t.Setenv(name, text)
	}
	forgetPostgres()
	for _, name := range []string{"PGSERVICE", "PGSSLMODE", "PGOPTIONS"} {
		if _, is := os.LookupEnv(name); is {
			t.Errorf("%s is still set", name)
		}
	}
	at := reach{Computer: "127.0.0.1", Port: 1, Database: "shop", User: "dcs", Password: "a secret"}
	_, err := postgres{}.open(t.Context(), at, limits{statement: glance, lock: glance})
	var why *work.Failure
	if !errors.As(err, &why) || why.Reason != bridgev1.JobReason_JOB_REASON_UNREACHABLE || strings.Contains(err.Error(), "secret") {
		t.Errorf("%v", err)
	}
}
