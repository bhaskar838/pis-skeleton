//go:build cgo

package database

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"google.golang.org/protobuf/proto"
	_ "modernc.org/sqlite" // makes the files the driver reads

	"dcs-pis.app/bridge/agent/internal/odbc"
	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/update"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// Data sources read through this computer's own unixODBC and a driver of somebody else's (SQLite's), in a process of its
// own: this test's program, which serves as the one an agent carries. tests/bridge reads a PostgreSQL the same way.
func TestMain(m *testing.M) {
	if len(os.Args) > 1 && os.Args[1] == "odbc" {
		if err := odbc.Serve(os.Stdin, os.Stdout); err != nil {
			os.Exit(1)
		}
		return
	}
	os.Exit(m.Run())
}

// dataSources sets up a data source of this computer for each name, whose lines are more.
func dataSources(t *testing.T, sources map[string]string) *DataSources {
	t.Helper()
	found, err := filepath.Glob("/usr/lib*/*/odbc/libsqlite3odbc.so")
	if more, _ := filepath.Glob("/usr/lib64/libsqlite3odbc.so"); err == nil { //nolint:errcheck // a pattern of ours
		found = append(found, more...)
	}
	if len(found) == 0 {
		if os.Getenv("DCS_TEST_ODBC") != "" {
			t.Fatal("this computer should have SQLite's ODBC driver")
		}
		t.Skip("this computer has no ODBC driver for SQLite")
	}
	dir := t.TempDir()
	list := "; made by a test\n[ODBC Data Sources]\nShop = SQLite\n\n"
	for name, lines := range sources {
		list += "[" + name + "]\n" + strings.ReplaceAll(lines, "SQLITE", found[0]) + "\n"
	}
	for name, text := range map[string]string{"odbc.ini": list, "odbcinst.ini": "[SQLite3]\nDriver = " + found[0] + "\n"} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(text), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("ODBCSYSINI", dir)
	t.Setenv("ODBCINI", filepath.Join(dir, "none.ini"))
	helpers, err := update.NewHelpers(t.TempDir(), nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	return NewDataSources(helpers.Start)
}

func offered(t *testing.T, d *DataSources, name string) settings.Resource {
	t.Helper()
	resource, err := d.Offer(map[string]string{"source": "64:" + name})
	if err != nil {
		t.Fatal(err)
	}
	return resource
}

// shop is a file of SQLite's with the tables of a small shop.
func shop(t *testing.T, more ...string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "shop.db")
	db, err := sql.Open("sqlite", path)
	if err != nil {
		t.Fatal(err)
	}
	for _, statement := range append([]string{
		"CREATE TABLE parties (id INTEGER PRIMARY KEY NOT NULL, name VARCHAR(40), code CHAR(6), balance DOUBLE, photo BLOB, " +
			"active BIT, since DATE, called TIMESTAMP)",
		"INSERT INTO parties VALUES (1, 'राम ट्रेडर्स 😀', 'A1', 0.1, x'00ff', 1, '2024-04-01', '2024-04-01 10:20:30.250'), " +
			"(2, '', NULL, -1e30, x'', 0, NULL, NULL), (3, NULL, 'C''3', 5, NULL, NULL, '1999-12-31', '1999-12-31 23:59:59')",
		"CREATE TABLE \"Bill Lines\" (fy INTEGER NOT NULL, no VARCHAR(12) NOT NULL, line INTEGER NOT NULL, " +
			"party INTEGER REFERENCES parties (id), note TEXT, changed TIMESTAMP, PRIMARY KEY (fy, no, line))",
		"WITH RECURSIVE n (i) AS (SELECT 0 UNION ALL SELECT i + 1 FROM n WHERE i < 1199) INSERT INTO \"Bill Lines\" " +
			"SELECT 2023 + i / 600, printf('B-%04d', i / 3), i % 3, 1 + i % 3, 'note ' || i, " +
			"strftime('%Y-%m-%d %H:%M:%f', '2024-01-01 00:00:00', '+' || i || ' hours') FROM n",
		"CREATE VIEW owed AS SELECT id, balance FROM parties WHERE balance > 0",
	}, more...) {
		if _, err := db.ExecContext(t.Context(), statement); err != nil {
			t.Fatalf("%s: %v", statement, err)
		}
	}
	if err := db.Close(); err != nil {
		t.Fatal(err)
	}
	return path
}

func soon(t *testing.T) context.Context {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), time.Minute)
	t.Cleanup(cancel)
	return ctx
}

func readOf(t *testing.T, d *DataSources, resource settings.Resource, change func(*bridgev1.ReadTable)) ([]map[string]any, *bridgev1.TableRead) {
	t.Helper()
	out := &kept{}
	done, err := d.Do(soon(t), resource, readJob(change), out)
	if err != nil {
		t.Fatal(err)
	}
	rows, _ := out.rows(t)
	return rows, done.GetTableRead()
}

func TestADataSourceOfThisComputer(t *testing.T) {
	d := dataSources(t, map[string]string{"Shop": "Driver = SQLITE\nDatabase = " + shop(t) + "\nTimeout = 1000"})
	form := d.Form()
	if form.Title != "An ODBC data source" || len(form.Fields) != 3 || len(form.Fields[0].Choices) != 1 ||
		form.Fields[0].Choices[0].Title != "Shop (libsqlite3odbc)" || form.Fields[0].Default != "64:Shop" {
		t.Fatalf("%+v", form)
	}
	resource := offered(t, d, "Shop")
	if at := d.Place(resource); at != "Data source “Shop”" {
		t.Error(at)
	}
	if state := d.Look(soon(t), resource); state != bridgev1.ResourceState_RESOURCE_STATE_READY {
		t.Fatal(state)
	}

	out := &kept{}
	if _, err := d.Do(soon(t), resource, discoverJob(100), out); err != nil {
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
	if len(found) != 3 || !found["owed"].GetIsView() || strings.Join(found["parties"].GetPrimaryKey(), " ") != "id" ||
		strings.Join(found["Bill Lines"].GetPrimaryKey(), " ") != "fy no line" {
		t.Fatalf("%v", &catalog)
	}
	var kinds []string
	for _, c := range found["parties"].GetColumns() {
		kinds = append(kinds, fmt.Sprintf("%s %d", c.GetName(), c.GetCursor()))
	}
	if want := []string{"id 1", "name 0", "code 0", "balance 2", "photo 0", "active 0", "since 3", "called 3"}; !slices.Equal(kinds, want) {
		t.Errorf("%q", kinds)
	}
	if to := found["Bill Lines"].GetForeignKeys(); len(to) != 1 || to[0].GetReferredTable().GetName() != "parties" {
		t.Errorf("%v", to)
	}
}

func TestItsRows(t *testing.T) {
	long := strings.Repeat("श्री 😀 ", 9_000) // more than a driver gives at once
	d := dataSources(t, map[string]string{"Shop": "Driver = SQLite3\nDatabase = " + shop(t,
		"CREATE TABLE letters (id INTEGER PRIMARY KEY NOT NULL, text TEXT, scan BLOB)",
		"INSERT INTO letters VALUES (1, '"+long+"', zeroblob(70000)), (2, 'short', x'01'), (3, '"+strings.Repeat("x", 300_000)+"', NULL)",
	)})
	resource := offered(t, d, "Shop")
	rows, read := readOf(t, d, resource, func(spec *bridgev1.ReadTable) {
		spec.Table, spec.Key, spec.Cursor = &bridgev1.TableRef{Name: "parties"}, []string{"id"}, "called"
	})
	text, err := json.Marshal(rows)
	if err != nil {
		t.Fatal(err)
	}
	want := `[{"active":true,"balance":"0.1","called":"2024-04-01T10:20:30.250000","code":"A1","id":1,"name":"राम ट्रेडर्स 😀",` +
		`"photo":"\\x00ff","since":"2024-04-01"},` +
		`{"active":false,"balance":"-1e+30","called":null,"code":null,"id":2,"name":"","photo":"\\x","since":null},` +
		`{"active":null,"balance":"5.0","called":"1999-12-31T23:59:59","code":"C'3","id":3,"name":null,"photo":null,"since":"1999-12-31"}]`
	if string(text) != want {
		t.Errorf("%s\nnot\n%s", text, want)
	}
	if !read.GetComplete() || read.GetHighWater().GetText() != "2024-04-01T10:20:30.250000" {
		t.Errorf("%v", read)
	}

	rows, read = readOf(t, d, resource, func(spec *bridgev1.ReadTable) {
		spec.Table, spec.Key, spec.Cursor = &bridgev1.TableRef{Name: "letters"}, []string{"id"}, ""
		spec.Limits.MaxValueBytes = 250_000
	})
	if len(rows) != 3 || rows[0]["text"] != long || rows[0]["scan"] != `\x`+strings.Repeat("00", 70_000) || rows[1]["scan"] != `\x01` ||
		rows[2]["text"] != nil || !read.GetComplete() {
		t.Errorf("%d rows, %v", len(rows), read)
	}
}

func TestItIsGoneOnWith(t *testing.T) {
	d := dataSources(t, map[string]string{"Shop": "Driver = SQLite3\nDatabase = " + shop(t)})
	resource := offered(t, d, "Shop")
	job := func(spec *bridgev1.ReadTable) {
		spec.Table, spec.Key, spec.Cursor = &bridgev1.TableRef{Name: "Bill Lines"}, []string{"fy", "no", "line"}, "changed"
		spec.Limits.PageRows, spec.Limits.MaxRows = 250, 500
	}
	var position []*bridgev1.Value
	seen := map[string]bool{}
	for range 3 {
		rows, read := readOf(t, d, resource, func(spec *bridgev1.ReadTable) { job(spec); spec.Position = position })
		for _, row := range rows {
			seen[fmt.Sprint(row["fy"], row["no"], row["line"])] = true
		}
		if position = read.GetPosition(); read.GetComplete() {
			break
		}
	}
	if len(seen) != 1200 {
		t.Errorf("%d rows", len(seen))
	}
	rows, _ := readOf(t, d, resource, func(spec *bridgev1.ReadTable) {
		job(spec)
		spec.Limits.PageRows = 2
		spec.Since = textual("2024-02-19T20:00:00")
	})
	var notes []string
	for _, row := range rows {
		notes = append(notes, row["note"].(string)) //nolint:forcetypeassert,errcheck // it has one
	}
	if got := strings.Join(notes, ", "); got != "note 1196, note 1197, note 1198, note 1199" {
		t.Error(got)
	}
}

func TestADataSourceThatCannotBeOpened(t *testing.T) {
	d := dataSources(t, map[string]string{
		"No driver": "Driver = /opt/gone/libgone.so\nDatabase = x", "Unknown": "Driver = Nobody's\nDatabase = x", "Empty": "Database = x",
	})
	if choices := d.Form().Fields[0].Choices; len(choices) != 2 {
		t.Errorf("%v", choices)
	}
	for _, name := range []string{"No driver", "Unknown"} {
		resource := offered(t, d, name)
		if state := d.Look(soon(t), resource); state != bridgev1.ResourceState_RESOURCE_STATE_DRIVER_MISSING {
			t.Errorf("%s: %s", name, state)
		}
		if _, err := d.Do(soon(t), resource, discoverJob(100), &kept{}); reasonOf(err) != bridgev1.JobReason_JOB_REASON_DRIVER_MISSING {
			t.Errorf("%s: %v", name, err)
		}
	}

	// a program that this computer cannot run is no crashed driver
	program := filepath.Join(t.TempDir(), "helper")
	if err := os.WriteFile(program, []byte("#!/bin/false\n"), 0o700); err != nil { //nolint:gosec // it has to run
		t.Fatal(err)
	}
	carried, err := os.ReadFile(program) //nolint:gosec // the test's own
	if err != nil {
		t.Fatal(err)
	}
	helpers, err := update.NewHelpers(t.TempDir(), carried, 32)
	if err != nil {
		t.Fatal(err)
	}
	d.start = func(int) (odbc.Process, error) { return helpers.Start(32) }
	if _, err := d.Do(soon(t), offered(t, d, "Unknown"), discoverJob(100), &kept{}); reasonOf(err) != bridgev1.JobReason_JOB_REASON_DRIVER_MISSING ||
		!strings.Contains(err.Error(), "does not run on this computer") {
		t.Error(err)
	}
}

func TestAComputerWithoutDataSources(t *testing.T) {
	t.Setenv("ODBCSYSINI", t.TempDir())
	d := NewDataSources(nil)
	source := d.Form().Fields[0]
	if len(source.Choices) != 1 || source.Choices[0].Title != "This computer has no data source yet" || source.Default != "" {
		t.Errorf("%+v", source)
	}
	for _, chosen := range []string{"", "64:Shop", accessFile} {
		_, err := d.Offer(map[string]string{"source": chosen, "file": "/tmp/shop.mdb"})
		if err == nil || !strings.Contains(err.Error(), "/etc/odbc.ini") {
			t.Errorf("%q: %v", chosen, err)
		}
	}
}
