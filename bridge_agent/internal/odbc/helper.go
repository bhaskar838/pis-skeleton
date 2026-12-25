package odbc

import (
	"bufio"
	"encoding/gob"
	"errors"
	"io"
	"slices"
)

const (
	// Speaks is the version of the conversation between an agent and its helper. The two come together, but a helper the
	// installer brought may meet a newer agent.
	Speaks = 1
	// Rows go to the agent some at a time.
	someRows  = 500
	someBytes = 256 << 10
)

// Source is an open data source, as the helper needs it: the driver manager's (manager.go), or a test's.
type Source interface {
	About() About
	// Find lists the tables and views, or the one named.
	Find(only *Place) ([]Table, error)
	// Describe says what one of them holds.
	Describe(t *Table) error
	// Ask hands take each row of a SELECT, which is take's until it returns.
	Ask(asked *Ask, take func([]Cell) error) error
	Close()
}

// Converse answers an agent's questions until it has no more.
func Converse(input io.Reader, output io.Writer, open func(*Open) (Source, error)) error {
	out := bufio.NewWriter(output)
	say, heard := gob.NewEncoder(out), gob.NewDecoder(bufio.NewReader(input))
	tell := func(reply *Reply) error { return errors.Join(say.Encode(reply), out.Flush()) }
	if err := tell(&Reply{Speaks: Speaks, Done: true}); err != nil {
		return err
	}
	var is Source
	defer func() {
		if is != nil {
			is.Close()
		}
	}()
	for {
		var asked Request
		if err := heard.Decode(&asked); err != nil {
			if errors.Is(err, io.EOF) {
				return nil
			}
			return err
		}
		last, err := &Reply{Done: true}, error(nil)
		switch {
		case asked.Open != nil && is == nil:
			if is, err = open(asked.Open); err == nil {
				about := is.About()
				last.About = &about
			}
		case asked.Look != nil && is != nil:
			last.More, err = look(is, asked.Look, tell)
		case asked.Ask != nil && is != nil:
			err = rows(is, asked.Ask, tell)
		default:
			return errors.New("a question out of turn")
		}
		if err != nil && !errors.As(err, &last.Trouble) {
			return err // the agent has gone
		}
		if err := tell(last); err != nil {
			return err
		}
	}
}

func look(is Source, asked *Look, tell func(*Reply) error) (more int, err error) {
	found, err := is.Find(asked.Only)
	if err != nil {
		return 0, err
	}
	slices.SortFunc(found, func(a, b Table) int {
		return slices.Compare([]string{a.Schema, a.Name}, []string{b.Schema, b.Name})
	})
	if more = max(0, len(found)-asked.Most); more > 0 {
		found = found[:asked.Most]
	}
	for i := range found {
		t := &found[i]
		if err := is.Describe(t); err != nil {
			var why *Trouble
			if asked.Only != nil || !errors.As(err, &why) {
				return 0, err
			}
			t.Columns = nil // one that cannot be opened (a link to a file that has gone) hides no other
		}
		if err := tell(&Reply{Tables: found[i : i+1]}); err != nil {
			return 0, err
		}
	}
	return more, nil
}

func rows(is Source, asked *Ask, tell func(*Reply) error) error {
	var some [][]Cell
	size := 0
	send := func() error {
		if len(some) == 0 {
			return nil
		}
		err := tell(&Reply{Rows: some})
		some, size = some[:0], 0
		return err
	}
	err := is.Ask(asked, func(row []Cell) error {
		some = append(some, slices.Clone(row))
		for _, cell := range row {
			size += len(cell.Text) + len(cell.Raw) + 8
		}
		if len(some) >= someRows || size >= someBytes {
			return send()
		}
		return nil
	})
	return errors.Join(send(), err)
}
