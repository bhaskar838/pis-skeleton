package database

import (
	"context"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"testing"

	"dcs-pis.app/bridge/agent/internal/odbc"
	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// witness is a database that has whatever table a job names, with the columns the job names: the worst case for the
// statements about it. It notes them, and has no rows.
type witness struct {
	dialect *dialect
	base    string // the type of its columns
	columns []string
	asked   []statement
}

func (w *witness) words() *dialect { return w.dialect }

func (*witness) answers(context.Context) error { return nil }

func (*witness) close() {}

func (*witness) release(context.Context) error { return nil }

func (*witness) tables(context.Context, int) ([]*table, int, error) { return nil, 0, nil }

func (w *witness) table(_ context.Context, at place) (*table, error) {
	t := &table{place: at}
	for _, name := range w.columns {
		if _, there := t.column(name); !there {
			t.columns = append(t.columns, column{
				name: name, base: w.base, declared: w.base, cursor: bridgev1.CursorKind_CURSOR_KIND_INTEGER,
			})
		}
	}
	return t, nil
}

func (w *witness) query(_ context.Context, asked statement, take func([]value) error) error {
	w.asked = append(w.asked, asked)
	if asked.rows == 1 && len(asked.gives) == 1 { // a column's highest value, or up to where it can be read
		return take([]value{whole("7")})
	}
	return nil
}

func (w *witness) stream(ctx context.Context, asked statement, take func([]value) error) error {
	return w.query(ctx, asked, take)
}

// statementsOf are what reading a table as spec says asks of the database.
func statementsOf(t *testing.T, w *witness, spec *bridgev1.ReadTable) []statement {
	t.Helper()
	w.columns = append(slices.Clone(spec.GetKey()), spec.GetCursor(), "other")
	w.columns = slices.DeleteFunc(w.columns, func(name string) bool { return name == "" })
	open := func(context.Context, limits) (session, error) { return w, nil }
	_, err := perform(t.Context(), open, &bridgev1.Job{Spec: &bridgev1.Job_ReadTable{ReadTable: spec}}, &kept{})
	if err != nil {
		t.Fatalf("%v: %v", spec, err)
	}
	return w.asked
}

// apart takes a statement's quoted names out of it. What the agent itself writes between ' and ' stays.
func apart(d *dialect, text string) (rest string, names []string) {
	var kept strings.Builder
	for text != "" {
		switch {
		case text[0] == '\'':
			end := strings.IndexByte(text[1:], '\'') + 2
			kept.WriteString(text[:end])
			text = text[end:]
		case strings.HasPrefix(text, d.open):
			var name strings.Builder
			text = text[len(d.open):]
			for {
				before, after, _ := strings.Cut(text, d.shut)
				name.WriteString(before)
				if text = after; !strings.HasPrefix(text, d.shut) {
					break
				}
				name.WriteString(d.shut)
				text = text[len(d.shut):]
			}
			names = append(names, name.String())
			kept.WriteString("<name>")
		default:
			kept.WriteByte(text[0])
			text = text[1:]
		}
	}
	return kept.String(), names
}

// literals are the values MySQL's statements hold: no word, and no quote but around hexadecimal digits.
const literals = `(?:TRUE|FALSE|NULL|-?[0-9]+(?:\.[0-9]+)?|-?[0-9](?:\.[0-9]+)?e[+-][0-9]+|(?:_utf8mb4 )?x'[0-9a-f]*'|` +
	`CAST\(_utf8mb4 x'[0-9a-f]*' AS DECIMAL\(65, 30\)\))`

// FuzzReadTable: a job about a table can only name it, its columns and values. Whatever it names them, the statements
// are those of a job that names plain letters: nothing a job says is ever read as a word of one (ADR-0177 §2).
func FuzzReadTable(f *testing.F) {
	bases := []string{
		"", "int", "varchar", "datetime2", "sql_variant", "timestamp", "enum", "decimal", "double", "varbinary", "clob",
		"timestamp with time zone", "interval day to second", "json", "bit",
	}
	dialects := []*dialect{
		postgresWords, mysqlWords, mssqlWords, oracleWords(0, false), oracleWords(1<<20, true),
		odbcWords(odbc.About{Quote: `"`}), odbcWords(odbc.About{Quote: "`", System: accessSystem}),
		odbcWords(odbc.About{Quote: "["}),
	}
	hostile := []string{
		`x"; DROP TABLE y; --`, "x`; DELETE FROM y; #", "x]; EXEC xp_cmdshell 'dir' --", "' OR ''='", `a\`, "a\x00b", "?", "$1",
		"@p1", ":1", "a.b", `""`, "]]", "``", "名前", "/*", "1", "-1.5", "1e9", `\x`, `\x00'`, "2026-01-01T00:00:00Z", "NaN",
	}
	for i, words := range hostile {
		next := hostile[(i+1)%len(hostile)]
		for n := range len(dialects) { // each with every engine, and between them every shape of a job
			shape := uint8((i*5 + n*7) % 64)
			f.Add(uint8(n), uint8(i+n), shape, "public", words, words, next, next, words, int64(i))
		}
	}
	f.Fuzz(func(t *testing.T, among, of, shape uint8, namespace, name, first, second, cursor, text string, number int64) {
		words, base := dialects[int(among)%len(dialects)], bases[int(of)%len(bases)]
		spec := func(namespace, name, first, second, cursor string, given *bridgev1.Value) *bridgev1.ReadTable {
			return job(func(s *bridgev1.ReadTable) {
				s.Table = &bridgev1.TableRef{Namespace: namespace, Name: name}
				s.Key = [][]string{{first}, {first, second}, nil, {first, second}}[shape%4]
				if shape&4 != 0 {
					s.Cursor = cursor
				}
				if shape&8 != 0 && s.GetCursor() != "" {
					s.Since = given
				}
				for range len(s.GetKey()) * int(shape>>4&1) {
					s.Position = append(s.Position, given)
				}
				if s.GetPosition() != nil && s.GetSince() != nil {
					s.Position = append(s.Position, given)
				}
			})
		}
		given := &bridgev1.Value{Kind: &bridgev1.Value_Text{Text: text}}
		if shape&32 != 0 {
			given = &bridgev1.Value{Kind: &bridgev1.Value_Whole{Whole: number}}
		}
		said := spec(namespace, name, first, second, cursor, given)
		if protocol.Check(said) != nil {
			t.Skip("the agent refuses it")
		}
		// the same job in plain letters: what is one name in the first is one in the second
		letters := map[string]string{"": "", "other": "other"}
		plain := func(name string) string {
			if _, there := letters[name]; !there {
				letters[name] = fmt.Sprintf("n%d", len(letters))
			}
			return letters[name]
		}
		harmless := &bridgev1.Value{Kind: &bridgev1.Value_Text{Text: "v"}}
		twin := spec(plain(namespace), plain(name), plain(first), plain(second), plain(cursor), harmless)

		asked := statementsOf(t, &witness{dialect: words, base: base}, said)
		expected := statementsOf(t, &witness{dialect: words, base: base}, twin)
		if len(asked) != len(expected) || len(asked) == 0 {
			t.Fatalf("%d statements, not %d", len(asked), len(expected))
		}
		mayName := []string{namespace, name, first, second, cursor, "other", "MIN_ACTIVE_ROWVERSION_1"}
		for i, one := range asked {
			rest, names := apart(words, one.text)
			if like, _ := apart(words, expected[i].text); rest != like {
				t.Errorf("a job changed a statement:\n%s\n%s", rest, like)
			}
			if !strings.HasPrefix(rest, "SELECT ") || strings.Contains(rest, ";") {
				t.Errorf("not one SELECT: %s", rest)
			}
			for _, named := range names {
				if !slices.Contains(mayName, named) {
					t.Errorf("the job names no %q: %s", named, one.text)
				}
			}
			if words == mysqlWords { // whose values are written into the statement
				written, _ := apart(words, mysqlWritten(one))
				holds := strings.ReplaceAll(regexp.QuoteMeta(rest), `\?`, literals)
				if !regexp.MustCompile("^" + holds + "$").MatchString(written) {
					t.Errorf("a value is more than a value: %s", written)
				}
			}
		}
	})
}
