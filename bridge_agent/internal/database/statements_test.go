package database

import (
	"encoding/json"
	"os"
	"regexp"
	"strconv"
	"testing"
)

const plans = "../../../contracts/examples/bridge/read_plans.json"

var dialects = map[string]*dialect{"postgres": postgresWords, "mysql": mysqlWords, "mssql": mssqlWords, "oracle": oracleWords(0, false)}

type plan struct {
	Tables []struct {
		Table struct {
			Namespace string
			Name      string
			Columns   []string
		}
		Reads []struct {
			Read struct {
				What     string
				Order    []string
				Key      []string
				Cursor   string
				Since    any
				Position []any
				Limit    uint64
			}
			Written map[string]struct {
				Statement string
				Values    []any
			}
		}
	}
}

// given is a value of the fixture, as a statement binds it.
func given(v any) value {
	if number, is := v.(float64); is {
		return whole(strconv.FormatFloat(number, 'f', -1, 64))
	}
	return v
}

func givenAll(values []any) (all []value) {
	for _, v := range values {
		all = append(all, given(v))
	}
	return all
}

var places = regexp.MustCompile(`\$\d+|@p\d+|:\d+`)

// The connectors that read a database DCS reaches itself write the same statements: the fixture is made of theirs.
func TestStatementsAreTheConnectors(t *testing.T) {
	text, err := os.ReadFile(plans)
	if err != nil {
		t.Fatal(err)
	}
	var fixture plan
	if err := json.Unmarshal(text, &fixture); err != nil {
		t.Fatal(err)
	}
	checked := 0
	for _, about := range fixture.Tables {
		of := &table{place: place{about.Table.Namespace, about.Table.Name}}
		for _, name := range about.Table.Columns {
			of.columns = append(of.columns, column{name: name})
		}
		for _, one := range about.Reads {
			for engine, want := range one.Written {
				d, read := dialects[engine], one.Read
				var is statement
				switch read.What {
				case "page":
					is = d.page(of, read.Order, changes{since: given(read.Since)}, givenAll(read.Position), read.Limit)
				case "whole":
					is = d.all(of, read.Limit)
				case "high_water":
					is = d.highest(of, read.Cursor, nil)
				case "not_a_key":
					is = d.repeats(of, read.Key)
				case "probe":
					is = d.probe()
				default:
					t.Fatalf("the agent does not know %q", read.What)
				}
				number := 0
				written := places.ReplaceAllStringFunc(is.text, func(mark string) string {
					number++
					if mark != d.place(number) {
						t.Errorf("%s: %s is the value of place %d", engine, mark, number)
					}
					return "?"
				})
				if written != want.Statement {
					t.Errorf("%s, %s:\n%s\nnot\n%s", engine, read.What, written, want.Statement)
				}
				values := givenAll(want.Values)
				if len(values) != len(is.values) {
					t.Fatalf("%s, %s: %v, not %v", engine, read.What, is.values, values)
				}
				for i := range values {
					if values[i] != is.values[i] {
						t.Errorf("%s, %s: %v, not %v", engine, read.What, is.values, values)
					}
				}
				checked++
			}
		}
	}
	if checked != 3*9*4 {
		t.Errorf("%d statements were compared", checked)
	}
}
