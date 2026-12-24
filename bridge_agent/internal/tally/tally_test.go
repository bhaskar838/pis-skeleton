package tally

import (
	"bytes"
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"google.golang.org/protobuf/proto"

	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/tallysim"
	"dcs-pis.app/bridge/agent/internal/work"
	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/protocol/jsonlog"
)

const (
	arjun   = "Arjun Traders"
	branch  = "Arjun Traders & Sons (पुणे)"
	exports = "../../../fixtures/corpus/c_arjun_traders" // what Tally exported, of three financial years
)

// kept is an Output that keeps what it gets in memory.
type kept struct {
	parts []*bridgev1.Part
	texts []string
	rest  func() error
	full  error
}

func (k *kept) Part(part *bridgev1.Part, write func(io.Writer) error) error {
	var text bytes.Buffer
	if err := write(&text); err != nil {
		return err
	}
	if k.full != nil {
		return k.full
	}
	k.parts, k.texts = append(k.parts, part), append(k.texts, plain(text.Bytes()))
	return nil
}

func (k *kept) Rest() error {
	if k.rest == nil {
		return nil
	}
	return k.rest()
}

func plain(text []byte) string {
	decoded, _ := encodingOf(text, "").NewDecoder().Bytes(text)
	return string(decoded)
}

func adapter(t *testing.T) *Tally {
	t.Helper()
	it := New(jsonlog.New(io.Discard, "test", slog.LevelInfo))
	it.breath = 0
	return it
}

// at offers the Tally that handler plays.
func at(t *testing.T, handler http.Handler) settings.Resource {
	t.Helper()
	server := httptest.NewServer(handler)
	t.Cleanup(server.Close)
	where, err := netip.ParseAddrPort(server.Listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	resource, err := adapter(t).Offer(map[string]string{
		"computer": where.Addr().String(), "port": server.URL[strings.LastIndex(server.URL, ":")+1:],
	})
	if err != nil {
		t.Fatal(err)
	}
	return resource
}

func simulated(t *testing.T, names ...string) *tallysim.Server {
	t.Helper()
	sim := &tallysim.Server{}
	for _, name := range names {
		if err := sim.Open(tallysim.Company{Name: name, Folder: exports}); err != nil {
			t.Fatal(err)
		}
	}
	return sim
}

func named(name string) *bridgev1.TallyCompanyRef {
	return &bridgev1.TallyCompanyRef{Guid: tallysim.GUID(name), Name: name}
}

func days(first, last string) *bridgev1.DateRange {
	return &bridgev1.DateRange{FirstDay: first, LastDay: last}
}

func exporting(spec *bridgev1.ExportTally) *bridgev1.Job {
	if spec.MonthsPerExport == 0 {
		spec.MonthsPerExport = 1
	}
	return &bridgev1.Job{Spec: &bridgev1.Job_ExportTally{ExportTally: spec}}
}

func reason(err error) bridgev1.JobReason {
	var failure *work.Failure
	if errors.As(err, &failure) {
		return failure.Reason
	}
	return bridgev1.JobReason_JOB_REASON_UNSPECIFIED
}

func TestTheCompaniesThatAreOpen(t *testing.T) {
	resource := at(t, simulated(t, arjun, branch))
	job := &bridgev1.Job{Spec: &bridgev1.Job_ListTallyCompanies{ListTallyCompanies: &bridgev1.ListTallyCompanies{}}}
	if !adapter(t).Takes(job) || adapter(t).Takes(&bridgev1.Job{Spec: &bridgev1.Job_ReadTable{}}) {
		t.Error("it takes Tally's jobs and no others")
	}
	end, err := adapter(t).Do(t.Context(), resource, job, &kept{})
	if err != nil {
		t.Fatal(err)
	}
	ids := &bridgev1.TallyAlterationIds{Masters: 13, Vouchers: 90}
	want := &bridgev1.TallyCompanies{Companies: []*bridgev1.TallyCompany{
		{Company: named(arjun), BooksFrom: "2022-04-01", AlterationIds: ids},
		{Company: named(branch), BooksFrom: "2022-04-01", AlterationIds: ids},
	}}
	if !proto.Equal(end.GetTallyCompanies(), want) || end.GetOutcome() != bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED {
		t.Errorf("%v", end)
	}
}

func TestThreeFinancialYears(t *testing.T) {
	sim := simulated(t, arjun, branch)
	resource, out := at(t, sim), &kept{}
	rests := 0
	out.rest = func() error { rests++; return nil }
	end, err := adapter(t).Do(t.Context(), resource, exporting(&bridgev1.ExportTally{
		Company: named(branch), Masters: []bridgev1.TallyMaster{bridgev1.TallyMaster_TALLY_MASTER_LEDGERS},
		DayBook: []*bridgev1.DateRange{days("2022-04-01", "2025-03-31")},
	}), out)
	if err != nil || end.GetOutcome() != bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED || end.GetTallyExported().GetAlterationIds().GetVouchers() != 90 {
		t.Fatalf("%v, %v", end, err)
	}
	if len(out.parts) != 35 || rests != 37 { // the ledgers and 36 months, two of them without a voucher
		t.Fatalf("%d parts, %d rests", len(out.parts), rests)
	}
	if out.parts[0].GetTallyExport().GetMasters() != bridgev1.TallyMaster_TALLY_MASTER_LEDGERS ||
		strings.Count(out.texts[0], "<LEDGER ") != 13 {
		t.Errorf("the ledgers: %v", out.parts[0])
	}
	if first := out.parts[1].GetTallyExport().GetDayBook(); !proto.Equal(first, days("2022-04-01", "2022-04-30")) {
		t.Errorf("the first month: %v", first)
	}
	if last := out.parts[34].GetTallyExport().GetDayBook(); !proto.Equal(last, days("2025-03-01", "2025-03-31")) {
		t.Errorf("the last month: %v", last)
	}
	vouchers := 0
	for i, text := range out.texts {
		vouchers += strings.Count(text, "<VOUCHER ")
		if !strings.Contains(text, "<SVCURRENTCOMPANY>Arjun Traders &amp; Sons (पुणे)</SVCURRENTCOMPANY>") {
			t.Errorf("part %d is about another company", i)
		}
	}
	if vouchers != 90 {
		t.Errorf("%d vouchers", vouchers)
	}
	if asked, overlaps := sim.Asked(); overlaps > 0 || asked[2] != "companies" || asked[3] != "Day Book 1-Apr-2022 to 30-Apr-2022" {
		t.Errorf("%d questions while Tally was busy; %q", overlaps, asked[:4])
	}
}

func TestOnlyWhatHasChanged(t *testing.T) {
	folder := t.TempDir()
	book, err := os.ReadFile(filepath.Join(exports, "tally_daybook_fy2024-25.xml"))
	if err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(folder, "daybook.xml")
	if err := os.WriteFile(file, book, 0o600); err != nil {
		t.Fatal(err)
	}
	sim, err := tallysim.New(tallysim.Company{Name: arjun, Folder: folder})
	if err != nil {
		t.Fatal(err)
	}
	resource, spec := at(t, sim), &bridgev1.ExportTally{Company: named(arjun), DayBook: []*bridgev1.DateRange{days("2024-04-01", "2024-06-30")}, MonthsPerExport: 3}
	do := func() (*bridgev1.JobFinished, *kept) {
		t.Helper()
		out := &kept{}
		end, err := adapter(t).Do(t.Context(), resource, exporting(spec), out)
		if err != nil {
			t.Fatal(err)
		}
		return end, out
	}
	first, out := do()
	if len(out.parts) != 1 || first.GetOutcome() != bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED {
		t.Fatalf("%v", first)
	}
	spec.UnlessUnchanged = first.GetTallyExported().GetAlterationIds()
	if again, out := do(); len(out.parts) != 0 || again.GetOutcome() != bridgev1.JobOutcome_JOB_OUTCOME_UNCHANGED ||
		!proto.Equal(again.GetTallyExported(), first.GetTallyExported()) {
		t.Errorf("nothing changed: %v", again)
	}
	if err := os.Chtimes(file, time.Now(), time.Now().Add(time.Minute)); err != nil {
		t.Fatal(err)
	}
	if edited, out := do(); len(out.parts) != 1 || edited.GetTallyExported().GetAlterationIds().GetVouchers() <= 30 {
		t.Errorf("something changed: %v", edited)
	}
}

func TestNothingOfAKind(t *testing.T) {
	out := &kept{}
	end, err := adapter(t).Do(t.Context(), at(t, simulated(t, arjun)), exporting(&bridgev1.ExportTally{
		Company: named(arjun), Masters: []bridgev1.TallyMaster{bridgev1.TallyMaster_TALLY_MASTER_GODOWNS},
		DayBook: []*bridgev1.DateRange{days("2019-01-01", "2019-03-31")},
	}), out)
	if err != nil || end.GetOutcome() != bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED || len(out.parts) != 0 {
		t.Errorf("%v, %v, %d parts", end, err, len(out.parts))
	}
}

func TestACompanyThatIsNotOpen(t *testing.T) {
	sim := simulated(t, arjun, branch)
	resource := at(t, sim)
	year := []*bridgev1.DateRange{days("2024-04-01", "2025-03-31")}
	_, err := adapter(t).Do(t.Context(), resource, exporting(&bridgev1.ExportTally{Company: named("Another"), DayBook: year}), &kept{})
	if reason(err) != bridgev1.JobReason_JOB_REASON_COMPANY_NOT_LOADED {
		t.Errorf("never opened: %v", err)
	}
	// its owner closes it while it is read
	out, rests := &kept{}, 0
	out.rest = func() error {
		if rests++; rests == 3 {
			sim.Close(branch)
		}
		return nil
	}
	end, err := adapter(t).Do(t.Context(), resource, exporting(&bridgev1.ExportTally{Company: named(branch), DayBook: year}), out)
	if err != nil || end.GetOutcome() != bridgev1.JobOutcome_JOB_OUTCOME_PARTIAL ||
		end.GetReason() != bridgev1.JobReason_JOB_REASON_COMPANY_NOT_LOADED || len(out.parts) != 2 {
		t.Errorf("closed meanwhile: %v, %v, %d parts", end, err, len(out.parts))
	}
}

func TestWhichCompanyIsMeant(t *testing.T) {
	one := func(guid, name string) *bridgev1.TallyCompany {
		return &bridgev1.TallyCompany{Company: &bridgev1.TallyCompanyRef{Guid: guid, Name: name}}
	}
	for name, it := range map[string]struct {
		open []*bridgev1.TallyCompany
		want string
		why  bridgev1.JobReason
	}{
		"by its GUID, whatever it is called now": {[]*bridgev1.TallyCompany{one("a", "Old"), one("b", "New")}, "New", 0},
		"a copy beside it":                       {[]*bridgev1.TallyCompany{one("b", "Copy"), one("b", "Books")}, "Books", 0},
		"another of the same name": {
			[]*bridgev1.TallyCompany{one("b", "Books"), one("a", "books")}, "", bridgev1.JobReason_JOB_REASON_SOURCE_ERROR,
		},
		"not open": {[]*bridgev1.TallyCompany{one("a", "Books")}, "", bridgev1.JobReason_JOB_REASON_COMPANY_NOT_LOADED},
	} {
		t.Run(name, func(t *testing.T) {
			found, err := find(it.open, &bridgev1.TallyCompanyRef{Guid: "b", Name: "Books"})
			if found.GetCompany().GetName() != it.want || reason(told(err)) != it.why {
				t.Errorf("%v, %v", found, err)
			}
		})
	}
}

// instead answers every export with what a test says, and the rest as the simulator does.
func instead(sim http.Handler, export func(w http.ResponseWriter, question string)) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		question := plain(body)
		if strings.Contains(question, "<TYPE>Data</TYPE>") {
			export(w, question)
			return
		}
		again := r.Clone(r.Context())
		again.Body = io.NopCloser(bytes.NewReader(body))
		sim.ServeHTTP(w, again)
	})
}

func april(messages string) string {
	return "<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER><BODY><DATA>" + messages + "</DATA></BODY></ENVELOPE>"
}

func voucher(day string) string {
	return `<TALLYMESSAGE xmlns:UDF="TallyUDF"><VOUCHER VCHTYPE="Sales"><DATE>` + day + `</DATE></VOUCHER></TALLYMESSAGE>`
}

func TestWhatTallyMayAnswer(t *testing.T) {
	const bad = bridgev1.JobReason_JOB_REASON_SOURCE_ERROR
	for name, it := range map[string]struct {
		answer string
		parts  int
		why    bridgev1.JobReason
	}{
		"the documented envelope": {april(voucher("20240401") + voucher("20240430")), 1, 0},
		"its own marks": {
			april(`<TALLYMESSAGE><VOUCHER><DATE>20240402</DATE><GSTREGISTRATION TAXTYPE="&#4; Any&#x4;">&#4; Applicable` + "\x04" +
				` &amp; &#2309;</GSTREGISTRATION><UDF:_UDF_7.LIST DESC="` + "`x`" + `">&nbsp;</UDF:_UDF_7.LIST></VOUCHER></TALLYMESSAGE>`), 1, 0,
		},
		"the company beside the vouchers": {april(voucher("20240401") + `<TALLYMESSAGE><COMPANY><X/></COMPANY></TALLYMESSAGE>`), 1, 0},
		"a month without vouchers":        {april(`<TALLYMESSAGE><COMPANY><X/></COMPANY></TALLYMESSAGE>`), 0, 0},
		"an empty envelope":               {"<ENVELOPE></ENVELOPE>", 0, 0},
		"an error": {
			"<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>0</STATUS></HEADER><BODY><DATA>DESC not found</DATA></BODY></ENVELOPE>", 0, bad,
		},
		"a line error":                {april("<LINEERROR>No such report</LINEERROR>"), 0, bad},
		"not understood":              {"<RESPONSE>Unknown Request, cannot be processed</RESPONSE>", 0, bad},
		"nothing at all":              {"", 0, bad},
		"another program's page":      {"<!DOCTYPE html><html><body>It works!</body></html>", 0, bad},
		"cut short":                   {strings.TrimSuffix(april(voucher("20240401")), "</BODY></ENVELOPE>"), 0, bad},
		"cut within a tag":            {april(voucher("20240401"))[:150], 0, bad},
		"ends that do not match":      {april("<A><B></A></B>"), 0, bad},
		"two answers":                 {april("") + april(""), 0, bad},
		"today's vouchers instead":    {april(voucher("20240415") + voucher("20250601")), 0, bad},
		"another report":              {april(`<TALLYMESSAGE><LEDGER NAME="Cash"></LEDGER></TALLYMESSAGE>`), 0, bad},
		"the current company instead": {"<ENVELOPE><SVCURRENTCOMPANY>Another</SVCURRENTCOMPANY>" + voucher("20240401") + "</ENVELOPE>", 0, bad},
		"nested without end":          {strings.Repeat("<ENVELOPE>", 1000), 0, bad},
	} {
		t.Run(name, func(t *testing.T) {
			for _, encoded := range [][]byte{[]byte(it.answer), wide(it.answer), append([]byte("\xff\xfe"), wide(it.answer)...)} {
				resource := at(t, instead(simulated(t, arjun), func(w http.ResponseWriter, _ string) { _, _ = w.Write(encoded) }))
				out := &kept{}
				end, err := adapter(t).Do(t.Context(), resource, exporting(&bridgev1.ExportTally{
					Company: named(arjun), DayBook: []*bridgev1.DateRange{days("2024-04-01", "2024-04-30")},
				}), out)
				if reason(err) != it.why || len(out.parts) != it.parts || err == nil && end.GetOutcome() != bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED {
					t.Errorf("%v, %v, %d parts", end, err, len(out.parts))
				}
				if it.parts == 1 && out.texts[0] != strings.TrimPrefix(it.answer, "\ufeff") {
					t.Errorf("not as Tally sent it: %q", out.texts[0])
				}
			}
		})
	}
}

func TestOneMonthThatCannotBeRead(t *testing.T) {
	sim := simulated(t, arjun)
	resource, out := at(t, instead(sim, func(w http.ResponseWriter, question string) {
		if strings.Contains(question, "1-May-2024") {
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		request := httptest.NewRequestWithContext(t.Context(), http.MethodPost, "/", strings.NewReader(question))
		sim.ServeHTTP(w, request)
	})), &kept{}
	end, err := adapter(t).Do(t.Context(), resource, exporting(&bridgev1.ExportTally{
		Company: named(arjun), DayBook: []*bridgev1.DateRange{days("2024-04-15", "2024-07-10")},
	}), out)
	if err != nil || end.GetOutcome() != bridgev1.JobOutcome_JOB_OUTCOME_PARTIAL || end.GetReason() != bridgev1.JobReason_JOB_REASON_SOURCE_ERROR {
		t.Fatalf("%v, %v", end, err)
	}
	var read []string
	for _, part := range out.parts {
		read = append(read, part.GetTallyExport().GetDayBook().GetFirstDay()+" "+part.GetTallyExport().GetDayBook().GetLastDay())
	}
	if want := []string{"2024-04-15 2024-04-30", "2024-06-01 2024-06-30", "2024-07-01 2024-07-10"}; !slices.Equal(read, want) {
		t.Errorf("%q", read)
	}
}

func TestATallyThatDoesNotAnswer(t *testing.T) {
	spec := exporting(&bridgev1.ExportTally{Company: named(arjun), DayBook: []*bridgev1.DateRange{days("2024-04-01", "2024-06-30")}})
	t.Run("in time", func(t *testing.T) {
		asked, over := 0, make(chan struct{})
		defer close(over)
		resource := at(t, instead(simulated(t, arjun), func(w http.ResponseWriter, _ string) {
			asked++
			_, _ = io.WriteString(w, "<ENVELOPE>")
			_ = http.NewResponseController(w).Flush()
			<-over
		}))
		it := adapter(t)
		it.client = newClient(100 * time.Millisecond)
		if _, err := it.Do(t.Context(), resource, spec, &kept{}); reason(err) != bridgev1.JobReason_JOB_REASON_TIMED_OUT || asked != 1 {
			t.Errorf("%v after %d questions", err, asked)
		}
	})
	t.Run("a small question", func(t *testing.T) {
		over := make(chan struct{})
		defer close(over)
		resource := at(t, http.HandlerFunc(func(http.ResponseWriter, *http.Request) { <-over }))
		it := adapter(t)
		it.listing = 100 * time.Millisecond
		if _, err := it.Do(t.Context(), resource, spec, &kept{}); reason(err) != bridgev1.JobReason_JOB_REASON_TIMED_OUT {
			t.Errorf("%v", err)
		}
	})
	t.Run("at all", func(t *testing.T) {
		server := httptest.NewServer(http.NotFoundHandler())
		server.Close()
		resource, err := adapter(t).Offer(map[string]string{"computer": "127.0.0.1", "port": server.URL[strings.LastIndex(server.URL, ":")+1:]})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := adapter(t).Do(t.Context(), resource, spec, &kept{}); reason(err) != bridgev1.JobReason_JOB_REASON_UNREACHABLE {
			t.Errorf("%v", err)
		}
		if state := adapter(t).Look(t.Context(), resource); state != bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE {
			t.Errorf("%v", state)
		}
	})
}

func TestWhatStopsAJob(t *testing.T) {
	spec := exporting(&bridgev1.ExportTally{Company: named(arjun), DayBook: []*bridgev1.DateRange{days("2024-04-01", "2024-06-30")}})
	stopped := errors.New("stopped")
	resource := at(t, simulated(t, arjun))
	t.Run("the office opens and closes too late", func(t *testing.T) {
		if _, err := adapter(t).Do(t.Context(), resource, spec, &kept{rest: func() error { return stopped }}); !errors.Is(err, stopped) {
			t.Errorf("%v", err)
		}
	})
	t.Run("the spool", func(t *testing.T) {
		if _, err := adapter(t).Do(t.Context(), resource, spec, &kept{full: stopped}); !errors.Is(err, stopped) {
			t.Errorf("%v", err)
		}
	})
	t.Run("its owner, during an export", func(t *testing.T) {
		ctx, stop := context.WithCancelCause(t.Context())
		over := make(chan struct{})
		defer close(over)
		busy := at(t, instead(simulated(t, arjun), func(http.ResponseWriter, string) { stop(stopped); <-over }))
		if _, err := adapter(t).Do(ctx, busy, spec, &kept{}); !errors.Is(err, stopped) {
			t.Errorf("%v", err)
		}
	})
	t.Run("days that are none", func(t *testing.T) {
		wrong := exporting(&bridgev1.ExportTally{Company: named(arjun), DayBook: []*bridgev1.DateRange{days("2024-02-30", "2024-06-30")}})
		if _, err := adapter(t).Do(t.Context(), resource, wrong, &kept{}); reason(err) != bridgev1.JobReason_JOB_REASON_NOT_VALID {
			t.Errorf("%v", err)
		}
		wrong = exporting(&bridgev1.ExportTally{Company: named(arjun), DayBook: []*bridgev1.DateRange{days("1000-01-01", "2999-12-31")}})
		if _, err := adapter(t).Do(t.Context(), resource, wrong, &kept{}); reason(err) != bridgev1.JobReason_JOB_REASON_NOT_VALID {
			t.Errorf("%v", err)
		}
	})
}

// Two resources may be one Tally, and it does one thing at a time.
func TestOneQuestionAtATime(t *testing.T) {
	sim := simulated(t, arjun)
	sim.Delay = 20 * time.Millisecond
	resource, it := at(t, sim), adapter(t)
	first := make(chan error, 2)
	for range 2 {
		go func() {
			_, err := it.Do(t.Context(), resource, exporting(&bridgev1.ExportTally{
				Company: named(arjun), DayBook: []*bridgev1.DateRange{days("2024-04-01", "2024-09-30")},
			}), &kept{})
			first <- err
		}()
	}
	for len(first) < 1 {
		if state := it.Look(t.Context(), resource); state != bridgev1.ResourceState_RESOURCE_STATE_READY {
			t.Fatalf("%v", state)
		}
	}
	if err := errors.Join(<-first, <-first); err != nil {
		t.Error(err)
	}
	if asked, overlaps := sim.Asked(); overlaps > 0 || len(asked) != 26 {
		t.Errorf("%d questions, %d while it was busy", len(asked), overlaps)
	}
}

func TestLook(t *testing.T) {
	ready := bridgev1.ResourceState_RESOURCE_STATE_READY
	if state := adapter(t).Look(t.Context(), at(t, simulated(t))); state != ready {
		t.Errorf("Tally without a company: %v", state)
	}
	another := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = io.WriteString(w, "<html>It works!</html>") })
	if state := adapter(t).Look(t.Context(), at(t, another)); state != bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE {
		t.Errorf("another program: %v", state)
	}
}

func TestWhatAnOwnerTypes(t *testing.T) {
	for typed, want := range map[[2]string]string{
		{"", ""}:                     "localhost:9000",
		{" 192.168.1.20 ", " 9001 "}: "192.168.1.20:9001",
		{"ACCOUNTS-PC", "9000"}:      "ACCOUNTS-PC:9000",
		{"::1", "9000"}:              "[::1]:9000",
	} {
		resource, err := adapter(t).Offer(map[string]string{"computer": typed[0], "port": typed[1]})
		if err != nil || adapter(t).Place(resource) != want {
			t.Errorf("%q: %q, %v", typed, adapter(t).Place(resource), err)
		}
	}
	for _, typed := range [][2]string{
		{"8.8.8.8", "9000"}, {"http://localhost", "9000"}, {"localhost:9000", ""}, {"a b", ""}, {"localhost", "0"}, {"localhost", "nine"},
		{"localhost", "65536"}, {"user@host", ""},
	} {
		_, err := adapter(t).Offer(map[string]string{"computer": typed[0], "port": typed[1]})
		var wrong *settings.Invalid
		if !errors.As(err, &wrong) {
			t.Errorf("%q: %v", typed, err)
		}
	}
	for _, field := range adapter(t).Form().Fields {
		if field.Secret || field.Default == "" {
			t.Errorf("%v", field)
		}
	}
}

// A name is looked up when it is used: it may lead anywhere by then.
func TestOnlyTheOfficesOwnNetwork(t *testing.T) {
	for address, want := range map[string]bool{
		"127.0.0.1": true, "::1": true, "10.1.2.3": true, "172.20.0.1": true, "192.168.0.9": true, "fd00::1": true, "fe80::1": true,
		"169.254.9.9": true, "100.100.1.1": true, "::ffff:10.0.0.1": true,
		"8.8.8.8": false, "172.32.0.1": false, "100.128.0.1": false, "2606:4700::1111": false, "0.0.0.0": false, "::ffff:8.8.8.8": false,
	} {
		if near(netip.MustParseAddr(address)) != want {
			t.Errorf("%s", address)
		}
	}
	_, err := newClient(time.Second).ask(t.Context(), "203.0.113.9:9000", companiesRequest)
	if !errors.Is(err, errFar) || reason(told(err)) != bridgev1.JobReason_JOB_REASON_UNREACHABLE {
		t.Errorf("%v", err)
	}
}

func TestDaysAreCutWhereMonthsEnd(t *testing.T) {
	for _, it := range []struct {
		first, last string
		months      uint32
		want        []string
	}{
		{"2024-01-31", "2024-03-01", 1, []string{"2024-01-31 2024-01-31", "2024-02-01 2024-02-29", "2024-03-01 2024-03-01"}},
		{"2024-04-01", "2025-03-31", 6, []string{"2024-04-01 2024-09-30", "2024-10-01 2025-03-31"}},
		{"2024-12-05", "2024-12-05", 12, []string{"2024-12-05 2024-12-05"}},
	} {
		all, err := exportsOf(&bridgev1.ExportTally{DayBook: []*bridgev1.DateRange{days(it.first, it.last)}, MonthsPerExport: it.months})
		if err != nil {
			t.Fatal(err)
		}
		var cut []string
		for _, one := range all {
			cut = append(cut, one.first.Format(isoDay)+" "+one.last.Format(isoDay))
			if err := protocol.Check(one.part().GetTallyExport()); err != nil {
				t.Error(err)
			}
		}
		if !slices.Equal(cut, it.want) {
			t.Errorf("%q", cut)
		}
	}
}

func TestEveryKindOfMasterHasItsReport(t *testing.T) {
	for number, name := range bridgev1.TallyMaster_name {
		if _, ok := masters[bridgev1.TallyMaster(number)]; ok != (number != 0) {
			t.Error(name)
		}
	}
	if request := (export{masters: bridgev1.TallyMaster_TALLY_MASTER_STOCK_ITEMS}).request("A & <B>"); !strings.Contains(request,
		"<SVCURRENTCOMPANY>A &amp; &lt;B&gt;</SVCURRENTCOMPANY>") || !strings.Contains(request, "<ACCOUNTTYPE>Stock Items</ACCOUNTTYPE>") {
		t.Error(request)
	}
}

func TestEncodings(t *testing.T) {
	const text = "<ENVELOPE><SVCURRENTCOMPANY>Café</SVCURRENTCOMPANY></ENVELOPE>"
	big := wide(text)
	for i := 0; i < len(big); i += 2 {
		big[i], big[i+1] = big[i+1], big[i]
	}
	for name, it := range map[string]struct {
		text    []byte
		charset string
	}{
		"UTF-8":                  {[]byte(text), "utf-8"},
		"UTF-8 with a mark":      {[]byte("\ufeff" + text), ""},
		"UTF-16, whatever it is": {wide(text), "utf-8"},
		"UTF-16, high byte":      {big, ""},
		"an old Windows's":       {bytes.ReplaceAll([]byte(text), []byte("é"), []byte{0xE9}), "Windows-1252"},
	} {
		found, err := readExport(bytes.NewReader(it.text), it.charset, export{})
		if err != nil || found.company != "Café" {
			t.Errorf("%s: %q, %v", name, found.company, err)
		}
	}
}

// Whatever answers at that port, reading it ends, and says at most that it is no answer.
func FuzzAnswer(f *testing.F) {
	for _, text := range []string{april(voucher("20240401")), "<ENVELOPE>&#4;&#x10FFFF;&#99999999999;&;", "\xff\xfe<\x00", "\x00<", ""} {
		f.Add([]byte(text))
	}
	f.Fuzz(func(t *testing.T, text []byte) {
		var bad *trouble
		if _, err := readExport(bytes.NewReader(text), "", export{}); err != nil && !errors.As(err, &bad) {
			t.Errorf("%T: %v", err, err)
		}
		if _, err := readCompanies(bytes.NewReader(text), ""); err != nil && !errors.As(err, &bad) {
			t.Errorf("%T: %v", err, err)
		}
	})
}
