package database

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"strconv"
	"strings"
	"unicode/utf8"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// value is one of a database's values as DCS keeps it, the same whichever way DCS reads the database
// (dcs_connector_sdk.sql.values): a string, a whole number, a bool or nil.
type value any

// whole is a whole number's digits, as the database wrote them.
type whole string

// noDate is a date of zeros, MySQL's way of writing none: null in a row, and its text where a table's order needs it.
type noDate string

// tooLarge is a value the database was asked to leave out: larger than the job wants.
type tooLarge struct{}

// maxText is Value.text's.
const maxText = 65536

var errLong = errors.New("a key's value is longer than a job may name")

// said is v as the protocol says it.
func said(v value) (*bridgev1.Value, error) {
	switch v := v.(type) {
	case string:
		if len(v) > maxText {
			return nil, errLong
		}
		return &bridgev1.Value{Kind: &bridgev1.Value_Text{Text: strings.ToValidUTF8(v, "\uFFFD")}}, nil
	case whole:
		if number, err := strconv.ParseInt(string(v), 10, 64); err == nil {
			return &bridgev1.Value{Kind: &bridgev1.Value_Whole{Whole: number}}, nil
		}
		return &bridgev1.Value{Kind: &bridgev1.Value_Text{Text: string(v)}}, nil // above what the protocol's number holds
	case bool:
		return &bridgev1.Value{Kind: &bridgev1.Value_Truth{Truth: v}}, nil
	case noDate:
		return said(string(v))
	default:
		return &bridgev1.Value{Kind: &bridgev1.Value_Null{Null: true}}, nil
	}
}

// heard is what the protocol says, as a statement binds it.
func heard(v *bridgev1.Value) value {
	switch kind := v.GetKind().(type) {
	case *bridgev1.Value_Text:
		return kind.Text
	case *bridgev1.Value_Whole:
		return whole(strconv.FormatInt(kind.Whole, 10))
	case *bridgev1.Value_Truth:
		return kind.Truth
	default:
		return nil
	}
}

func saidAll(values []value) ([]*bridgev1.Value, error) {
	all := make([]*bridgev1.Value, 0, len(values))
	for _, v := range values {
		one, err := said(v)
		if err != nil {
			return nil, err
		}
		all = append(all, one)
	}
	return all, nil
}

// writeText writes text as a JSON string.
func writeText(into *bytes.Buffer, text string) {
	const hex = "0123456789abcdef"
	into.WriteByte('"')
	from := 0
	for at := 0; at < len(text); {
		c := text[at]
		if c >= utf8.RuneSelf {
			r, size := utf8.DecodeRuneInString(text[at:])
			if r == utf8.RuneError && size == 1 { // a database that does not say what its text is written in
				into.WriteString(text[from:at])
				into.WriteString("\uFFFD")
				from = at + 1
			}
			at += size
			continue
		}
		if c >= ' ' && c != '"' && c != '\\' {
			at++
			continue
		}
		into.WriteString(text[from:at])
		switch c {
		case '"', '\\':
			into.Write([]byte{'\\', c})
		case '\n':
			into.WriteString(`\n`)
		case '\r':
			into.WriteString(`\r`)
		case '\t':
			into.WriteString(`\t`)
		default:
			into.Write([]byte{'\\', 'u', '0', '0', hex[c>>4], hex[c&15]})
		}
		at++
		from = at
	}
	into.WriteString(text[from:])
	into.WriteByte('"')
}

// write writes v as JSON.
func write(into *bytes.Buffer, v value) {
	switch v := v.(type) {
	case string:
		writeText(into, v)
	case whole:
		into.WriteString(string(v))
	case bool:
		into.WriteString(strconv.FormatBool(v))
	default:
		into.WriteString("null")
	}
}

// What follows writes numbers and moments as Python does, which reads the databases DCS reaches itself: a value has the
// same words however it came.

// hexed is some bytes: \x and two digits for each.
func hexed(raw []byte) string { return `\x` + hex.EncodeToString(raw) }

// float is a floating-point number in the fewest digits that say it.
func float(text string) string {
	f, err := strconv.ParseFloat(text, 64)
	switch {
	case math.IsNaN(f):
		return "NaN"
	case math.IsInf(f, 1):
		return "Infinity"
	case math.IsInf(f, -1):
		return "-Infinity"
	case err != nil:
		return text
	}
	short := strconv.FormatFloat(f, 'e', -1, 64)
	_, exponent, _ := strings.Cut(short, "e")
	if power, err := strconv.Atoi(exponent); err != nil || power < -4 || power >= 16 {
		return short
	}
	short = strconv.FormatFloat(f, 'f', -1, 64)
	if !strings.Contains(short, ".") {
		short += ".0"
	}
	return short
}

// decimal is an exact number: as it is written, unless it is so small that it is told by its exponent (0.0000001: 1E-7).
func decimal(text string) string {
	sign, number := "", text
	if rest, negative := strings.CutPrefix(text, "-"); negative {
		sign, number = "-", rest
	}
	before, after, _ := strings.Cut(number, ".")
	digits := strings.TrimLeft(after, "0")
	if digits == "" {
		digits = "0"
	}
	power := len(digits) - 1 - len(after)
	if strings.Trim(before, "0") != "" || power >= -6 {
		return text
	}
	if len(digits) > 1 {
		digits = digits[:1] + "." + digits[1:]
	}
	return sign + digits + "E" + strconv.Itoa(power)
}

// exact is a number as an ODBC driver writes one: some leave out the 0 before the point, or put a space before.
func exact(text string) string {
	text = strings.TrimSpace(text)
	sign := ""
	if rest, signed := strings.CutPrefix(text, "-"); signed {
		sign, text = "-", rest
	}
	if strings.HasPrefix(text, ".") {
		text = "0" + text
	}
	return decimal(sign + strings.TrimSuffix(text, "."))
}

// shaped says whether text is like pattern: a digit where that has a 0, and what it has anywhere else.
func shaped(text, pattern string) bool {
	if len(text) != len(pattern) {
		return false
	}
	for i := range len(text) {
		if pattern[i] == '0' {
			if text[i] < '0' || text[i] > '9' {
				return false
			}
		} else if text[i] != pattern[i] {
			return false
		}
	}
	return true
}

// clock is a time of day, hh:mm:ss with a fraction and an offset or without, as ISO 8601 with six digits of a second or
// none. One that is no time of a day (24:00) stays as it is.
func clock(text string) (string, bool) {
	if len(text) < 8 || !shaped(text[:8], "00:00:00") || text[:2] > "23" {
		return text, false
	}
	fraction, offset := text[8:], ""
	if at := strings.IndexAny(fraction, "+-"); at >= 0 {
		fraction, offset = fraction[:at], fraction[at:]
	}
	if fraction != "" {
		if len(fraction) < 2 || len(fraction) > 7 || !shaped(fraction, ".000000"[:len(fraction)]) {
			return text, false
		}
		if fraction += "000000"[:7-len(fraction)]; fraction == ".000000" {
			fraction = ""
		}
	}
	if len(offset) == 3 {
		offset += ":00"
	}
	return text[:8] + fraction + offset, true
}

// moment is a date and a time of day. One no calendar of four digits has (infinity, a year before 1 or after 9999)
// stays as the database wrote it.
func moment(text string) string {
	if len(text) < 19 || !shaped(text[:11], "0000-00-00 ") {
		return text
	}
	at, ok := clock(text[11:])
	if !ok {
		return text
	}
	return text[:10] + "T" + at
}

// document is a JSON document's text without the space between its words. One that is a single value is that value.
func document(text string) value {
	var short bytes.Buffer
	if json.Compact(&short, []byte(text)) != nil {
		return text // it says it is JSON
	}
	words := short.String()
	switch {
	case words == "null":
		return nil
	case words == "true", words == "false":
		return words == "true"
	case strings.HasPrefix(words, `"`):
		var said string
		if json.Unmarshal(short.Bytes(), &said) != nil {
			return words
		}
		return said
	case words[0] == '{' || words[0] == '[' || strings.ContainsAny(words, ".eE"):
		return words
	default:
		return whole(words)
	}
}
