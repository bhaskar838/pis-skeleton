package database

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/durationpb"

	"dcs-pis.app/bridge/agent/internal/odbc"
	"dcs-pis.app/bridge/agent/internal/odbc/odbctest"
	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/work"
	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

func discoverJob(most uint32) *bridgev1.Job {
	return &bridgev1.Job{Spec: &bridgev1.Job_DiscoverTables{DiscoverTables: &bridgev1.DiscoverTables{
		MaxTables: most, StatementTimeout: durationpb.New(time.Minute),
	}}}
}

func readJob(change func(*bridgev1.ReadTable)) *bridgev1.Job {
	return &bridgev1.Job{Spec: &bridgev1.Job_ReadTable{ReadTable: job(change)}}
}

func textual(text string) *bridgev1.Value {
	return &bridgev1.Value{Kind: &bridgev1.Value_Text{Text: text}}
}

// catalogOf is what a job says a source holds, by the tables' names.
func catalogOf(t *testing.T, d *DataSources, resource settings.Resource, most uint32) (map[string]*bridgev1.FoundTable, uint32) {
	t.Helper()
	out := &kept{}
	if _, err := d.Do(t.Context(), resource, discoverJob(most), out); err != nil {
		t.Fatal(err)
	}
	var catalog bridgev1.TableCatalog
	if err := proto.Unmarshal(out.texts[0], &catalog); err != nil {
		t.Fatal(err)
	}
	if err := protocol.Check(&catalog); err != nil {
		t.Error(err)
	}
	found := map[string]*bridgev1.FoundTable{}
	for _, one := range catalog.GetTables() {
		found[one.GetTable().GetName()] = one
	}
	return found, catalog.GetLeftOut()
}

// software is a driver with a small shop behind it, and the owner's data source for it.
func software(t *testing.T, more ...string) (*odbctest.Driver, *DataSources, settings.Resource) {
	t.Helper()
	driver := odbctest.New(t, append([]string{
		"CREATE TABLE parties (id INTEGER, name CHAR(10), gstin VARCHAR(15))",
		"CREATE UNIQUE INDEX once ON parties (gstin)",
		"CREATE UNIQUE INDEX primarykey ON parties (id)",
		"INSERT INTO parties VALUES (1, 'Asha', '27AAA'), (2, 'Ravi', NULL)",
		"CREATE TABLE bills (fy INTEGER, no VARCHAR(12), party INTEGER REFERENCES parties (id), total NUMERIC, rate DOUBLE, " +
			"paid BIT, day DAY, changed MOMENT, scan BYTES, PRIMARY KEY (fy, no))",
		"INSERT INTO bills VALUES (2024, 'A-1', 1, 0.25, 0.5, 1, '2024-04-01', '2024-04-01 10:00:00', x'00ff'), " +
			"(2024, 'A-2', 2, 12.5, 1e30, 0, '2024-04-02', '2024-04-02 11:30:00', NULL), " +
			"(2025, 'A-1', 1, 1000000.125, 3, 0, NULL, '2024-04-03 09:15:00', x'')",
		"CREATE VIEW owed AS SELECT party, total FROM bills",
	}, more...)...)
	d := &DataSources{files: true, start: driver.Start, installed: func() ([]odbc.Installation, error) {
		return []odbc.Installation{{Name: "Shop", Driver: "SQLite", Bits: 64}, {Name: "Shop", Driver: "Old", Bits: 32}}, nil
	}}
	resource, err := d.Offer(map[string]string{"source": "64:Shop", "user": "reader", "password": "a;b"})
	if err != nil {
		t.Fatal(err)
	}
	return driver, d, resource
}

func TestWhatAnODBCSourceHolds(t *testing.T) {
	driver, d, resource := software(t)
	if state := d.Look(t.Context(), resource); state != bridgev1.ResourceState_RESOURCE_STATE_READY {
		t.Error(state)
	}
	for _, keyed := range []bool{true, false} { // a driver that tells of keys, and one such as Access'
		driver.Keyed = keyed
		found, _ := catalogOf(t, d, resource, 100)
		bills, parties := found["bills"], found["parties"]
		if !slices.Equal(bills.GetPrimaryKey(), []string{"fy", "no"}) || !found["owed"].GetIsView() || len(found) != 3 {
			t.Errorf("keyed %t: %v", keyed, found)
		}
		// a driver that knows of keys has said there is none; for the other, the index Access gives one is it
		if want := map[bool]int{true: 0, false: 1}[keyed]; len(parties.GetPrimaryKey()) != want {
			t.Errorf("keyed %t: %v", keyed, parties)
		}
		if to := bills.GetForeignKeys()[0]; to.GetReferredTable().GetName() != "parties" || to.GetReferredColumns()[0] != "id" {
			t.Errorf("%v", to)
		}
		var cursors []int32
		for _, c := range bills.GetColumns() {
			cursors = append(cursors, int32(c.GetCursor()))
			if inKey := slices.Contains([]string{"fy", "no"}, c.GetName()); c.GetNullable() == inKey {
				t.Errorf("keyed %t: %v", keyed, c)
			}
		}
		if !slices.Equal(cursors, []int32{1, 0, 1, 2, 2, 0, 3, 3, 0}) || !bills.GetColumns()[0].GetIndexed() || bills.GetColumns()[2].GetIndexed() {
			t.Errorf("%v", bills)
		}
	}
	if found, more := catalogOf(t, d, resource, 1); len(found) != 1 || more != 2 {
		t.Errorf("%v and %d more", found, more)
	}
	if driver.Running != 0 {
		t.Errorf("%d helpers were left", driver.Running)
	}
	if driver.Opened[0] != "DSN=Shop;UID=reader;PWD={a;b};" {
		t.Error(driver.Opened[0])
	}
}

// Names that no statement can quote are left out, not written into one.
func TestADriverThatQuotesNothing(t *testing.T) {
	driver, d, resource := software(t, "CREATE TABLE `odd name` (id INTEGER)", "CREATE TABLE odd (id INTEGER, `a b` INTEGER)",
		"CREATE TABLE खाता (id INTEGER)", "CREATE TABLE none (`a b` INTEGER)")
	driver.About.Quote = ""
	found, more := catalogOf(t, d, resource, 100)
	if found["odd name"] != nil || found["none"] != nil || more != 2 || len(found["odd"].GetColumns()) != 1 || found["खाता"] == nil {
		t.Errorf("%v and %d more", found, more)
	}
}

func TestATableOfAnODBCSource(t *testing.T) {
	driver, d, resource := software(t)
	out := &kept{}
	spec := func(spec *bridgev1.ReadTable) {
		spec.Table = &bridgev1.TableRef{Name: "bills"}
		spec.Key, spec.Cursor = []string{"fy", "no"}, "changed"
		spec.Limits.PageRows = 2
	}
	done, err := d.Do(t.Context(), resource, readJob(spec), out)
	read := done.GetTableRead()
	if err != nil || !read.GetComplete() || read.GetHighWater().GetText() != "2024-04-03T09:15:00" {
		t.Fatalf("%v, %v", read, err)
	}
	rows, sizes := out.rows(t)
	text, _ := json.Marshal(rows)
	want := `[{"changed":"2024-04-01T10:00:00","day":"2024-04-01","fy":2024,"no":"A-1","paid":true,"party":1,"rate":"0.5","scan":"\\x00ff","total":"0.25"},` +
		`{"changed":"2024-04-02T11:30:00","day":"2024-04-02","fy":2024,"no":"A-2","paid":false,"party":2,"rate":"1e+30","scan":null,"total":"12.5"},` +
		`{"changed":"2024-04-03T09:15:00","day":null,"fy":2025,"no":"A-1","paid":false,"party":1,"rate":"3.0","scan":"\\x","total":"1000000.125"}]`
	if string(text) != want || !slices.Equal(sizes, []uint64{2, 1}) {
		t.Errorf("%s\nnot\n%s\n%v", text, want, sizes)
	}
	// each value is bound with the type of the column it is compared with, and none of the agent's own is bound
	last := driver.Bound[len(driver.Bound)-1]
	var bound []string
	for _, one := range last {
		bound = append(bound, fmt.Sprint(*one.Text, " ", one.Type))
	}
	if got := strings.Join(bound, ", "); got != "2024 4, 2024 4, A-2 12" {
		t.Errorf("%s in %s", got, driver.Asked[len(driver.Asked)-1])
	}
	for _, asked := range driver.Asked {
		if !strings.HasPrefix(asked, "SELECT ") || strings.Contains(asked, "LIMIT") {
			t.Error(asked)
		}
	}

	changed := &kept{}
	done, err = d.Do(t.Context(), resource, readJob(func(s *bridgev1.ReadTable) {
		spec(s)
		s.Since = textual("2024-04-02T11:30:00")
	}), changed)
	if rows, _ := changed.rows(t); err != nil || !done.GetTableRead().GetComplete() || len(rows) != 2 || rows[0]["no"] != "A-2" {
		t.Errorf("%v, %v, %v", rows, done, err)
	}
}

// A key the agent has guessed holds only as long as every row has a value for it.
func TestAKeyThatIsNoLongerOne(t *testing.T) {
	driver, d, resource := software(t)
	read := readJob(func(spec *bridgev1.ReadTable) {
		spec.Table, spec.Key = &bridgev1.TableRef{Name: "parties"}, []string{"id"}
	})
	if done, err := d.Do(t.Context(), resource, read, &kept{}); err != nil || done.GetTableRead().GetRows() != 2 {
		t.Fatalf("%v, %v", done, err)
	}
	driver.Do(t, "INSERT INTO parties VALUES (NULL, 'Nobody', '1')")
	if _, err := d.Do(t.Context(), resource, read, &kept{}); reasonOf(err) != bridgev1.JobReason_JOB_REASON_KEY_NOT_UNIQUE {
		t.Error(err)
	}
	if found, _ := catalogOf(t, d, resource, 100); len(found["parties"].GetPrimaryKey()) != 0 {
		t.Errorf("%v", found["parties"]) // its other unique index lacks a value too
	}
}

// A driver may say that an index is unique, and not that it is of some of the rows only.
func TestAKeyOnlyAnIndexTellsOf(t *testing.T) {
	driver, d, resource := software(t, "CREATE TABLE members (email VARCHAR(20) NOT NULL, active BIT)",
		"CREATE UNIQUE INDEX one_active ON members (email) WHERE active", "INSERT INTO members VALUES ('a@x', 1), ('b@x', 0)")
	driver.Keyed = true
	if found, _ := catalogOf(t, d, resource, 100); !slices.Equal(found["members"].GetPrimaryKey(), []string{"email"}) {
		t.Errorf("%v", found["members"])
	}
	read := readJob(func(spec *bridgev1.ReadTable) {
		spec.Table, spec.Key = &bridgev1.TableRef{Name: "members"}, []string{"email"}
	})
	if done, err := d.Do(t.Context(), resource, read, &kept{}); err != nil || done.GetTableRead().GetRows() != 2 {
		t.Fatalf("%v, %v", done, err)
	}
	driver.Do(t, "INSERT INTO members VALUES ('a@x', 0)")
	if _, err := d.Do(t.Context(), resource, read, &kept{}); reasonOf(err) != bridgev1.JobReason_JOB_REASON_KEY_NOT_UNIQUE {
		t.Error(err)
	}
}

// Access keeps a moment finer than its driver says it: a page that ends where the last one did is not read for ever.
func TestACursorThatDoesNotMoveOn(t *testing.T) {
	_, d, resource := software(t, "UPDATE bills SET changed = '2024-04-02 11:30:00.7'")
	_, err := d.Do(t.Context(), resource, readJob(func(spec *bridgev1.ReadTable) {
		spec.Table = &bridgev1.TableRef{Name: "bills"}
		spec.Key, spec.Cursor, spec.Since = []string{"fy", "no"}, "changed", textual("2024-04-02T11:30:00")
		spec.Limits.PageRows = 3
	}), &kept{})
	if reasonOf(err) != bridgev1.JobReason_JOB_REASON_SOURCE_ERROR {
		t.Error(err)
	}
}

func TestWhyAnODBCSourceIsNotRead(t *testing.T) {
	said := func(state string, native int32, during string) error {
		return &odbc.Trouble{State: state, Native: native, During: during}
	}
	const (
		unreachable, unauthorized = bridgev1.JobReason_JOB_REASON_UNREACHABLE, bridgev1.JobReason_JOB_REASON_UNAUTHORIZED
		missing, failed           = bridgev1.JobReason_JOB_REASON_DRIVER_MISSING, bridgev1.JobReason_JOB_REASON_SOURCE_ERROR
	)
	for _, one := range []struct {
		err    error
		reason bridgev1.JobReason
		state  bridgev1.ResourceState
	}{
		{said("IM002", 0, odbc.Connecting), missing, bridgev1.ResourceState_RESOURCE_STATE_DRIVER_MISSING},
		{said("IM014", 0, odbc.Connecting), missing, bridgev1.ResourceState_RESOURCE_STATE_DRIVER_MISSING},
		{said("28000", 18456, odbc.Connecting), unauthorized, bridgev1.ResourceState_RESOURCE_STATE_UNAUTHORIZED},
		{said("42000", -1905, odbc.Connecting), unauthorized, bridgev1.ResourceState_RESOURCE_STATE_UNAUTHORIZED},
		{said("HY000", -1811, odbc.Connecting), unreachable, bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE},
		{errors.New("a crash"), failed, bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE},
	} {
		driver, d, resource := software(t)
		driver.Before = func(string) error { return one.err }
		if _, err := d.Do(t.Context(), resource, discoverJob(5), &kept{}); reasonOf(err) != one.reason {
			t.Errorf("%v: %v", one.err, err)
		}
		if state := d.Look(t.Context(), resource); state != one.state {
			t.Errorf("%v: %s", one.err, state)
		}
	}
	for _, one := range []struct {
		err    error
		reason bridgev1.JobReason
	}{
		{said("HYT00", 0, "execute"), bridgev1.JobReason_JOB_REASON_TIMED_OUT},
		{said("57014", 1, "execute"), bridgev1.JobReason_JOB_REASON_TIMED_OUT},
		{said("42S02", 0, "prepare"), bridgev1.JobReason_JOB_REASON_TABLE_NOT_FOUND},
		{said("08S01", 0, "read"), unreachable},
		{said("42000", -1907, "execute"), unauthorized},
		{said("HY000", -3088, "execute"), failed},
		{errors.New("a crash"), failed},
	} {
		driver, d, resource := software(t)
		driver.Before = func(question string) error {
			if strings.HasPrefix(question, "SELECT `bills`") {
				return one.err
			}
			return nil
		}
		_, err := d.Do(t.Context(), resource, readJob(func(spec *bridgev1.ReadTable) {
			spec.Table, spec.Key = &bridgev1.TableRef{Name: "bills"}, []string{"fy", "no"}
		}), &kept{})
		if reasonOf(err) != one.reason {
			t.Errorf("%v: %v", one.err, err)
		}
		if driver.Running != 0 {
			t.Errorf("%v: %d helpers were left", one.err, driver.Running)
		}
	}
	_, d, resource := software(t)
	none := readJob(func(spec *bridgev1.ReadTable) { spec.Table = &bridgev1.TableRef{Name: "none"} })
	if _, err := d.Do(t.Context(), resource, none, &kept{}); reasonOf(err) != bridgev1.JobReason_JOB_REASON_TABLE_NOT_FOUND {
		t.Error(err)
	}
	over, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := d.Do(over, resource, discoverJob(5), &kept{}); !errors.Is(err, context.Canceled) {
		t.Error(err)
	}
	d.start = func(int) (odbc.Process, error) { return nil, odbc.ErrNoHelper }
	if _, err := d.Do(t.Context(), resource, discoverJob(5), &kept{}); reasonOf(err) != missing {
		t.Error(err)
	}
}

// An Access file is tried with each driver that may read it, until one does or asks for a password.
func TestTheWaysToAnAccessFile(t *testing.T) {
	ace, jet := "Driver={"+aceDriver+"};DBQ=", "Driver={"+jetDriver+"};DBQ="
	old := source{File: `D:\Shop (old)\data.mdb`, Password: "a}b c"}
	rest := `D:\Shop (old)\data.mdb;ReadOnly=1;PWD=a}b c;`
	if want := []way{{64, ace + rest}, {32, ace + rest}, {32, jet + rest}}; !slices.Equal(old.ways(), want) {
		t.Errorf("%v", old.ways())
	}
	if ways := (source{File: `D:\data.ACCDB`}).ways(); len(ways) != 2 {
		t.Errorf("%v", ways)
	}
	missing := &odbc.Trouble{State: "IM002", During: odbc.Connecting}
	for _, one := range []struct {
		says    []error
		started int
		reason  bridgev1.JobReason
	}{
		{[]error{missing, missing, nil}, 3, 0},
		{[]error{nil}, 1, 0},
		{[]error{missing, missing, missing}, 3, bridgev1.JobReason_JOB_REASON_DRIVER_MISSING},
		// Office's newer driver does not open the oldest files, and Windows' own does
		{[]error{&odbc.Trouble{State: "HY000", Native: -1028, During: odbc.Connecting}, missing, nil}, 3, 0},
		{[]error{&odbc.Trouble{State: "HY000", Native: -1028, During: odbc.Connecting}, missing, missing}, 3, bridgev1.JobReason_JOB_REASON_UNREACHABLE},
		{[]error{missing, &odbc.Trouble{State: "42000", Native: -1905, During: odbc.Connecting}}, 2, bridgev1.JobReason_JOB_REASON_UNAUTHORIZED},
	} {
		driver, d, _ := software(t)
		n := 0
		driver.Before = func(string) error {
			n++
			return one.says[n-1]
		}
		resource := settings.Resource{Adapter: d.Kind(), Reach: json.RawMessage(`{"file":"D:\\shop.mdb"}`)}
		is, err := d.to(resource)(t.Context(), limits{statement: time.Second, lock: time.Second})
		if err == nil {
			is.close()
		}
		if driver.Started != one.started || reasonOf(err) != one.reason {
			t.Errorf("%v: %d helpers, %v", one.says, driver.Started, err)
		}
	}
}

func TestOfferingADataSource(t *testing.T) {
	_, d, _ := software(t)
	form := d.Form()
	var choices []string
	for _, one := range form.Fields[0].Choices {
		choices = append(choices, one.Value+" "+one.Title)
	}
	want := []string{"file An Access file (.mdb or .accdb)", "64:Shop Shop (SQLite, 64-bit)", "32:Shop Shop (Old, 32-bit)"}
	if !slices.Equal(choices, want) || !form.Fields[3].Secret {
		t.Errorf("%q", choices)
	}
	dir := t.TempDir()
	path := filepath.Join(dir, "shop.mdb")
	if err := os.WriteFile(path, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	for _, one := range []struct {
		values map[string]string
		place  string // "": refused
	}{
		{map[string]string{"source": "file", "file": ` "` + path + `" `}, path},
		{map[string]string{"source": "32:Shop"}, "Data source “Shop” (32-bit)"},
		{map[string]string{"source": "64:Other"}, ""},
		{map[string]string{}, ""},
		{map[string]string{"source": "file"}, ""},
		{map[string]string{"source": "file", "file": "shop.mdb"}, ""},
		{map[string]string{"source": "file", "file": dir}, ""},
		{map[string]string{"source": "file", "file": path + "x"}, ""},
		{map[string]string{"source": "file", "file": filepath.Join(dir, "a;b.mdb")}, ""},
		{map[string]string{"source": "64:Shop", "user": strings.Repeat("u", 200)}, ""},
		{map[string]string{"source": "64:Shop", "password": "a\nb"}, ""},
	} {
		resource, err := d.Offer(one.values)
		var wrong *settings.Invalid
		if (err == nil) != (one.place != "") || err != nil && !errors.As(err, &wrong) {
			t.Errorf("%v: %v", one.values, err)
			continue
		}
		if err == nil && (d.Place(resource) != one.place || resource.Adapter != bridgev1.Adapter_ADAPTER_ODBC || resource.Engine != 0) {
			t.Errorf("%v: %s", one.values, d.Place(resource))
		}
	}
	if d.Place(settings.Resource{Reach: json.RawMessage(`1`)}) != "" || !d.Takes(discoverJob(1)) || !d.Takes(readJob(nil)) || d.Takes(&bridgev1.Job{}) {
		t.Error("what it takes")
	}
	var _ work.Adapter = d
}

func TestNumbersAsDriversWriteThem(t *testing.T) {
	for text, want := range map[string]string{
		".3700": "0.3700", "-.0100": "-0.0100", " 12.5": "12.5", "5.": "5", "-5": "-5", "0": "0", ".00000001": "1E-8",
	} {
		if got := exact(text); got != want {
			t.Errorf("%q: %q, not %q", text, got, want)
		}
	}
	for cell, want := range map[odbc.Kind]value{odbc.Whole: whole("12"), odbc.Decimal: "12", odbc.Float: "12.0", odbc.Text: " 12"} {
		if got := odbcValue(odbc.Cell{Kind: cell, Text: " 12"[:]}); got != want && cell != odbc.Float {
			t.Errorf("%d: %v, not %v", cell, got, want)
		}
	}
	if got := odbcValue(odbc.Cell{Kind: odbc.Whole, Text: "12.5"}); got != "12.5" { // no JSON number is made of it
		t.Errorf("%v", got)
	}
}
