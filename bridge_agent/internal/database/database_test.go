package database

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"slices"
	"strconv"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/durationpb"
	"google.golang.org/protobuf/types/known/timestamppb"

	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/work"
	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// kept is an Output that keeps what it gets in memory.
type kept struct {
	parts []*bridgev1.Part
	texts [][]byte
	rest  func() error
}

func (k *kept) Part(part *bridgev1.Part, write func(io.Writer) error) error {
	var text bytes.Buffer
	if err := write(&text); err != nil {
		return err
	}
	k.parts, k.texts = append(k.parts, part), append(k.texts, text.Bytes())
	return nil
}

func (k *kept) Rest() error {
	if k.rest == nil {
		return nil
	}
	return k.rest()
}

// rows are the rows of every part, and how many each has.
func (k *kept) rows(t *testing.T) (all []map[string]any, sizes []uint64) {
	t.Helper()
	for i, part := range k.parts {
		sizes = append(sizes, part.GetRows().GetRows())
		lines := bytes.SplitAfter(k.texts[i], []byte("\n"))
		for _, line := range lines[:len(lines)-1] {
			var row map[string]any
			if err := json.Unmarshal(line, &row); err != nil {
				t.Fatal(err)
			}
			all = append(all, row)
		}
	}
	return all, sizes
}

// office is a stand-in for one table, id its key: 1 to count.
type office struct {
	of      *table
	count   int
	note    func(id int) value
	repeats bool
	takes   time.Duration // a statement
	fails   error

	asked  []string
	limits []int
	opened int
	open   int
	holds  bool // the table, for a session: from what it is asked until it lets go
	breaks bool // when it is to let go
	let    int
}

func orders(count int) *office {
	return &office{
		of: &table{
			place: place{"public", "orders"}, primary: []string{"id"}, keys: [][]string{{"email", "note"}, {"code"}},
			columns: []column{
				{name: "id", declared: "bigint", cursor: bridgev1.CursorKind_CURSOR_KIND_INTEGER},
				{name: "note", declared: "text", nullable: true},
			},
		},
		count: count, note: func(id int) value { return fmt.Sprint("note ", id) },
	}
}

func (o *office) kind() bridgev1.DatabaseEngine {
	return bridgev1.DatabaseEngine_DATABASE_ENGINE_POSTGRES
}
func (*office) title() string { return "PostgreSQL" }
func (*office) port() uint16  { return 5432 }
func (o *office) session() session {
	o.opened++
	o.open++
	return &desk{o}
}

type desk struct{ *office }

func (d *desk) words() *dialect { return postgresWords }
func (d *desk) close()          { d.open--; d.holds = false }

func (d *desk) release(context.Context) error {
	d.let++
	if d.breaks {
		return errors.New("gone")
	}
	d.holds = false
	return nil
}

func (d *desk) answers(ctx context.Context) error {
	return d.query(ctx, postgresWords.probe(), func([]value) error { return nil })
}

func (d *desk) tables(_ context.Context, most int) ([]*table, int, error) {
	return []*table{d.of}[:min(1, most)], 3, d.fails
}

func (d *desk) table(_ context.Context, at place) (*table, error) {
	if at != d.of.place {
		return nil, d.fails
	}
	return d.of, d.fails
}

func (d *desk) query(ctx context.Context, asked statement, take func([]value) error) error {
	return d.stream(ctx, asked, take)
}

func number(v value) int {
	n, _ := strconv.Atoi(string(v.(whole)))
	return n
}

func (d *desk) stream(_ context.Context, asked statement, take func([]value) error) error {
	d.asked = append(d.asked, asked.text)
	d.holds = true
	time.Sleep(d.takes)
	switch {
	case d.fails != nil:
		return d.fails
	case strings.Contains(asked.text, "max("):
		if d.count == 0 {
			return take([]value{nil})
		}
		return take([]value{whole(strconv.Itoa(d.count))})
	case strings.Contains(asked.text, "HAVING"):
		if d.repeats {
			return take([]value{whole("1")})
		}
		return nil
	}
	values := asked.values
	from, limit := 1, number(values[len(values)-1])
	d.limits = append(d.limits, limit)
	switch {
	case strings.Contains(asked.text, " AND ("): // an increment by id itself, taken up again
		from = number(values[len(values)-2]) + 1
	case strings.Contains(asked.text, " >= "):
		from = number(values[0])
	case strings.Contains(asked.text, " > "):
		from = number(values[0]) + 1
	}
	for id := from; id <= min(d.count, from+limit-1); id++ {
		if err := take([]value{whole(strconv.Itoa(id)), d.note(id)}); err != nil {
			return err
		}
	}
	return nil
}

// engineOf is o as an engine.
type engineOf struct{ *office }

func (e engineOf) open(context.Context, reach, limits) (session, error) {
	if e.fails != nil && e.of == nil {
		return nil, e.fails
	}
	return e.session(), nil
}

func job(change func(*bridgev1.ReadTable)) *bridgev1.ReadTable {
	spec := &bridgev1.ReadTable{
		Table: &bridgev1.TableRef{Namespace: "public", Name: "orders"}, Key: []string{"id"},
		Limits: &bridgev1.ReadLimits{
			PageRows: 50000, MaxRows: 10_000_000, MaxValueBytes: 1 << 20,
			StatementTimeout: durationpb.New(time.Minute), LockTimeout: durationpb.New(time.Second),
		},
	}
	if change != nil {
		change(spec)
	}
	return spec
}

func do(ctx context.Context, o *office, spec *bridgev1.ReadTable, out work.Output) (*bridgev1.TableRead, error) {
	it := &Database{engines: []engine{engineOf{o}}}
	resource := settings.Resource{Engine: o.kind(), Reach: json.RawMessage(`{"computer":"localhost"}`)}
	end, err := it.Do(ctx, resource, &bridgev1.Job{Spec: &bridgev1.Job_ReadTable{ReadTable: spec}}, out)
	if o.open != 0 {
		return nil, fmt.Errorf("%d sessions were left open", o.open)
	}
	return end.GetTableRead(), err
}

func reasonOf(err error) bridgev1.JobReason {
	var why *work.Failure
	if errors.As(err, &why) {
		return why.Reason
	}
	return bridgev1.JobReason_JOB_REASON_UNSPECIFIED
}

func TestATableIsReadPageByPageAndTakenUpAgain(t *testing.T) {
	o, out := orders(25), &kept{}
	read, err := do(t.Context(), o, job(func(s *bridgev1.ReadTable) {
		s.Limits.PageRows, s.Limits.MaxRows, s.Cursor = 10, 20, "id"
	}), out)
	if err != nil {
		t.Fatal(err)
	}
	rows, sizes := out.rows(t)
	if len(rows) != 20 || !slices.Equal(sizes, []uint64{10, 10}) || rows[0]["note"] != "note 1" || rows[19]["id"] != 20.0 {
		t.Errorf("%v %v", sizes, rows)
	}
	if read.GetRows() != 20 || read.GetComplete() || read.GetHighWater().GetWhole() != 25 || read.GetPosition()[0].GetWhole() != 20 {
		t.Errorf("%v", read)
	}

	out = &kept{}
	o.asked = nil
	read, err = do(t.Context(), o, job(func(s *bridgev1.ReadTable) {
		s.Limits.PageRows, s.Cursor, s.Position = 10, "id", read.GetPosition()
	}), out)
	rows, _ = out.rows(t)
	if err != nil || !read.GetComplete() || len(rows) != 5 || rows[0]["id"] != 21.0 || read.GetHighWater() != nil {
		t.Errorf("%v %v %v", read, rows, err)
	}
	if len(o.asked) != 1 {
		t.Errorf("its highest value was noted when it began: %v", o.asked)
	}
}

func TestAnIncrement(t *testing.T) {
	o, out := orders(25), &kept{}
	spec := job(func(s *bridgev1.ReadTable) {
		s.Cursor, s.Since, s.Limits.PageRows = "id", &bridgev1.Value{Kind: &bridgev1.Value_Whole{Whole: 19}}, 5
	})
	read, err := do(t.Context(), o, spec, out)
	rows, sizes := out.rows(t)
	if err != nil || !read.GetComplete() || len(rows) != 7 || rows[0]["id"] != 19.0 || !slices.Equal(sizes, []uint64{5, 2}) {
		t.Errorf("%v %v %v", read, rows, err)
	}
	spec.Limits.MaxRows = 5
	if read, err = do(t.Context(), o, spec, &kept{}); err != nil || len(read.GetPosition()) != 2 || read.GetComplete() {
		t.Errorf("%v %v", read, err)
	}
	if err := protocol.Check(&bridgev1.Job{
		JobId: "6f3a4b0e-3c1d-4c55-9b0c-0d5d5f7f1c11", Attempt: 1, ResourceId: "6f3a4b0e-3c1d-4c55-9b0c-0d5d5f7f1c12",
		Deadline: timestamppb.New(time.Now().Add(time.Hour)), Spec: &bridgev1.Job_ReadTable{ReadTable: job(func(s *bridgev1.ReadTable) {
			s.Cursor, s.Since, s.Position = spec.GetCursor(), spec.GetSince(), read.GetPosition()
		})},
	}); err != nil {
		t.Errorf("the next job cannot say where this one stopped: %v", err)
	}
}

// The first page is small, and the next ones as large as the rows let them be.
func TestPagesGrow(t *testing.T) {
	o := orders(200_000)
	if _, err := do(t.Context(), o, job(nil), &kept{}); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(o.limits, []int{1000, 10_000, 50_000, 50_000, 50_000, 50_000}) {
		t.Errorf("%v", o.limits)
	}
	o = orders(150)
	o.note = func(int) value { return strings.Repeat("a", 512<<10) }
	out := &kept{}
	read, err := do(t.Context(), o, job(nil), out)
	rows, sizes := out.rows(t)
	if err != nil || !read.GetComplete() || len(rows) != 150 || rows[149]["id"] != 150.0 {
		t.Fatalf("%v %v", read, err)
	}
	if sizes[0] != 128 || sizes[1] > 32 || o.opened != 2 { // 64 MiB are full, and the statement is not read to its end
		t.Errorf("%v, %d sessions", sizes, o.opened)
	}
}

// The table is its owner's while a page of it goes on its way: they may alter it then.
func TestNothingIsHeldWhileAPageIsSent(t *testing.T) {
	for name, breaks := range map[string]bool{"a session that goes on": false, "one that ends when it is to let go": true} {
		o := orders(25)
		o.breaks = breaks
		held := &held{kept: &kept{}, by: o}
		read, err := do(t.Context(), o, job(func(s *bridgev1.ReadTable) { s.Limits.PageRows = 10 }), held)
		if err != nil || !read.GetComplete() || read.GetRows() != 25 || held.while != 0 {
			t.Errorf("%s: %v %v, held for %d parts and rests", name, read, err, held.while)
		}
		if want := map[bool]int{false: 1, true: 3}[breaks]; o.opened != want || o.let != 2 { // the last page's hangs up
			t.Errorf("%s: %d sessions, let go %d times", name, o.opened, o.let)
		}
	}
}

// held counts how often something else than asking was done while the table was held.
type held struct {
	*kept
	by    *office
	while int
}

func (h *held) Part(part *bridgev1.Part, write func(io.Writer) error) error {
	h.look()
	return h.kept.Part(part, write)
}

func (h *held) Rest() error {
	h.look()
	return h.kept.Rest()
}

func (h *held) look() {
	if h.by.holds {
		h.while++
	}
}

// Rest lasts until the office closes: the database is not kept waiting.
func TestARestIsWithoutASession(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		o, rests := orders(25), 0
		out := &kept{}
		out.rest = func() error {
			if rests++; rests == 2 {
				if o.open != 1 {
					t.Error("a short rest keeps the session")
				}
				time.Sleep(9 * time.Hour)
			}
			return nil
		}
		read, err := do(t.Context(), o, job(func(s *bridgev1.ReadTable) { s.Limits.PageRows = 10 }), out)
		if err != nil || read.GetRows() != 25 || rests != 2 || o.opened != 2 {
			t.Errorf("%v %v: %d rests, %d sessions", read, err, rests, o.opened)
		}
		out.rest = func() error { return context.Canceled }
		if _, err := do(t.Context(), o, job(func(s *bridgev1.ReadTable) { s.Limits.PageRows = 10 }), out); !errors.Is(err, context.Canceled) {
			t.Errorf("%v", err)
		}
	})
}

// What was read still has to go through the office's line before the job's time is over.
func TestHalfTheTimeIsForReading(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		o, out := orders(1000), &kept{}
		o.takes = 10 * time.Minute
		ctx, cancel := context.WithTimeout(t.Context(), 2*time.Hour)
		defer cancel()
		read, err := do(ctx, o, job(func(s *bridgev1.ReadTable) { s.Limits.PageRows = 10 }), out)
		if err != nil || read.GetComplete() || read.GetRows() != 60 || read.GetPosition()[0].GetWhole() != 60 {
			t.Errorf("%v %v", read, err)
		}
	})
}

func TestATableWithoutAKey(t *testing.T) {
	whole := func(s *bridgev1.ReadTable) { s.Key, s.Limits.PageRows = nil, 10 }
	o, out := orders(25), &kept{}
	read, err := do(t.Context(), o, job(whole), out)
	rows, sizes := out.rows(t)
	if err != nil || !read.GetComplete() || read.GetRows() != 25 || len(rows) != 25 || !slices.Equal(sizes, []uint64{10, 10, 5}) {
		t.Errorf("%v %v %v", read, sizes, err)
	}
	if len(o.asked) != 1 || strings.Contains(o.asked[0], "ORDER") {
		t.Errorf("%v", o.asked)
	}
	_, err = do(t.Context(), o, job(func(s *bridgev1.ReadTable) { whole(s); s.Limits.MaxRows = 24 }), &kept{})
	if reasonOf(err) != bridgev1.JobReason_JOB_REASON_TABLE_TOO_LARGE {
		t.Errorf("%v", err)
	}
	if read, err = do(t.Context(), o, job(func(s *bridgev1.ReadTable) { whole(s); s.Limits.MaxRows = 25 }), &kept{}); err != nil {
		t.Errorf("%v %v", read, err)
	}
	o = orders(maxParts + 1)
	_, err = do(t.Context(), o, job(func(s *bridgev1.ReadTable) { whole(s); s.Limits.PageRows = 1 }), &kept{})
	if reasonOf(err) != bridgev1.JobReason_JOB_REASON_TABLE_TOO_LARGE {
		t.Errorf("%v", err)
	}
}

func TestAnEmptyTable(t *testing.T) {
	for _, key := range [][]string{nil, {"id"}} {
		out := &kept{}
		read, err := do(t.Context(), orders(0), job(func(s *bridgev1.ReadTable) {
			if s.Key = key; key != nil {
				s.Cursor = "id"
			}
		}), out)
		if err != nil || !read.GetComplete() || read.GetRows() != 0 || len(out.parts) != 0 || read.GetHighWater() != nil {
			t.Errorf("%v %v", read, err)
		}
	}
}

// The database holds rows to its own keys. One a person named is looked at first.
func TestAKeyAPersonNamed(t *testing.T) {
	o := orders(5)
	o.of.columns = append(o.of.columns, column{name: "email"}, column{name: "code"})
	o.note = func(int) value { return "a" }
	named := func(key ...string) *bridgev1.ReadTable {
		return job(func(s *bridgev1.ReadTable) { s.Key = key })
	}
	for _, own := range [][]string{{"id"}, {"note", "email"}, {"code"}} {
		if !o.of.holds(own) {
			t.Errorf("%v", own)
		}
	}
	for _, not := range [][]string{{"note"}, {"id", "note"}, {}} {
		if o.of.holds(not) {
			t.Errorf("%v", not)
		}
	}
	o.repeats = true
	if _, err := do(t.Context(), o, named("note"), &kept{}); reasonOf(err) != bridgev1.JobReason_JOB_REASON_KEY_NOT_UNIQUE {
		t.Errorf("%v", err)
	}
}

func TestOnlyWhatTheDatabaseHas(t *testing.T) {
	for name, it := range map[string]struct {
		change func(*bridgev1.ReadTable)
		want   bridgev1.JobReason
	}{
		"another table": {func(s *bridgev1.ReadTable) { s.Table.Name = `orders"; DROP TABLE orders; --` },
			bridgev1.JobReason_JOB_REASON_TABLE_NOT_FOUND},
		"another schema": {func(s *bridgev1.ReadTable) { s.Table.Namespace = "" }, bridgev1.JobReason_JOB_REASON_TABLE_NOT_FOUND},
		"another key":    {func(s *bridgev1.ReadTable) { s.Key = []string{`id" = 1 OR "id`} }, bridgev1.JobReason_JOB_REASON_NOT_VALID},
		"another cursor": {func(s *bridgev1.ReadTable) { s.Cursor = "changed" }, bridgev1.JobReason_JOB_REASON_NOT_VALID},
		"a text cursor":  {func(s *bridgev1.ReadTable) { s.Cursor = "note" }, bridgev1.JobReason_JOB_REASON_NOT_VALID},
		"since nothing": {func(s *bridgev1.ReadTable) {
			s.Cursor, s.Since = "id", &bridgev1.Value{Kind: &bridgev1.Value_Null{Null: true}}
		}, bridgev1.JobReason_JOB_REASON_NOT_VALID},
	} {
		o := orders(5)
		if _, err := do(t.Context(), o, job(it.change), &kept{}); reasonOf(err) != it.want || len(o.asked) > 0 {
			t.Errorf("%s: %v, %v", name, err, o.asked)
		}
	}
}

func TestValuesTooLarge(t *testing.T) {
	o, out := orders(3), &kept{}
	o.note = func(id int) value { return strings.Repeat("é", id) }
	read, err := do(t.Context(), o, job(func(s *bridgev1.ReadTable) { s.Limits.MaxValueBytes = 4 }), out)
	rows, _ := out.rows(t)
	if err != nil || read.GetValuesTooLarge() != 1 || rows[1]["note"] != "éé" || rows[2]["note"] != nil {
		t.Errorf("%v %v %v", read, rows, err)
	}
}

func TestADatabaseThatFails(t *testing.T) {
	o := orders(5)
	o.fails = work.Fail(bridgev1.JobReason_JOB_REASON_UNAUTHORIZED, nil)
	if _, err := do(t.Context(), o, job(nil), &kept{}); reasonOf(err) != bridgev1.JobReason_JOB_REASON_UNAUTHORIZED {
		t.Errorf("%v", err)
	}
	it := &Database{engines: []engine{engineOf{o}}}
	resource := settings.Resource{Engine: o.kind(), Reach: json.RawMessage(`{}`)}
	if it.Look(t.Context(), resource) != bridgev1.ResourceState_RESOURCE_STATE_UNAUTHORIZED {
		t.Error("a sign-in that is refused")
	}
	o.fails = work.Fail(bridgev1.JobReason_JOB_REASON_TIMED_OUT, nil)
	if it.Look(t.Context(), resource) != bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE {
		t.Error("no answer")
	}
	o.fails = nil
	if it.Look(t.Context(), resource) != bridgev1.ResourceState_RESOURCE_STATE_READY || o.open != 0 {
		t.Error("an answer")
	}
	resource.Engine = bridgev1.DatabaseEngine_DATABASE_ENGINE_ORACLE
	_, err := it.Do(t.Context(), resource, &bridgev1.Job{Spec: &bridgev1.Job_ReadTable{ReadTable: job(nil)}}, &kept{})
	if reasonOf(err) != bridgev1.JobReason_JOB_REASON_UNSUPPORTED {
		t.Errorf("%v", err)
	}
}

func TestWhatADatabaseHolds(t *testing.T) {
	o, out := orders(5), &kept{}
	about := uint64(5)
	o.of.rows, o.of.view = &about, true
	o.of.columns[1].declared = strings.Repeat("ü", 400)
	o.of.foreign = []reference{{[]string{"id"}, place{"crm", "people"}, []string{"order_id"}}}
	it := &Database{engines: []engine{engineOf{o}}}
	asked := &bridgev1.Job{Spec: &bridgev1.Job_DiscoverTables{DiscoverTables: &bridgev1.DiscoverTables{
		MaxTables: 5000, StatementTimeout: durationpb.New(time.Minute),
	}}}
	resource := settings.Resource{Engine: o.kind(), Reach: json.RawMessage(`{}`)}
	end, err := it.Do(t.Context(), resource, asked, out)
	if err != nil || end.GetOutcome() != bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED || len(out.parts) != 1 || o.open != 0 {
		t.Fatalf("%v %v", end, err)
	}
	found := &bridgev1.TableCatalog{}
	if err := proto.Unmarshal(out.texts[0], found); err != nil {
		t.Fatal(err)
	}
	if err := protocol.Check(found); err != nil {
		t.Error(err)
	}
	one := found.GetTables()[0]
	if found.GetLeftOut() != 3 || one.GetEstimatedRows() != 5 || !one.GetIsView() || !slices.Equal(one.GetPrimaryKey(), []string{"id"}) ||
		one.GetForeignKeys()[0].GetReferredTable().GetNamespace() != "crm" || one.GetColumns()[0].GetDeclaredType() != "bigint" {
		t.Errorf("%v", found)
	}
	o.of.primary = nil
	if !slices.Equal(o.of.key(), []string{"code"}) {
		t.Errorf("%v", o.of.key())
	}
	o.of.keys = nil
	if o.of.key() != nil {
		t.Errorf("%v", o.of.key())
	}
}

func typed(change map[string]string) map[string]string {
	values := map[string]string{"engine": "1", "database": " shop ", "user": "dcs", "password": " secret "}
	for name, text := range change {
		values[name] = text
	}
	return values
}

func TestWhatAnOwnerOffers(t *testing.T) {
	it, oracleKind := New(), strconv.Itoa(int(bridgev1.DatabaseEngine_DATABASE_ENGINE_ORACLE))
	resource, err := it.Offer(typed(nil))
	if err != nil {
		t.Fatal(err)
	}
	at, err := reachOf(resource)
	if want := (reach{Computer: "localhost", Port: 5432, Database: "shop", User: "dcs", Password: " secret "}); err != nil || at != want {
		t.Errorf("%v %v", at, err)
	}
	if resource.Engine != bridgev1.DatabaseEngine_DATABASE_ENGINE_POSTGRES || resource.Adapter != it.Kind() {
		t.Errorf("%v", resource)
	}
	if where := it.Place(resource); where != "PostgreSQL “shop” on localhost:5432, as dcs" {
		t.Errorf("%s", where)
	}
	if _, err := it.Offer(typed(map[string]string{"computer": "192.168.1.5", "port": "5433", "password": ""})); err != nil {
		t.Errorf("%v", err)
	}
	for kind, want := range map[string]string{"2": "MySQL “shop” on localhost:3306, as dcs", "3": "MariaDB “shop” on localhost:3306, as dcs"} {
		if of, err := it.Offer(typed(map[string]string{"engine": kind})); err != nil || it.Place(of) != want {
			t.Errorf("%s: %s, %v", kind, it.Place(of), err)
		}
	}
	for schema, want := range map[string]string{
		"": "Oracle “shop” on localhost:1521, as dcs", " Sales ": "Oracle “shop/Sales” on localhost:1521, as dcs",
	} {
		of, err := it.Offer(typed(map[string]string{"engine": oracleKind, "schema": schema}))
		if err != nil || it.Place(of) != want {
			t.Errorf("%q: %s, %v", schema, it.Place(of), err)
		}
	}
	for _, wrong := range []map[string]string{
		{"schema": "sales"}, {"engine": oracleKind, "schema": strings.Repeat("a", 129)}, {"engine": ""}, {"engine": "99"}, {"computer": "203.0.113.9"}, {"computer": "db example"}, {"port": "0"}, {"port": "http"},
		{"database": ""}, {"database": "a\x00b"}, {"user": " "}, {"user": strings.Repeat("a", 129)}, {"password": "a\x00"},
	} {
		_, err := it.Offer(typed(wrong))
		var words *settings.Invalid
		if !errors.As(err, &words) {
			t.Errorf("%v: %v", wrong, err)
		}
	}
	if it.Place(settings.Resource{Reach: json.RawMessage(`{}`)}) != "" {
		t.Error("a database this release does not know")
	}
	form := it.Form()
	secret := slices.ContainsFunc(form.Fields, func(f work.Field) bool { return f.Name == "password" && f.Secret })
	if !secret || form.Fields[0].Choices[0].Title != "PostgreSQL" || form.Fields[0].Default != "1" {
		t.Errorf("%v", form)
	}
	takes := it.Takes(&bridgev1.Job{Spec: &bridgev1.Job_ReadTable{}}) || it.Takes(&bridgev1.Job{Spec: &bridgev1.Job_CollectFiles{}})
	if takes || !it.Takes(&bridgev1.Job{Spec: &bridgev1.Job_ReadTable{ReadTable: job(nil)}}) {
		t.Error("which jobs it takes")
	}
}
