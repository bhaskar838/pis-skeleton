package tally

import (
	"bufio"
	"bytes"
	"encoding/xml"
	"errors"
	"io"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"golang.org/x/text/encoding"
	"golang.org/x/text/encoding/charmap"
	"golang.org/x/text/encoding/unicode"
	"golang.org/x/text/runes"
	"golang.org/x/text/transform"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	maxNesting   = 100
	maxText      = 2 << 10 // of the few fields that are read here
	maxCompanies = 500     // TallyCompanies.companies
	maxListing   = 16 << 20
)

// found is what an export turned out to hold.
type found struct {
	company     string // as the answer names it, if it does
	wanted      int    // of what was asked for
	others      int
	first, last string // the vouchers' days, as YYYY-MM-DD
}

// fits says whether that is what was asked for.
func (f *found) fits(asked export, company string) error {
	switch {
	case f.company != "" && !strings.EqualFold(f.company, company):
		return answeredBadly("Tally answered about another company")
	case f.wanted == 0 && f.others > 0:
		return answeredBadly("Tally answered with another report")
	case asked.dayBook() && f.first != "" && (f.first < asked.first.Format(isoDay) || f.last > asked.last.Format(isoDay)):
		return answeredBadly("Tally answered with vouchers of other days")
	}
	return nil
}

// readExport reads an export to its end.
func readExport(in io.Reader, charset string, asked export) (*found, error) {
	it, wanted := &found{}, asked.element()
	err := walk(in, charset, func(path []string, _ []xml.Attr) {
		if len(path) < 2 || path[len(path)-2] != "TALLYMESSAGE" && path[len(path)-2] != "COLLECTION" {
			return
		}
		switch path[len(path)-1] {
		case wanted:
			it.wanted++
		case "COMPANY": // which Tally adds to a report about something else
		default:
			it.others++
		}
	}, func(path []string, text string) {
		switch name := path[len(path)-1]; {
		case name == "SVCURRENTCOMPANY" && it.company == "" && !slices.Contains(path, "TALLYMESSAGE"):
			it.company = text
		case name == "DATE" && path[len(path)-2] == "VOUCHER":
			if on := day(text); on != "" {
				if it.first == "" || on < it.first {
					it.first = on
				}
				it.last = max(it.last, on)
			}
		}
	})
	return it, err
}

// readCompanies reads the answer to companiesRequest.
func readCompanies(in io.Reader, charset string) ([]*bridgev1.TallyCompany, error) {
	var all []*bridgev1.TallyCompany
	fields := map[string]string{}
	err := walk(io.LimitReader(in, maxListing), charset, func(path []string, attrs []xml.Attr) {
		if company(path) {
			clear(fields)
			for _, attr := range attrs {
				if strings.EqualFold(attr.Name.Local, "NAME") {
					fields["NAME"] = attr.Value
				}
			}
		}
	}, func(path []string, text string) {
		switch {
		case company(path):
			if one := companyOf(fields); one != nil && len(all) < maxCompanies {
				all = append(all, one)
			}
		case company(path[:len(path)-1]) && text != "":
			fields[path[len(path)-1]] = text
		}
	})
	return all, err
}

func company(path []string) bool {
	return len(path) > 1 && path[len(path)-2] == "COLLECTION" && (path[len(path)-1] == "COMPANY" || path[len(path)-1] == "OBJECT")
}

// companyOf is nil for one that DCS could not ask for again: without a GUID, or with a name beyond any Tally allows.
func companyOf(fields map[string]string) *bridgev1.TallyCompany {
	one := &bridgev1.TallyCompany{
		Company:   &bridgev1.TallyCompanyRef{Guid: fields["GUID"], Name: strings.TrimSpace(fields["NAME"])},
		BooksFrom: day(fields["BOOKSFROM"]),
	}
	if one.GetBooksFrom() == "" {
		one.BooksFrom = day(fields["STARTINGFROM"])
	}
	masters, ok := count(fields["ALTMSTID"])
	vouchers, also := count(fields["ALTVCHID"])
	if ok && also {
		one.AlterationIds = &bridgev1.TallyAlterationIds{Masters: masters, Vouchers: vouchers}
	}
	if protocol.Check(one) != nil {
		return nil
	}
	return one
}

// day is Tally's day as YYYY-MM-DD, or nothing.
func day(text string) string {
	for _, layout := range []string{fileDay, tallyDay, "2-Jan-06"} {
		if on, err := time.Parse(layout, text); err == nil {
			return on.Format(isoDay)
		}
	}
	return ""
}

func count(text string) (uint64, bool) {
	n, err := strconv.ParseUint(strings.ReplaceAll(text, ",", ""), 10, 64)
	return n, err == nil
}

// walk reads one of Tally's answers to its end: begin and end hear of each element, by the names from the root to it in
// capitals, and end has its text too. An answer that says it is an error, that is no envelope or that stops before its
// end is a *trouble.
func walk(in io.Reader, charset string, begin func([]string, []xml.Attr), end func([]string, string)) error {
	from := bufio.NewReaderSize(in, 64<<10)
	head, err := from.Peek(1024)
	if err != nil && !errors.Is(err, io.EOF) {
		return err
	}
	decoder := xml.NewDecoder(&legal{bufio.NewReader(transform.NewReader(from, transform.Chain(
		encodingOf(head, charset).NewDecoder(), runes.Map(character))))})
	decoder.Strict = false
	decoder.CharsetReader = func(_ string, text io.Reader) (io.Reader, error) { return text, nil } // it is UTF-8 by now
	var path []string
	var text bytes.Buffer
	whole := false
	for {
		token, err := decoder.RawToken()
		if errors.Is(err, io.EOF) {
			break
		}
		var malformed *xml.SyntaxError
		if errors.As(err, &malformed) {
			return answeredBadly("Tally's answer is not XML: line " + strconv.Itoa(malformed.Line))
		} else if err != nil {
			return err
		}
		switch it := token.(type) {
		case xml.StartElement:
			name := strings.ToUpper(it.Name.Local)
			if len(path) == 0 && (whole || name != "ENVELOPE") {
				return answeredBadly("Tally did not understand the question, or it is not Tally that answers")
			}
			if len(path) == maxNesting {
				return answeredBadly("Tally's answer is nested too deeply")
			}
			path = append(path, name)
			text.Reset()
			begin(path, it.Attr)
		case xml.CharData:
			if text.Len() < maxText {
				text.Write(it[:min(len(it), maxText-text.Len())])
			}
		case xml.EndElement:
			if len(path) == 0 || path[len(path)-1] != strings.ToUpper(it.Name.Local) {
				return answeredBadly("Tally's answer is not well formed")
			}
			said := strings.TrimSpace(text.String())
			text.Reset()
			switch {
			case slices.Equal(path, []string{"ENVELOPE", "HEADER", "STATUS"}) && said != "1":
				return answeredBadly("Tally answered with an error")
			case path[len(path)-1] == "LINEERROR" && !slices.Contains(path, "TALLYMESSAGE"):
				return answeredBadly("Tally answered with an error")
			}
			if len(path) > 1 {
				end(path, said)
			}
			path = path[:len(path)-1]
			whole = len(path) == 0
		}
	}
	if !whole {
		return answeredBadly("Tally's answer stops before its end")
	}
	return nil
}

// encodingOf is what the answer is written in: its first bytes say so, whatever the header does.
func encodingOf(head []byte, charset string) encoding.Encoding {
	switch {
	case bytes.HasPrefix(head, []byte("\xff\xfe")), len(head) > 1 && head[0] != 0 && head[1] == 0:
		return unicode.UTF16(unicode.LittleEndian, unicode.UseBOM)
	case bytes.HasPrefix(head, []byte("\xfe\xff")), len(head) > 1 && head[0] == 0:
		return unicode.UTF16(unicode.BigEndian, unicode.UseBOM)
	case strings.EqualFold(charset, "windows-1252") && !utf8.Valid(head):
		return charmap.Windows1252
	}
	return unicode.UTF8BOM
}

// character is r, or a space for what XML forbids and Tally writes all the same.
func character(r rune) rune {
	if r == '\t' || r == '\n' || r == '\r' || r >= 0x20 && r <= 0xD7FF || r >= 0xE000 && r <= 0xFFFD || r >= 0x10000 {
		return r
	}
	return ' '
}

// legal is Tally's XML without references to characters that XML forbids: Tally marks its own names with &#4;.
type legal struct{ from *bufio.Reader }

func (l *legal) Read(into []byte) (int, error) {
	n := 0
	for n < len(into) {
		if n > 0 && l.from.Buffered() == 0 { // what there is, rather than wait for more
			break
		}
		b, err := l.from.ReadByte()
		if err != nil {
			return n, err
		}
		if b == '&' {
			if ahead, _ := l.from.Peek(12); len(ahead) > 1 && ahead[0] == '#' {
				if length := forbidden(ahead); length > 0 {
					_, _ = l.from.Discard(length) // it was peeked at
					b = ' '
				}
			}
		}
		into[n] = b
		n++
	}
	return n, nil
}

// forbidden is the length of the reference text begins with (after its &), when it is to a character XML forbids.
func forbidden(text []byte) int {
	end := bytes.IndexByte(text, ';')
	if end < 0 {
		return 0
	}
	digits, base := string(text[1:end]), 10
	if hex := strings.TrimLeft(digits, "xX"); hex != digits {
		digits, base = hex, 16
	}
	code, err := strconv.ParseUint(digits, base, 32)
	if err != nil || code <= utf8.MaxRune && character(rune(code)) == rune(code) {
		return 0
	}
	return end + 1
}
