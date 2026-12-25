// Package database reads the databases of an office: with drivers of its own (PostgreSQL, ADR-0177; MySQL and MariaDB,
// ADR-0184; Oracle, ADR-0187; SQL Server, ADR-0188), and through the ODBC drivers a computer has (ADR-0179).
//
// It reads, and does nothing else: every statement is in a transaction, which any database that knows such a thing is told
// only to read in, and which writes nothing. The statements are SELECTs of names the database gave and values that are
// bound. What DCS sends is a table's and its columns' names, which are looked up, and how far it had read; never a
// statement. Between two pages of a table the database keeps nothing for the agent (ADR-0192).
package database

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"google.golang.org/protobuf/proto"

	"dcs-pis.app/bridge/agent/internal/lan"
	"dcs-pis.app/bridge/agent/internal/odbc"
	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	thisComputer = "localhost"
	dialling     = 10 * time.Second // to reach a server and sign in to it
	glance       = 10 * time.Second // for what only looks whether a database is there
	locked       = 10 * time.Second // for a lock, where a job does not say
	maxDeclared  = 255              // FoundColumn.declared_type
	maxName      = 128              // of a database or a user, as the owner types it
)

// place is a table: the schema or database that holds it ("" where the source has none), and its name.
type place struct{ namespace, name string }

// table is one table or view, as the database describes it.
type table struct {
	place   place
	view    bool
	rows    *uint64 // about how many, by the database's own statistics; nil: it does not say
	columns []column
	// The columns the database itself holds every row to: the primary key, or none of whose columns can be empty.
	keys    [][]string
	primary []string
	partly  bool // a unique index may be of some of the rows only, and nothing says so
	foreign []reference
}

type column struct {
	name     string
	declared string
	nullable bool
	cursor   bridgev1.CursorKind
	indexed  bool        // the first of an index
	moved    bool        // by the database itself, on every change of its row
	base     string      // its type's name alone, where the engine asks for one
	sorted   string      // the rules its text is ordered by, where a value beside it must be told them
	wide     uint64      // bytes of a value at the most, where the engine asks for them
	driver   odbc.Column // as an ODBC driver describes it
}

// reference is a foreign key.
type reference struct {
	columns  []string
	to       place
	referred []string
}

func (t *table) column(name string) (column, bool) {
	i := slices.IndexFunc(t.columns, func(c column) bool { return c.name == name })
	if i < 0 {
		return column{}, false
	}
	return t.columns[i], true
}

// key is what tells the table's rows apart: its primary key, else the shortest other key, else none.
func (t *table) key() []string {
	if len(t.primary) > 0 {
		return t.primary
	}
	if len(t.keys) == 0 {
		return nil
	}
	return slices.MinFunc(t.keys, func(a, b []string) int {
		if len(a) != len(b) {
			return len(a) - len(b)
		}
		return slices.Compare(a, b)
	})
}

// holds says whether the database itself holds the table's rows to key.
func (t *table) holds(key []string) bool {
	all, named := [][]string{t.primary}, slices.Sorted(slices.Values(key))
	if !t.partly {
		all = append(all, t.keys...)
	}
	return slices.ContainsFunc(all, func(own []string) bool {
		return len(own) > 0 && slices.Equal(slices.Sorted(slices.Values(own)), named)
	})
}

// session is a connection to a database, in a transaction. Its errors are a *work.Failure, or a context's cause.
type session interface {
	words() *dialect
	// answers asks for nothing: is the database there?
	answers(ctx context.Context) error
	// tables are what the database holds, most at the most, and how many more there are.
	tables(ctx context.Context, most int) ([]*table, int, error)
	// table is the one in that place; nil: there is none.
	table(ctx context.Context, at place) (*table, error)
	// query hands take every row of a statement. The row is take's until it returns. When take fails, its error is
	// query's, and the session is over.
	query(ctx context.Context, asked statement, take func(row []value) error) error
	// stream is query for a statement whose rows are taken slowly: the database waits for take between some of them.
	stream(ctx context.Context, asked statement, take func(row []value) error) error
	// release ends the transaction, and with it all that it holds: an owner may alter a table while a page of it goes on
	// its way. What is asked next is in another.
	release(ctx context.Context) error
	close()
}

// limits are how long a database may take, and how many bytes of one value are wanted (0: all of them).
type limits struct {
	statement, lock time.Duration
	value           uint64
}

// opener signs in to the database a job is about.
type opener func(ctx context.Context, within limits) (session, error)

// engine is one kind of database.
type engine interface {
	kind() bridgev1.DatabaseEngine
	title() string
	port() uint16 // the one it usually has
	open(ctx context.Context, at reach, within limits) (session, error)
}

// Database is the adapter.
type Database struct{ engines []engine }

// New is the adapter for databases.
func New() *Database {
	forgetPostgres()
	return &Database{engines: []engine{
		postgres{},
		mysqlEngine{bridgev1.DatabaseEngine_DATABASE_ENGINE_MYSQL, "MySQL"},
		mysqlEngine{bridgev1.DatabaseEngine_DATABASE_ENGINE_MARIADB, "MariaDB"},
		oracle{},
		sqlServer{},
	}}
}

// Kind is Adapter's.
func (*Database) Kind() bridgev1.Adapter { return bridgev1.Adapter_ADAPTER_SQL }

// Takes is Adapter's.
func (*Database) Takes(job *bridgev1.Job) bool {
	return job.GetDiscoverTables() != nil || job.GetReadTable() != nil
}

func (d *Database) engine(kind bridgev1.DatabaseEngine) engine {
	i := slices.IndexFunc(d.engines, func(e engine) bool { return e.kind() == kind })
	if i < 0 {
		return nil
	}
	return d.engines[i]
}

// reach is where a database is, and how to sign in to it.
type reach struct {
	Computer string `json:"computer"`
	Port     uint16 `json:"port"`               // 0: whichever the instance has
	Instance string `json:"instance,omitempty"` // SQL Server's, where the owner gave no port
	Database string `json:"database"`
	Schema   string `json:"schema,omitempty"` // Oracle's; none: the user's own
	User     string `json:"user"`
	Password string `json:"password,omitempty"`
}

func reachOf(resource settings.Resource) (at reach, err error) {
	err = json.Unmarshal(resource.Reach, &at)
	return at, err
}

// Form is Adapter's.
func (d *Database) Form() work.Form {
	var engines []work.Choice
	for _, one := range d.engines {
		engines = append(engines, work.Choice{Value: strconv.Itoa(int(one.kind())), Title: one.title()})
	}
	return work.Form{
		Title: "A database",
		Help: "For software that keeps its data in a database server on this computer or in the office's network. DCS Bridge only " +
			"reads: it never changes anything in the database. Best give it a user of its own that is only allowed to read; " +
			"whoever looks after the database can make one.",
		Fields: []work.Field{
			{Name: "engine", Title: "Kind of database", Default: engines[0].Value, Choices: engines},
			{Name: "computer", Title: `Computer the database runs on (for SQL Server also with its instance: PC\SQLEXPRESS)`, Default: thisComputer},
			{Name: "port", Title: "Port (leave it empty for the usual one)"},
			{Name: "database", Title: "Name of the database (for Oracle: its service name or SID)"},
			{Name: "schema", Title: "Schema (for Oracle only; leave it empty for the user's own tables)"},
			{Name: "user", Title: "User"},
			{Name: "password", Title: "Password", Secret: true},
		},
	}
}

// Offer is Adapter's.
func (d *Database) Offer(values map[string]string) (settings.Resource, error) {
	kind, err := strconv.ParseInt(values["engine"], 10, 32)
	engine := d.engine(bridgev1.DatabaseEngine(kind))
	if err != nil || engine == nil {
		return settings.Resource{}, settings.Wrong("Choose the kind of database.")
	}
	computer, instance, port := strings.TrimSpace(values["computer"]), "", ""
	if _, is := engine.(sqlServer); is {
		if computer, instance, port, err = mssqlNamed(computer); err != nil {
			return settings.Resource{}, settings.Wrong(`Give the instance as SQL Server names it, such as PC\SQLEXPRESS.`)
		}
	}
	at := reach{
		Computer: computer, Port: engine.port(),
		Database: strings.TrimSpace(values["database"]), Schema: strings.TrimSpace(values["schema"]),
		User: strings.TrimSpace(values["user"]), Password: values["password"],
	}
	if at.Computer == "" {
		at.Computer = thisComputer
	}
	switch err := lan.Check(at.Computer); {
	case errors.Is(err, lan.ErrFar):
		return settings.Resource{}, settings.Wrong(
			"DCS Bridge reads databases on this computer or in the office's own network only. DCS itself reads one on the internet.")
	case err != nil:
		return settings.Resource{}, settings.Wrong(
			"Give the name or the IP address of the computer the database runs on, such as localhost.")
	}
	if port = cmp.Or(strings.TrimSpace(values["port"]), strings.TrimSpace(port)); port != "" {
		number, err := strconv.ParseUint(port, 10, 16)
		if err != nil || number == 0 {
			return settings.Resource{}, settings.Wrong("A port is a number from 1 to 65535. %s usually has %d.", engine.title(), engine.port())
		}
		at.Port = uint16(number)
	} else if instance != "" {
		at.Port, at.Instance = 0, instance
	}
	if !named(at.Database) {
		return settings.Resource{}, settings.Wrong("Give the name of the database.")
	}
	if _, has := engine.(oracle); at.Schema != "" && !has {
		return settings.Resource{}, settings.Wrong("%s is read whole: leave the schema empty.", engine.title())
	}
	if at.Schema != "" && !named(at.Schema) {
		return settings.Resource{}, settings.Wrong("That cannot be the name of a schema.")
	}
	if !named(at.User) {
		return settings.Resource{}, settings.Wrong("Give the user DCS Bridge signs in to the database with.")
	}
	if strings.ContainsRune(at.Password, 0) {
		return settings.Resource{}, settings.Wrong("That cannot be the password.")
	}
	where, err := json.Marshal(at) //nolint:gosec // its password too: the vault seals it
	return settings.Resource{Adapter: bridgev1.Adapter_ADAPTER_SQL, Engine: engine.kind(), Reach: where}, err
}

func named(typed string) bool {
	return typed != "" && utf8.ValidString(typed) && utf8.RuneCountInString(typed) <= maxName && !strings.ContainsRune(typed, 0)
}

// Place is Adapter's.
func (d *Database) Place(resource settings.Resource) string {
	at, err := reachOf(resource)
	engine := d.engine(resource.Engine)
	if err != nil || engine == nil {
		return ""
	}
	where := net.JoinHostPort(at.Computer, strconv.Itoa(int(at.Port)))
	if at.Instance != "" {
		where = at.Computer + `\` + at.Instance
	}
	name := at.Database
	if at.Schema != "" {
		name += "/" + at.Schema
	}
	return fmt.Sprintf("%s “%s” on %s, as %s", engine.title(), name, where, at.User)
}

// Look is Adapter's.
func (d *Database) Look(ctx context.Context, resource settings.Resource) bridgev1.ResourceState {
	return stateOf(ctx, d.to(resource))
}

func (d *Database) to(resource settings.Resource) opener {
	return func(ctx context.Context, within limits) (session, error) {
		at, err := reachOf(resource)
		if err != nil {
			return nil, err
		}
		engine := d.engine(resource.Engine)
		if engine == nil { // allowed with a release that knew more
			return nil, work.Fail(bridgev1.JobReason_JOB_REASON_UNSUPPORTED, nil)
		}
		return engine.open(ctx, at, within)
	}
}

// Do is Adapter's.
func (d *Database) Do(
	ctx context.Context, resource settings.Resource, job *bridgev1.Job, out work.Output,
) (*bridgev1.JobFinished, error) {
	return perform(ctx, d.to(resource), job, out)
}

func stateOf(ctx context.Context, open opener) bridgev1.ResourceState {
	is, err := open(ctx, limits{statement: glance, lock: glance})
	if err == nil {
		defer is.close()
		err = is.answers(ctx)
	}
	if err == nil {
		return bridgev1.ResourceState_RESOURCE_STATE_READY
	}
	var why *work.Failure
	switch {
	case errors.As(err, &why) && why.Reason == bridgev1.JobReason_JOB_REASON_UNAUTHORIZED:
		return bridgev1.ResourceState_RESOURCE_STATE_UNAUTHORIZED
	case why != nil && why.Reason == bridgev1.JobReason_JOB_REASON_DRIVER_MISSING:
		return bridgev1.ResourceState_RESOURCE_STATE_DRIVER_MISSING
	default:
		return bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE
	}
}

// perform does a job about the database that open signs in to.
func perform(ctx context.Context, open opener, job *bridgev1.Job, out work.Output) (*bridgev1.JobFinished, error) {
	if asked := job.GetDiscoverTables(); asked != nil {
		return discover(ctx, open, asked, out)
	}
	spec := job.GetReadTable()
	within := limits{
		spec.GetLimits().GetStatementTimeout().AsDuration(), spec.GetLimits().GetLockTimeout().AsDuration(),
		spec.GetLimits().GetMaxValueBytes(),
	}
	r := &reading{
		open: func(ctx context.Context) (session, error) { return open(ctx, within) },
		spec: spec, out: out, until: half(ctx), done: &bridgev1.TableRead{},
	}
	defer r.hangUp()
	if err := r.read(ctx); err != nil {
		return nil, err
	}
	return &bridgev1.JobFinished{
		Outcome: bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED, Result: &bridgev1.JobFinished_TableRead{TableRead: r.done},
	}, nil
}

// half is when half the time ctx has is over: what is read still has to go through the office's line before it is.
func half(ctx context.Context) time.Time {
	now := time.Now()
	end, ends := ctx.Deadline()
	if !ends {
		return now.AddDate(1, 0, 0)
	}
	return now.Add(end.Sub(now) / 2)
}

func discover(
	ctx context.Context, open opener, asked *bridgev1.DiscoverTables, out work.Output,
) (*bridgev1.JobFinished, error) {
	is, err := open(ctx, limits{statement: asked.GetStatementTimeout().AsDuration(), lock: locked})
	if err != nil {
		return nil, err
	}
	defer is.close()
	found, more, err := is.tables(ctx, int(asked.GetMaxTables()))
	if err != nil {
		return nil, err
	}
	text, err := proto.Marshal(catalogue(found, more))
	if err != nil {
		return nil, err
	}
	part := &bridgev1.Part{Content: &bridgev1.Part_Catalog{Catalog: &bridgev1.CatalogPart{}}}
	err = out.Part(part, func(into io.Writer) error {
		_, err := into.Write(text)
		return err
	})
	if err != nil {
		return nil, err
	}
	return &bridgev1.JobFinished{Outcome: bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED}, nil
}

// catalogue is what a database holds, as the protocol says it.
func catalogue(found []*table, more int) *bridgev1.TableCatalog {
	all := &bridgev1.TableCatalog{LeftOut: uint32(min(max(more, 0), math.MaxInt32))} //nolint:gosec // it fits
	for _, t := range found {
		one := &bridgev1.FoundTable{Table: ref(t.place), IsView: t.view, PrimaryKey: t.key(), EstimatedRows: t.rows}
		for _, c := range t.columns {
			one.Columns = append(one.Columns, &bridgev1.FoundColumn{
				Name: c.name, DeclaredType: short(c.declared), Nullable: c.nullable, Cursor: c.cursor, Indexed: c.indexed, Moved: c.moved,
			})
		}
		for _, f := range t.foreign {
			one.ForeignKeys = append(one.ForeignKeys, &bridgev1.FoundForeignKey{
				Columns: f.columns, ReferredTable: ref(f.to), ReferredColumns: f.referred,
			})
		}
		all.Tables = append(all.Tables, one)
	}
	return all
}

func ref(at place) *bridgev1.TableRef {
	return &bridgev1.TableRef{Namespace: at.namespace, Name: at.name}
}

// short is a type's name as people see it: some list every value they may have.
func short(declared string) string {
	if utf8.RuneCountInString(declared) <= maxDeclared {
		return declared
	}
	return string([]rune(declared)[:maxDeclared])
}
