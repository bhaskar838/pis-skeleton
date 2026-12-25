package database

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"google.golang.org/protobuf/proto"

	"dcs-pis.app/bridge/agent/internal/odbc"
	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/update"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// Access files read with the drivers this computer has, each in a process of its own: a 64-bit one (Office's, which not
// every computer has) in this test's program, and the 32-bit ones, of which every Windows has one, in the program
// DCS_ODBC_HELPER32 names, `GOARCH=386 go build ./cmd/dcs-bridge-odbc`, as CI's Windows job makes it.
func TestMain(m *testing.M) {
	if len(os.Args) > 1 && os.Args[1] == "odbc" {
		if err := odbc.Serve(os.Stdin, os.Stdout); err != nil {
			os.Exit(1)
		}
		return
	}
	os.Exit(m.Run())
}

func access(t *testing.T) *DataSources {
	t.Helper()
	var carried []byte
	if path := os.Getenv("DCS_ODBC_HELPER32"); path != "" {
		var err error
		if carried, err = os.ReadFile(path); err != nil {
			t.Fatal(err)
		}
	}
	helpers, err := update.NewHelpers(t.TempDir(), carried, 32)
	if err != nil {
		t.Fatal(err)
	}
	return NewDataSources(helpers.Start)
}

// file is an Access file as an owner allows it. A test reads a copy: a driver writes a file of locks beside it.
func file(t *testing.T, d *DataSources, path, password string) settings.Resource {
	t.Helper()
	text, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	copied := filepath.Join(t.TempDir(), "of a = (test), "+filepath.Base(path))
	if err := os.WriteFile(copied, text, 0o600); err != nil {
		t.Fatal(err)
	}
	resource, err := d.Offer(map[string]string{"source": accessFile, "file": copied, "password": password})
	if err != nil {
		t.Fatal(err)
	}
	if d.Look(t.Context(), resource) == bridgev1.ResourceState_RESOURCE_STATE_DRIVER_MISSING {
		if os.Getenv("DCS_ODBC_HELPER32") != "" && filepath.Ext(path) == ".mdb" {
			t.Fatal("every Windows has a 32-bit driver for this file")
		}
		t.Skip("this computer has no driver for this file")
	}
	return resource
}

func within(t *testing.T) context.Context {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), 2*time.Minute)
	t.Cleanup(cancel)
	return ctx
}

func discovered(t *testing.T, d *DataSources, resource settings.Resource) map[string]*bridgev1.FoundTable {
	t.Helper()
	out := &kept{}
	if _, err := d.Do(within(t), resource, discoverJob(100), out); err != nil {
		t.Fatal(err)
	}
	var catalog bridgev1.TableCatalog
	if err := proto.Unmarshal(out.texts[0], &catalog); err != nil {
		t.Fatal(err)
	}
	found := map[string]*bridgev1.FoundTable{}
	for _, one := range catalog.GetTables() {
		found[one.GetTable().GetName()] = one
	}
	return found
}

func TestAnAccessFilesTables(t *testing.T) {
	d := access(t)
	resource := file(t, d, "testdata/shop.mdb", "")
	found := discovered(t, d, resource)
	for name, key := range map[string]string{
		"Parties": "PartyID", "Bills": "FY BillNo", "Loose": "", "Nothing": "ID", "BillsByParty": "",
	} {
		one := found[name]
		if one == nil {
			t.Errorf("%s is not found", name)
			continue
		}
		if got := strings.Join(one.GetPrimaryKey(), " "); got != key {
			t.Errorf("%s: the key is %q, not %q", name, got, key)
		}
		if one.GetIsView() != (name == "BillsByParty") || one.GetTable().GetNamespace() != "" {
			t.Errorf("%s: %v", name, one)
		}
		for _, c := range one.GetColumns() {
			if slices.Contains(one.GetPrimaryKey(), c.GetName()) && c.GetNullable() {
				t.Errorf("%s: a column of the key may be empty: %v", name, c)
			}
		}
	}
	if len(found) != 5 {
		t.Errorf("%d tables", len(found))
	}
	bills := found["Bills"]
	if bills.GetEstimatedRows() != 1200 {
		t.Errorf("%d rows", bills.GetEstimatedRows())
	}
	var kinds []string
	for _, c := range bills.GetColumns() {
		kinds = append(kinds, fmt.Sprintf("%s %s %d", c.GetName(), c.GetDeclaredType(), c.GetCursor()))
	}
	want := []string{
		"BillNo VARCHAR 0", "FY INTEGER 1", "PartyID INTEGER 1", "Total CURRENCY 2", "Rate DECIMAL 2", "BillDate DATETIME 3", "Paid BIT 0",
	}
	if !slices.Equal(kinds, want) {
		t.Errorf("%q", kinds)
	}
}

func TestAnAccessTableRowByRow(t *testing.T) {
	d := access(t)
	resource := file(t, d, "testdata/shop.mdb", "")
	job := readJob(func(spec *bridgev1.ReadTable) {
		spec.Table = &bridgev1.TableRef{Name: "Bills"}
		spec.Key, spec.Cursor = []string{"FY", "BillNo"}, "BillDate"
		spec.Limits.PageRows, spec.Limits.MaxRows = 700, 700
	})
	// a first job reads some of it, and the next goes on from there
	first := &kept{}
	done, err := d.Do(within(t), resource, job, first)
	if err != nil {
		t.Fatal(err)
	}
	read := done.GetTableRead()
	if read.GetComplete() || len(read.GetPosition()) != 2 || read.GetHighWater().GetText() != "2023-05-21T00:00:00" {
		t.Fatalf("%v", read)
	}
	job.GetReadTable().Position = read.GetPosition()
	rest := &kept{}
	if done, err = d.Do(within(t), resource, job, rest); err != nil || !done.GetTableRead().GetComplete() {
		t.Fatalf("%v, %v", done, err)
	}
	rows, _ := first.rows(t)
	more, _ := rest.rows(t)
	rows = append(rows, more...)
	seen := map[string]bool{}
	last := ""
	for _, row := range rows {
		key := fmt.Sprintf("%v %v", row["FY"], row["BillNo"])
		if seen[key] || key < last {
			t.Fatalf("%s comes again, or too late", key)
		}
		seen[key], last = true, key
	}
	if len(rows) != 1200 {
		t.Errorf("%d rows", len(rows))
	}
	text, _ := json.Marshal(rows[0])
	if string(text) != `{"BillDate":"2023-04-01T02:00:00","BillNo":"INV-00002","FY":2023,"Paid":false,"PartyID":3,"Rate":"18.125","Total":"2.0625"}` {
		t.Errorf("%s", text)
	}

	// only what changed since then
	changed := &kept{}
	job = readJob(func(spec *bridgev1.ReadTable) {
		spec.Table = &bridgev1.TableRef{Name: "Bills"}
		spec.Key, spec.Cursor = []string{"FY", "BillNo"}, "BillDate"
		spec.Since = textual("2023-05-20T21:00:00")
		spec.Limits.PageRows = 2
	})
	if done, err = d.Do(within(t), resource, job, changed); err != nil || !done.GetTableRead().GetComplete() {
		t.Fatalf("%v, %v", done, err)
	}
	var numbers []string
	rows, _ = changed.rows(t)
	for _, row := range rows {
		numbers = append(numbers, row["BillNo"].(string))
	}
	if got := strings.Join(numbers, " "); got != "INV-01197 INV-01198 INV-01199 INV-01200" {
		t.Error(got)
	}
}

func TestAccessTablesWithoutAKey(t *testing.T) {
	d := access(t)
	resource := file(t, d, "testdata/shop.mdb", "")
	for table, want := range map[string]string{
		"Loose":        `[{"Code":"A","Qty":1},{"Code":null,"Qty":2}]`,
		"BillsByParty": `[{"Bills":400,"Owed":"240625.0000","PartyID":1},{"Bills":400,"Owed":"239825.0000","PartyID":2},{"Bills":400,"Owed":"240225.0000","PartyID":3}]`,
		"Nothing":      `null`,
	} {
		out := &kept{}
		done, err := d.Do(within(t), resource, readJob(func(spec *bridgev1.ReadTable) {
			spec.Table = &bridgev1.TableRef{Name: table}
			spec.Key, spec.Cursor = nil, ""
		}), out)
		if err != nil || !done.GetTableRead().GetComplete() {
			t.Fatalf("%s: %v, %v", table, done, err)
		}
		rows, _ := out.rows(t)
		if text, _ := json.Marshal(rows); string(text) != want {
			t.Errorf("%s: %s", table, text)
		}
	}
}

// Each kind of column a program may order its rows by.
func TestAnAccessTableByEachKindOfCursor(t *testing.T) {
	d := access(t)
	resource := file(t, d, "../../../services/parse_worker/tests/corpus/access/billing.mdb", "")
	for cursor, want := range map[string]struct {
		since *bridgev1.Value
		ids   string
	}{
		"Balance": {textual("1234.5600"), "1 5 4"}, "Amount": {textual("0.0001"), "4 1"}, "Rate": {textual("0.1"), "1 5 2"},
		"Ratio": {textual("1.5"), "1 5"}, "Since": {textual("2024-01-05T00:00:00"), "1 4"},
		"Qty": {&bridgev1.Value{Kind: &bridgev1.Value_Whole{Whole: 7}}, "1 4"},
	} {
		out := &kept{}
		done, err := d.Do(within(t), resource, readJob(func(spec *bridgev1.ReadTable) {
			spec.Table = &bridgev1.TableRef{Name: "Customers"}
			spec.Key, spec.Cursor, spec.Since = []string{"ID"}, cursor, want.since
			spec.Limits.PageRows = 1 // so that each row is once where the next page begins
		}), out)
		if err != nil || !done.GetTableRead().GetComplete() {
			t.Errorf("%s: %v, %v", cursor, done, err)
			continue
		}
		var ids []string
		rows, _ := out.rows(t)
		for _, row := range rows {
			ids = append(ids, fmt.Sprint(row["ID"]))
		}
		if got := strings.Join(ids, " "); got != want.ids {
			t.Errorf("%s: %s, not %s", cursor, got, want.ids)
		}
	}
}

// What the parse worker reads in the corpus' Access files is what their driver says, in each kind of column.
func TestTheCorpusAccessFile(t *testing.T) {
	d := access(t)
	for _, name := range []string{"billing.mdb", "billing.accdb"} { // Office's driver alone reads the second
		t.Run(name, func(t *testing.T) {
			resource := file(t, d, "../../../services/parse_worker/tests/corpus/access/"+name, "")
			out := &kept{}
			if _, err := d.Do(within(t), resource, readJob(func(spec *bridgev1.ReadTable) {
				spec.Table = &bridgev1.TableRef{Name: "Customers"}
				spec.Key, spec.Cursor = []string{"ID"}, ""
			}), out); err != nil {
				t.Fatal(err)
			}
			rows, _ := out.rows(t)
			text, _ := json.Marshal(rows[:2])
			want := `[{"Active":true,"Amount":"12.3400","Balance":"1234.5600","Code":"6F9619FF-8B86-D011-B42D-00C04FC964FF","Grade":3,"ID":1,` +
				`"Name":"Asha Traders","Notes":"First line\nsecond line","Photo":"\\x000102ff","Qty":7,"Rate":"0.1","Ratio":"1.5",` +
				`"Since":"2024-01-05T00:00:00","Tag":"\\xdeadbeef"},{"Active":false,"Amount":"-99999999999999.9999","Balance":"-0.0100",` +
				`"Code":null,"Grade":255,"ID":2,"Name":"","Notes":"","Photo":null,"Qty":-32768,"Rate":"1e+20","Ratio":"-2.25",` +
				`"Since":"1899-12-30T13:45:10","Tag":null}]`
			if string(text) != want {
				t.Errorf("%s\nnot\n%s", text, want)
			}
			if len(rows) != 5 || rows[4]["Name"] != "राम ट्रेडर्स" {
				t.Errorf("%v", rows)
			}
		})
	}
}

func TestAnAccessFilesPassword(t *testing.T) {
	d := access(t)
	resource := file(t, d, "testdata/locked.mdb", "a}b c")
	if state := d.Look(within(t), resource); state != bridgev1.ResourceState_RESOURCE_STATE_READY {
		t.Errorf("with its password: %s", state)
	}
	if found := discovered(t, d, resource); found["Secrets"] == nil {
		t.Errorf("%v", found)
	}
	for _, password := range []string{"", "wrong"} {
		resource := file(t, d, "testdata/locked.mdb", password)
		if state := d.Look(within(t), resource); state != bridgev1.ResourceState_RESOURCE_STATE_UNAUTHORIZED {
			t.Errorf("with the password %q: %s", password, state)
		}
	}
}

func TestAnAccessFileThatHasGone(t *testing.T) {
	d := access(t)
	resource := file(t, d, "testdata/shop.mdb", "")
	at, err := sourceOf(resource)
	if err != nil {
		t.Fatal(err)
	}
	// nothing is left beside the file once it has been read
	if beside, err := os.ReadDir(filepath.Dir(at.File)); err != nil || len(beside) != 1 {
		t.Errorf("%v, %v", beside, err)
	}
	if err := os.Remove(at.File); err != nil {
		t.Fatal(err)
	}
	if state := d.Look(within(t), resource); state != bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE {
		t.Error(state)
	}
	if err := os.WriteFile(at.File, []byte("this is no database"), 0o600); err != nil {
		t.Fatal(err)
	}
	if state := d.Look(within(t), resource); state != bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE {
		t.Error(state)
	}
}
