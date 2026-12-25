package database

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"strconv"
	"strings"

	"dcs-pis.app/bridge/agent/internal/odbc"
	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// DataSources is the adapter for what this computer's ODBC drivers read (ADR-0179): a data source somebody has set up,
// or an Access file. A driver runs in a process of its own, and gets the same statements as any other database here.
type DataSources struct {
	start     func(bits int) (odbc.Process, error)
	installed func() ([]odbc.Installation, error)
	files     bool // Access files too: Windows has drivers for them
}

// NewDataSources is the adapter for ODBC. start starts a helper for drivers of that many bits.
func NewDataSources(start func(bits int) (odbc.Process, error)) *DataSources {
	return &DataSources{start: start, installed: odbc.Installed, files: runtime.GOOS == "windows"}
}

// NewAccessFiles is the adapter as Windows has it, on any system, with a stand-in for its drivers (tests/bridge).
func NewAccessFiles(start func(bits int) (odbc.Process, error)) *DataSources {
	return &DataSources{start: start, installed: odbc.Installed, files: true}
}

// Kind is Adapter's.
func (*DataSources) Kind() bridgev1.Adapter { return bridgev1.Adapter_ADAPTER_ODBC }

// Takes is Adapter's.
func (*DataSources) Takes(job *bridgev1.Job) bool {
	return job.GetDiscoverTables() != nil || job.GetReadTable() != nil
}

// source is a data source (Name, and its driver's Bits) or an Access File, and how to sign in to it.
type source struct {
	Name     string `json:"name,omitempty"`
	Bits     int    `json:"bits,omitempty"`
	File     string `json:"file,omitempty"`
	User     string `json:"user,omitempty"`
	Password string `json:"password,omitempty"`
}

const accessFile = "file"

// A driver changes some values: PostgreSQL's gives a date that never ends as today's.
const ownReader = "PostgreSQL, MySQL, MariaDB, SQL Server and Oracle are read more exactly without a driver: choose “A database” " +
	"for them."

// Form is Adapter's.
func (d *DataSources) Form() work.Form {
	var choices []work.Choice
	if d.files {
		choices = append(choices, work.Choice{Value: accessFile, Title: "An Access file (.mdb or .accdb)"})
	}
	found, _ := d.installed() //nolint:errcheck // those that can be seen are offered
	for _, one := range found {
		title := fmt.Sprintf("%s (%s, %d-bit)", one.Name, one.Driver, one.Bits)
		if !d.files { // where all have as many
			title = fmt.Sprintf("%s (%s)", one.Name, one.Driver)
		}
		choices = append(choices, work.Choice{Value: strconv.Itoa(one.Bits) + ":" + one.Name, Title: title})
	}
	if !d.files {
		if len(choices) == 0 {
			choices = []work.Choice{{Title: "This computer has no data source yet"}}
		}
		return work.Form{
			Title: "An ODBC data source",
			Help: "For software that keeps its data in a database this computer has an ODBC driver for. DCS Bridge only reads: it " +
				"never changes anything. A data source is in this list once it is set up for the whole computer in unixODBC's " +
				"file /etc/odbc.ini. " + ownReader,
			Fields: []work.Field{
				{Name: "source", Title: "What to read", Default: choices[0].Value, Choices: choices},
				{Name: "user", Title: "User, if it asks for one"},
				{Name: "password", Title: "Password, if it has one", Secret: true},
			},
		}
	}
	return work.Form{
		Title: "An Access file or an ODBC data source",
		Help: "For software that keeps its data in a Microsoft Access file, or in a database this computer has an ODBC driver for. " +
			"DCS Bridge only reads: it never changes anything. A data source is in this list once it is set up in Windows' “ODBC " +
			"Data Sources”, under “System DSN”. " + ownReader,
		Fields: []work.Field{
			{Name: "source", Title: "What to read", Default: accessFile, Choices: choices},
			{Name: "file", Title: `Only for an Access file: where it is, such as D:\Billing\data.mdb`},
			{Name: "user", Title: "User, if it asks for one"},
			{Name: "password", Title: "Password, if it has one", Secret: true},
		},
	}
}

// Offer is Adapter's.
func (d *DataSources) Offer(values map[string]string) (settings.Resource, error) {
	at := source{User: strings.TrimSpace(values["user"]), Password: values["password"]}
	if chosen := values["source"]; chosen == accessFile && d.files {
		at.File = strings.Trim(strings.TrimSpace(values["file"]), `"`) // as Windows' "Copy as path" gives it
		if err := isFile(at.File); err != nil {
			return settings.Resource{}, err
		}
	} else {
		found, err := d.installed()
		i := slices.IndexFunc(found, func(one odbc.Installation) bool {
			return strconv.Itoa(one.Bits)+":"+one.Name == chosen
		})
		switch {
		case i < 0 && !d.files && len(found) == 0:
			return settings.Resource{}, errors.Join(settings.Wrong(
				"This computer has no data source. Set one up in /etc/odbc.ini first, with the driver its software came with."), err)
		case i < 0:
			return settings.Resource{}, errors.Join(settings.Wrong("Choose what to read."), err)
		}
		at.Name, at.Bits = found[i].Name, found[i].Bits
	}
	if at.User != "" && !named(at.User) {
		return settings.Resource{}, settings.Wrong("That cannot be the user.")
	}
	if strings.ContainsAny(at.Password, "\x00\r\n") {
		return settings.Resource{}, settings.Wrong("That cannot be the password.")
	}
	where, err := json.Marshal(at) //nolint:gosec // its password too: the vault seals it
	return settings.Resource{Adapter: bridgev1.Adapter_ADAPTER_ODBC, Reach: where}, err
}

func isFile(path string) error {
	if !filepath.IsAbs(path) || strings.ContainsAny(path, "\x00\r\n") {
		return settings.Wrong(`Give the Access file's full name, such as D:\Billing\data.mdb.`)
	}
	if strings.HasPrefix(path, `\\`) {
		return settings.Wrong("DCS Bridge reads an Access file on this computer. For one on another computer, install DCS Bridge " +
			"there, or let it watch the shared folder instead.")
	}
	if strings.ContainsAny(path, ";{}") {
		return settings.Wrong("Windows' driver for Access cannot open a file with a ; or a { or } in its name or its folder's. " +
			"Rename it, or move the file.")
	}
	switch about, err := os.Stat(path); {
	case errors.Is(err, fs.ErrNotExist):
		return settings.Wrong("There is no such file on this computer.")
	case errors.Is(err, fs.ErrPermission):
		return settings.Wrong(`DCS Bridge may not open that folder. Give “NT SERVICE\DCSBridge” the right to read it (the folder's ` +
			"Properties, Security).")
	case err != nil:
		return settings.Wrong("That file cannot be opened.")
	case about.IsDir():
		return settings.Wrong("That is a folder. Give the name of the Access file in it.")
	}
	return nil
}

func sourceOf(resource settings.Resource) (at source, err error) {
	err = json.Unmarshal(resource.Reach, &at)
	return at, err
}

// Place is Adapter's.
func (d *DataSources) Place(resource settings.Resource) string {
	at, err := sourceOf(resource)
	switch {
	case err != nil:
		return ""
	case at.File != "":
		return at.File
	case !d.files:
		return fmt.Sprintf("Data source “%s”", at.Name)
	default:
		return fmt.Sprintf("Data source “%s” (%d-bit)", at.Name, at.Bits)
	}
}

// Look is Adapter's.
func (d *DataSources) Look(ctx context.Context, resource settings.Resource) bridgev1.ResourceState {
	return stateOf(ctx, d.to(resource))
}

// Do is Adapter's.
func (d *DataSources) Do(
	ctx context.Context, resource settings.Resource, job *bridgev1.Job, out work.Output,
) (*bridgev1.JobFinished, error) {
	return perform(ctx, d.to(resource), job, out)
}

func (d *DataSources) to(resource settings.Resource) opener {
	return func(ctx context.Context, within limits) (session, error) {
		at, err := sourceOf(resource)
		if err != nil {
			return nil, err
		}
		var first error
		for _, way := range at.ways() {
			client, err := odbc.Dial(ctx, func() (odbc.Process, error) { return d.start(way.bits) },
				&odbc.Open{Connection: way.connection, Within: min(within.statement, dialling)})
			if err == nil {
				is := client.About()
				return &odbcSession{client: client, within: within, dialect: odbcWords(is), partly: is.System != accessSystem}, nil
			}
			err = odbcSaid(ctx, err)
			var why *work.Failure
			if !errors.As(err, &why) || why.Reason == bridgev1.JobReason_JOB_REASON_UNAUTHORIZED {
				return nil, err
			}
			// Another driver may still read it. If none does, the one that got furthest says why.
			if first == nil || missing(first) {
				first = err
			}
		}
		return nil, first
	}
}

func missing(err error) bool {
	var why *work.Failure
	return errors.As(err, &why) && why.Reason == bridgev1.JobReason_JOB_REASON_DRIVER_MISSING
}

// way is one way to open a source.
type way struct {
	bits       int
	connection string
}

const (
	// Office's driver, which reads both kinds of file, and Windows' own, which every Windows has for 32-bit programs.
	aceDriver = "Microsoft Access Driver (*.mdb, *.accdb)"
	jetDriver = "Microsoft Access Driver (*.mdb)"
)

func (s source) ways() []way {
	signIn := ""
	if s.User != "" {
		signIn += "UID=" + braced(s.User) + ";"
	}
	if s.Password != "" {
		signIn += "PWD=" + braced(s.Password) + ";"
	}
	if s.File == "" {
		return []way{{s.Bits, "DSN=" + s.Name + ";" + signIn}} // no name of a data source needs braces
	}
	of := func(driver string) string {
		return "Driver={" + driver + "};DBQ=" + s.File + ";ReadOnly=1;" + signIn
	}
	all := []way{{64, of(aceDriver)}, {32, of(aceDriver)}}
	if !strings.EqualFold(filepath.Ext(s.File), ".accdb") {
		all = append(all, way{32, of(jetDriver)})
	}
	return all
}

// braced is a value in a connection string. Braces are for those that could not be told without: Access' drivers know of
// none, and take a value as it is, up to the next semicolon.
func braced(value string) string {
	if !strings.Contains(value, ";") && !strings.HasPrefix(value, "{") && value == strings.TrimSpace(value) {
		return value
	}
	return "{" + strings.ReplaceAll(value, "}", "}}") + "}"
}

// odbcSaid is err as the engine wants it.
func odbcSaid(ctx context.Context, err error) error {
	if ctx.Err() != nil {
		return context.Cause(ctx)
	}
	var trouble *odbc.Trouble
	switch {
	case errors.As(err, &trouble):
		return work.Fail(odbcReason(trouble), trouble)
	case errors.Is(err, odbc.ErrHelper): // it is the driver that ends one
		return work.Fail(bridgev1.JobReason_JOB_REASON_SOURCE_ERROR, err)
	case errors.Is(err, odbc.ErrNoHelper), errors.Is(err, odbc.ErrUnfit):
		return work.Fail(bridgev1.JobReason_JOB_REASON_DRIVER_MISSING, err)
	default:
		return err
	}
}

const (
	accessPassword = -1905 // Not a valid password
	accessNoRight  = -1907 // Record(s) cannot be read; no read permission
)

func odbcReason(is *odbc.Trouble) bridgev1.JobReason {
	switch {
	case slices.Contains([]string{"IM002", "IM003", "IM014"}, is.State), // no such source or driver; one of other bits
		is.State == "01000" && is.During == odbc.Connecting: // unixODBC's, for a library that is not there
		return bridgev1.JobReason_JOB_REASON_DRIVER_MISSING
	case strings.HasPrefix(is.State, "28"), is.State == "42501", is.Native == accessPassword, is.Native == accessNoRight:
		return bridgev1.JobReason_JOB_REASON_UNAUTHORIZED
	case strings.HasPrefix(is.State, "HYT"), is.State == "57014": // the latter is PostgreSQL's own, and Db2's
		return bridgev1.JobReason_JOB_REASON_TIMED_OUT
	case is.During == odbc.Connecting, strings.HasPrefix(is.State, "08"):
		return bridgev1.JobReason_JOB_REASON_UNREACHABLE
	case is.State == "42S02", is.State == "S0002": // dropped while it was read
		return bridgev1.JobReason_JOB_REASON_TABLE_NOT_FOUND
	default:
		return bridgev1.JobReason_JOB_REASON_SOURCE_ERROR
	}
}

// accessSystem is what Access' drivers say they read.
const accessSystem = "ACCESS"

// odbcWords are a data source's: the names of its tables are quoted as its driver says.
func odbcWords(is odbc.About) *dialect {
	d := &dialect{open: is.Quote, shut: is.Quote, place: question, limit: nowhere, plain: true}
	if is.Quote == "[" {
		d.shut = "]"
	}
	if is.System == accessSystem || is.System == "Microsoft SQL Server" {
		d.limit = topFirst // its driver would sort the whole table for every page
	}
	return d
}

type odbcSession struct {
	client  *odbc.Client
	within  limits
	dialect *dialect
	partly  bool // see table: PostgreSQL's driver keeps to itself which rows an index is of. Access has no such index.
}

func (s *odbcSession) words() *dialect { return s.dialect }

func (s *odbcSession) close() { s.client.Close() }

// release has nothing to end: the driver's transaction is over with each answer (odbc.Source).
func (*odbcSession) release(context.Context) error { return nil }

// answers: it signed in, and there is no question every driver takes.
func (*odbcSession) answers(context.Context) error { return nil }

func (s *odbcSession) query(ctx context.Context, asked statement, take func([]value) error) error {
	ask := &odbc.Ask{Text: asked.text, Rows: asked.rows, Largest: s.within.value, Within: s.within.statement}
	for i, v := range asked.values {
		ask.Bound = append(ask.Bound, odbcBound(v, asked.columns[i].driver))
	}
	var row []value
	var taken error
	err := s.client.Ask(ctx, ask, func(cells []odbc.Cell) error {
		row = row[:0]
		for i, cell := range cells {
			// some drivers no longer know what the highest of a column's dates is
			if cell.Kind == odbc.Text && i < len(asked.gives) && asked.gives[i].driver.Kind() == odbc.Moment {
				cell.Kind = odbc.Moment
			}
			row = append(row, odbcValue(cell))
		}
		taken = take(row)
		return taken
	})
	if err != nil && taken == nil {
		return odbcSaid(ctx, err)
	}
	return err
}

func (s *odbcSession) stream(ctx context.Context, asked statement, take func([]value) error) error {
	return s.query(ctx, asked, take)
}

// odbcBound is a value as a driver takes it for a column: as text, with the column's own type.
func odbcBound(v value, beside odbc.Column) odbc.Bound {
	bound := odbc.Bound{Type: beside.Type, Digits: beside.Digits, Size: beside.Size}
	text := ""
	switch v := v.(type) {
	case string:
		text = v
	case whole:
		text = string(v)
	case bool:
		if text = "0"; v {
			text = "1"
		}
	default:
		return bound
	}
	bound.Text = &text
	return bound
}

var digits = regexp.MustCompile(`^-?[0-9]+$`)

func odbcValue(cell odbc.Cell) value {
	switch cell.Kind {
	case odbc.Null:
		return nil
	case odbc.Truth:
		return cell.Text == "true"
	case odbc.Whole:
		if text := strings.TrimSpace(cell.Text); digits.MatchString(text) {
			return whole(text)
		}
		return exact(cell.Text)
	case odbc.Decimal:
		return exact(cell.Text)
	case odbc.Float:
		return float(cell.Text)
	case odbc.Moment:
		return moment(cell.Text)
	case odbc.Bytes:
		return hexed(cell.Raw)
	default: // Text, Day, Clock
		return cell.Text
	}
}

func odbcCursor(of odbc.Column) bridgev1.CursorKind {
	switch of.Kind() {
	case odbc.Whole:
		return bridgev1.CursorKind_CURSOR_KIND_INTEGER
	case odbc.Decimal, odbc.Float:
		return bridgev1.CursorKind_CURSOR_KIND_NUMBER
	case odbc.Moment, odbc.Day:
		return bridgev1.CursorKind_CURSOR_KIND_DATETIME
	default:
		return bridgev1.CursorKind_CURSOR_KIND_UNSPECIFIED
	}
}

func (s *odbcSession) tables(ctx context.Context, most int) ([]*table, int, error) {
	return s.look(ctx, &odbc.Look{Most: most})
}

func (s *odbcSession) table(ctx context.Context, at place) (*table, error) {
	found, _, err := s.look(ctx, &odbc.Look{Only: &odbc.Place{Schema: at.namespace, Name: at.name}, Most: 1})
	if err != nil || len(found) == 0 {
		return nil, err
	}
	return found[0], nil
}

func (s *odbcSession) look(ctx context.Context, asked *odbc.Look) (all []*table, more int, err error) {
	found, more, err := s.client.Look(ctx, asked, s.within.statement)
	if err != nil {
		return nil, 0, odbcSaid(ctx, err)
	}
	for i := range found {
		if !s.readable(&found[i]) {
			more++
			continue
		}
		t, err := s.described(ctx, &found[i])
		if err != nil {
			return nil, 0, err
		}
		all = append(all, t)
	}
	return all, more, nil
}

// plainName is a name no statement has to quote.
var plainName = regexp.MustCompile(`^[\pL_][\pL\pM\pN_$#@]*$`)

// readable leaves out a table that cannot be named, or could not be described.
func (s *odbcSession) readable(t *odbc.Table) bool {
	if s.dialect.open != "" {
		return len(t.Columns) > 0
	}
	t.Columns = slices.DeleteFunc(t.Columns, func(c odbc.Column) bool { return !plainName.MatchString(c.Name) })
	return len(t.Columns) > 0 && plainName.MatchString(t.Name) && (t.Schema == "" || plainName.MatchString(t.Schema))
}

// described is a table as every engine describes one.
func (s *odbcSession) described(ctx context.Context, from *odbc.Table) (*table, error) {
	t := &table{
		place: place{from.Schema, from.Name}, view: from.View, rows: from.Rows, primary: from.Primary, partly: s.partly,
	}
	leads := map[string]bool{}
	for _, index := range from.Indexes {
		leads[index.Columns[0]] = true
	}
	for _, c := range from.Columns {
		t.columns = append(t.columns, column{
			name: c.Name, declared: c.Declared, nullable: c.Nullable, cursor: odbcCursor(c), indexed: leads[c.Name], driver: c,
		})
	}
	for _, f := range from.Foreign {
		t.foreign = append(t.foreign, reference{f.Columns, place{f.To.Schema, f.To.Name}, f.Referred})
	}
	for _, index := range from.Indexes {
		if index.Unique && !slices.ContainsFunc(index.Columns, t.mayLack) {
			t.keys = append(t.keys, index.Columns)
		}
	}
	if from.Keyed || len(t.keys) > 0 {
		return t, nil
	}
	return t, s.guessKey(ctx, t, from.Indexes)
}

func (t *table) mayLack(name string) bool {
	of, there := t.column(name)
	return !there || of.nullable
}

// primaryIndex is what Access calls the index of a table's primary key.
const primaryIndex = "PrimaryKey"

// guessKey finds the key of a table whose driver knows of none and says that any column may be empty, as Access' does.
// Access itself holds the index it calls PrimaryKey to one row for a value, and none without; a program may call it
// anything. A unique index in which no row lacks a value serves as well: a later sync sees when one does.
func (s *odbcSession) guessKey(ctx context.Context, t *table, indexes []odbc.Index) error {
	unique := slices.DeleteFunc(slices.Clone(indexes), func(i odbc.Index) bool { return !i.Unique })
	slices.SortStableFunc(unique, func(a, b odbc.Index) int {
		if own := strings.EqualFold(a.Name, primaryIndex); own != strings.EqualFold(b.Name, primaryIndex) {
			if own {
				return -1
			}
			return 1
		}
		return len(a.Columns) - len(b.Columns)
	})
	for _, index := range unique {
		lacks := false
		err := s.query(ctx, s.dialect.lacks(t, index.Columns), func([]value) error { lacks = true; return nil })
		if err != nil {
			return err
		}
		if lacks {
			continue
		}
		if t.partly {
			t.keys = [][]string{index.Columns}
		} else {
			t.primary = index.Columns
		}
		for i := range t.columns {
			if slices.Contains(index.Columns, t.columns[i].name) {
				t.columns[i].nullable = false
			}
		}
		return nil
	}
	return nil
}
