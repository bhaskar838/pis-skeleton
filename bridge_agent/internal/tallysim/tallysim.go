// Package tallysim is a stand-in for TallyPrime's XML server (ADR-0162 §5): it answers what the adapter asks from files
// Tally exported, by company, kind of master and day. It is for tests, demonstrations and development, and never part of
// what a client installs. It answers as Tally's documentation and samples have it; what only a real Tally shows is
// checked against one before a release.
package tallysim

import (
	"bytes"
	"encoding/binary"
	"encoding/xml"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"
	"unicode/utf16"

	"github.com/google/uuid"
)

// Company is one that is open in the simulated Tally.
type Company struct {
	Name string
	// Folder has its exports, .xml files as Tally writes them. A file that changes is a change made in Tally: the
	// alteration IDs move on.
	Folder string
}

// GUID is what the simulator calls a company of that name.
func GUID(name string) string {
	return uuid.NewSHA1(uuid.NameSpaceOID, []byte("tally-company:"+name)).String()
}

// Server is a simulated Tally. Its fields may be set before it is used.
type Server struct {
	Delay time.Duration // how long an export keeps it busy

	one       sync.Mutex // it does one thing at a time
	mu        sync.Mutex
	companies []*books
	asked     []string
	overlaps  int
	busy      bool
}

type books struct {
	Company
	files    string // which files there are, how large and how new
	objects  []object
	masters  uint64 // the last alteration IDs
	vouchers uint64
}

// object is one TALLYMESSAGE.
type object struct {
	element string
	day     string // a voucher's, as YYYYMMDD
	text    string
}

// New is a Tally with those companies open.
func New(open ...Company) (*Server, error) {
	s := &Server{}
	for _, one := range open {
		if err := s.Open(one); err != nil {
			return nil, err
		}
	}
	return s, nil
}

// Open opens one more company.
func (s *Server) Open(company Company) error {
	its := &books{Company: company}
	if err := its.read(); err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.companies = append(s.companies, its)
	return nil
}

// Close closes the company of that name.
func (s *Server) Close(name string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.companies = slices.DeleteFunc(s.companies, func(one *books) bool { return one.Name == name })
}

// Asked is what it has been asked for so far, and how often somebody asked while it was still busy.
func (s *Server) Asked() (reports []string, overlaps int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return slices.Clone(s.asked), s.overlaps
}

type question struct {
	XMLName xml.Name `xml:"ENVELOPE"`
	Version string   `xml:"HEADER>VERSION"`
	Request string   `xml:"HEADER>TALLYREQUEST"`
	Type    string   `xml:"HEADER>TYPE"`
	ID      string   `xml:"HEADER>ID"`
	Company string   `xml:"BODY>DESC>STATICVARIABLES>SVCURRENTCOMPANY"`
	Format  string   `xml:"BODY>DESC>STATICVARIABLES>SVEXPORTFORMAT"`
	Account string   `xml:"BODY>DESC>STATICVARIABLES>ACCOUNTTYPE"`
	From    string   `xml:"BODY>DESC>STATICVARIABLES>SVFROMDATE"`
	To      string   `xml:"BODY>DESC>STATICVARIABLES>SVTODATE"`
	Defined string   `xml:"BODY>DESC>TDL>TDLMESSAGE>COLLECTION>TYPE"`
}

// ServeHTTP answers as Tally does.
func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		_, _ = io.WriteString(w, "<RESPONSE>TallyPrime Server is Running</RESPONSE>")
		return
	}
	body, err := io.ReadAll(io.LimitReader(r.Body, 1<<20))
	if err != nil {
		return
	}
	text, wide := narrow(body)
	var asked question
	answer := "<RESPONSE>Unknown Request, cannot be processed</RESPONSE>"
	if xml.Unmarshal([]byte(text), &asked) == nil {
		answer = s.answer(&asked)
	}
	if wide {
		w.Header().Set("Content-Type", "text/xml; charset=utf-16")
		_, _ = w.Write(widen(answer))
		return
	}
	w.Header().Set("Content-Type", "text/xml; charset=utf-8")
	_, _ = io.WriteString(w, answer)
}

func (s *Server) answer(asked *question) string {
	s.mu.Lock()
	if s.busy {
		s.overlaps++
	}
	s.mu.Unlock()
	s.one.Lock()
	defer s.one.Unlock()
	s.mu.Lock()
	s.busy = true
	defer func() { s.busy = false; s.mu.Unlock() }()
	report := strings.ToLower(strings.ReplaceAll(asked.ID, " ", "")) // TDL minds neither spaces nor capitals
	if asked.Version != "1" || !strings.EqualFold(asked.Request, "Export") || asked.Format != "$$SysName:XML" {
		return failed("the request is not one to export XML")
	}
	for _, one := range s.companies {
		if err := one.read(); err != nil {
			return failed("the company's data cannot be read")
		}
	}
	if strings.EqualFold(asked.Type, "Collection") && strings.EqualFold(asked.Defined, "Company") {
		s.asked = append(s.asked, "companies")
		return s.list()
	}
	if s.Delay > 0 {
		s.mu.Unlock()
		time.Sleep(s.Delay)
		s.mu.Lock()
	}
	i := slices.IndexFunc(s.companies, func(one *books) bool { return strings.EqualFold(one.Name, asked.Company) })
	if i < 0 {
		return failed("Could not set 'SVCurrentCompany' to '" + asked.Company + "'")
	}
	switch {
	case !strings.EqualFold(asked.Type, "Data"):
	case report == "daybook":
		from, err := time.Parse("2-Jan-2006", asked.From)
		to, wrong := time.Parse("2-Jan-2006", asked.To)
		if errors.Join(err, wrong) != nil {
			return failed("the dates are not dates")
		}
		s.asked = append(s.asked, "Day Book "+asked.From+" to "+asked.To)
		return s.companies[i].export("Day Book", func(one object) bool {
			return one.element == "VOUCHER" && one.day >= from.Format("20060102") && one.day <= to.Format("20060102")
		})
	case report == "listofaccounts" && elements[asked.Account] != "":
		s.asked = append(s.asked, asked.Account)
		return s.companies[i].export("List of Accounts", func(one object) bool { return one.element == elements[asked.Account] })
	}
	return failed("there is no such report")
}

var elements = map[string]string{
	"Groups": "GROUP", "Ledgers": "LEDGER", "Stock Groups": "STOCKGROUP", "Stock Items": "STOCKITEM", "Units": "UNIT",
	"Godowns": "GODOWN", "Cost Centres": "COSTCENTRE", "Voucher Types": "VOUCHERTYPE", "Currencies": "CURRENCY",
}

func failed(words string) string {
	return "<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>0</STATUS></HEADER><BODY><DATA><LINEERROR>" + escaped(words) +
		"</LINEERROR></DATA></BODY></ENVELOPE>"
}

func (s *Server) list() string {
	var out strings.Builder
	out.WriteString("<ENVELOPE>\r\n <HEADER>\r\n  <VERSION>1</VERSION>\r\n  <STATUS>1</STATUS>\r\n </HEADER>\r\n <BODY>\r\n  <DATA>\r\n" +
		"   <COLLECTION ISMSTDEPTYPE=\"Yes\" MSTDEPTYPE=\"0\">\r\n")
	for _, one := range s.companies {
		fmt.Fprintf(&out, "    <COMPANY NAME=\"%s\" RESERVEDNAME=\"\">\r\n     <GUID TYPE=\"String\">%s</GUID>\r\n"+
			"     <BOOKSFROM TYPE=\"Date\">%s</BOOKSFROM>\r\n     <NAME TYPE=\"String\">%s</NAME>\r\n"+
			"     <ALTMSTID TYPE=\"Number\"> %d</ALTMSTID>\r\n     <ALTVCHID TYPE=\"Number\"> %d</ALTVCHID>\r\n    </COMPANY>\r\n",
			escaped(one.Name), GUID(one.Name), one.booksFrom(), escaped(one.Name), one.masters, one.vouchers)
	}
	out.WriteString("   </COLLECTION>\r\n  </DATA>\r\n </BODY>\r\n</ENVELOPE>\r\n")
	return out.String()
}

func (b *books) export(report string, holds func(object) bool) string {
	var out strings.Builder
	fmt.Fprintf(&out, "<ENVELOPE>\r\n <HEADER>\r\n  <TALLYREQUEST>Import Data</TALLYREQUEST>\r\n </HEADER>\r\n <BODY>\r\n  <IMPORTDATA>\r\n"+
		"   <REQUESTDESC>\r\n    <REPORTNAME>%s</REPORTNAME>\r\n    <STATICVARIABLES>\r\n     <SVCURRENTCOMPANY>%s</SVCURRENTCOMPANY>\r\n"+
		"    </STATICVARIABLES>\r\n   </REQUESTDESC>\r\n   <REQUESTDATA>\r\n", report, escaped(b.Name))
	for _, one := range b.objects {
		if holds(one) {
			out.WriteString(one.text + "\r\n")
		}
	}
	out.WriteString("   </REQUESTDATA>\r\n  </IMPORTDATA>\r\n </BODY>\r\n</ENVELOPE>\r\n")
	return out.String()
}

// booksFrom is the first day of the financial year (April's) of the oldest voucher.
func (b *books) booksFrom() string {
	first := ""
	for _, one := range b.objects {
		if one.day != "" && (first == "" || one.day < first) {
			first = one.day
		}
	}
	on, err := time.Parse("20060102", first)
	if err != nil {
		return ""
	}
	if on.Month() < time.April {
		on = on.AddDate(-1, 0, 0)
	}
	return fmt.Sprintf("%d0401", on.Year())
}

var (
	message = regexp.MustCompile(`(?s)<TALLYMESSAGE[^>]*>\s*<([A-Z.]+)[\s>].*?</TALLYMESSAGE>`)
	dated   = regexp.MustCompile(`<DATE[^>]*>(\d{8})</DATE>`)
)

// read reads the folder again when a file in it has changed.
func (b *books) read() error {
	names, err := filepath.Glob(filepath.Join(b.Folder, "*.xml"))
	if err != nil {
		return err
	}
	if len(names) == 0 {
		return fmt.Errorf("%s: %w", b.Folder, fs.ErrNotExist)
	}
	slices.Sort(names)
	var files strings.Builder
	for _, name := range names {
		about, err := os.Stat(name)
		if err != nil {
			return err
		}
		fmt.Fprintln(&files, name, about.Size(), about.ModTime().UnixNano())
	}
	if files.String() == b.files {
		return nil
	}
	var objects []object
	masters, vouchers := b.masters, b.vouchers
	for _, name := range names {
		data, err := os.ReadFile(name) //nolint:gosec // the folder it was given
		if err != nil {
			return err
		}
		text, _ := narrow(data)
		for _, found := range message.FindAllStringSubmatch(text, -1) {
			one := object{element: found[1], text: found[0]}
			if one.element == "VOUCHER" {
				vouchers++
				if on := dated.FindStringSubmatch(one.text); on != nil {
					one.day = on[1]
				}
			} else {
				masters++
			}
			objects = append(objects, one)
		}
	}
	b.files, b.objects, b.masters, b.vouchers = files.String(), objects, masters, vouchers
	return nil
}

func escaped(text string) string {
	var out strings.Builder
	_ = xml.EscapeText(&out, []byte(text)) // a Builder takes everything
	return out.String()
}

// narrow is text in UTF-8, and whether it was in UTF-16.
func narrow(data []byte) (string, bool) {
	if marked, ok := bytes.CutPrefix(data, []byte("\xff\xfe")); ok {
		data = marked
	} else if len(data) < 2 || data[1] != 0 {
		return string(bytes.TrimPrefix(data, []byte("\xef\xbb\xbf"))), false
	}
	units := make([]uint16, len(data)/2)
	for i := range units {
		units[i] = binary.LittleEndian.Uint16(data[2*i:])
	}
	return string(utf16.Decode(units)), true
}

func widen(text string) []byte {
	units := utf16.Encode([]rune(text))
	out := make([]byte, 0, 2*len(units))
	for _, unit := range units {
		out = binary.LittleEndian.AppendUint16(out, unit)
	}
	return out
}
