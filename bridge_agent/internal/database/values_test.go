package database

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"

	"google.golang.org/protobuf/proto"
)

// The words on the right are Python's: repr, str(Decimal), isoformat.
func TestNumbersAndMomentsAsPythonWritesThem(t *testing.T) {
	for _, of := range []struct {
		name  string
		write func(string) string
		want  map[string]string
	}{
		{"float", float, map[string]string{
			"1": "1.0", "-0": "-0.0", "0.1": "0.1", "1e+16": "1e+16", "1e+15": "1000000000000000.0", "0.0001": "0.0001",
			"1e-05": "1e-05", "123456789012345680": "1.2345678901234568e+17", "1.5e-07": "1.5e-07", "NaN": "NaN",
			"Infinity": "Infinity", "-Infinity": "-Infinity", "1e999": "Infinity",
		}},
		{"decimal", decimal, map[string]string{
			"12.30": "12.30", "0": "0", "-0.000001": "-0.000001", "0.0000001": "1E-7", "-0.00000012": "-1.2E-7",
			"0.000000": "0.000000", "0.0000000": "0E-7", "123.0000000001": "123.0000000001", "NaN": "NaN", "Infinity": "Infinity",
			"123456789012345678901234567890.1": "123456789012345678901234567890.1",
		}},
		{"moment", moment, map[string]string{
			"2026-03-02 04:00:00+00": "2026-03-02T04:00:00+00:00", "2026-03-02 04:00:00": "2026-03-02T04:00:00",
			"2026-03-02 04:00:00.25+00": "2026-03-02T04:00:00.250000+00:00", "infinity": "infinity",
			"2026-03-02 04:00:00.000000": "2026-03-02T04:00:00", "10000-01-01 00:00:00": "10000-01-01 00:00:00",
			"0044-03-15 00:00:00 BC": "0044-03-15 00:00:00 BC",
		}},
		{"clock", func(text string) string { at, _ := clock(text); return at }, map[string]string{
			"23:59:59.5": "23:59:59.500000", "10:00:00+05:30": "10:00:00+05:30", "10:00:00.123456-03": "10:00:00.123456-03:00",
			"24:00:00": "24:00:00", "noon": "noon",
		}},
	} {
		for text, want := range of.want {
			if is := of.write(text); is != want {
				t.Errorf("%s of %s: %s, not %s", of.name, text, is, want)
			}
		}
	}
}

func TestADocument(t *testing.T) {
	for text, want := range map[string]value{
		`{"amount": 1999.90, "n": [1, 2.5]}`: `{"amount":1999.90,"n":[1,2.5]}`, "[ ]": "[]", "null": nil, "true": true,
		"false": false, "7": whole("7"), "1.50": "1.50", `"a \u0062"`: "a b", "{not": "{not",
	} {
		if is := document(text); is != want {
			t.Errorf("%s: %v, not %v", text, is, want)
		}
	}
}

func TestTextIsAlwaysJSON(t *testing.T) {
	for _, text := range []string{"", "plain", `"quoted" \ back`, "a\nb\r\tc\x00\x1f", "पुणे 😀", "<&>\u2028", "\x7f"} {
		var into bytes.Buffer
		writeText(&into, text)
		var back string
		if err := json.Unmarshal(into.Bytes(), &back); err != nil || back != text {
			t.Errorf("%q: %q, %v", text, into.String(), err)
		}
	}
	var into bytes.Buffer
	writeText(&into, "caf\xe9 au lait\xff")
	if into.String() != "\"caf\uFFFD au lait\uFFFD\"" {
		t.Errorf("%q", into.String())
	}
}

func TestValuesGoThereAndBack(t *testing.T) {
	for _, v := range []value{"text", "", whole("-41"), true, false, nil} {
		is, err := said(v)
		if err != nil || heard(is) != v {
			t.Errorf("%v: %v, %v", v, heard(is), err)
		}
	}
	large, err := said(whole("18446744073709551615")) // more than the protocol's number holds
	if err != nil || heard(large) != "18446744073709551615" {
		t.Errorf("%v, %v", large, err)
	}
	if _, err := said(strings.Repeat("a", maxText+1)); err == nil {
		t.Error("a value longer than a job may name")
	}
	if broken, err := said("caf\xe9"); err != nil {
		t.Error(err)
	} else if _, err := proto.Marshal(broken); err != nil {
		t.Error(err)
	}
}
