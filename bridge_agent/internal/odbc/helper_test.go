package odbc

import (
	"context"
	"encoding/gob"
	"errors"
	"io"
	"slices"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"
)

// told is a data source that does what a test says.
type told struct {
	tables []Table
	ask    func(take func([]Cell) error) error
	closed bool
}

func (*told) About() About { return About{System: "TOLD", Quote: `"`} }

func (d *told) Find(only *Place) (found []Table, _ error) {
	for _, one := range d.tables {
		if only == nil || one.Place == *only {
			found = append(found, one)
		}
	}
	return found, nil
}

func (*told) Describe(t *Table) error {
	if strings.HasPrefix(t.Name, "broken") {
		return &Trouble{State: "HY000", During: "columns"}
	}
	t.Columns = []Column{{Name: "id", Type: 4}}
	return nil
}

func (d *told) Ask(_ *Ask, take func([]Cell) error) error { return d.ask(take) }

func (d *told) Close() { d.closed = true }

type pipes struct {
	io.Reader
	io.Writer
	hangUp, kill func()
	gone         chan struct{}
}

func (p pipes) End()  { p.hangUp(); <-p.gone }
func (p pipes) Kill() { p.kill(); <-p.gone }

// beside runs work as a helper would be, at the other end of two pipes.
func beside(work func(input io.Reader, output io.Writer) error) func() (Process, error) {
	return func() (Process, error) {
		questions, asks := io.Pipe()
		hears, answers := io.Pipe()
		gone := make(chan struct{})
		go func() {
			defer close(gone)
			err := work(questions, answers)
			_, _ = questions.CloseWithError(err), answers.CloseWithError(err)
		}()
		return pipes{
			hears, asks, func() { _ = asks.Close() }, func() { _, _ = questions.Close(), hears.Close() }, gone,
		}, nil
	}
}

func dialled(t *testing.T, d *told) *Client {
	t.Helper()
	c, err := Dial(t.Context(), beside(func(input io.Reader, output io.Writer) error {
		return Converse(input, output, func(*Open) (Source, error) { return d, nil })
	}), &Open{Within: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	return c
}

func TestWhatADataSourceHolds(t *testing.T) {
	d := &told{tables: []Table{
		{Place: Place{Name: "c"}}, {Place: Place{Name: "a"}}, {Place: Place{Name: "broken"}}, {Place: Place{Schema: "b", Name: "a"}},
	}}
	c := dialled(t, d)
	if c.About().System != "TOLD" {
		t.Errorf("%v", c.About())
	}
	found, more, err := c.Look(t.Context(), &Look{Most: 3}, time.Second)
	if err != nil || more != 1 || len(found) != 3 || found[0].Name != "a" || found[2].Name != "c" {
		t.Errorf("%v %d %v", found, more, err)
	}
	// one that cannot be described hides no other, unless it is the one asked for
	if len(found) == 3 && (found[1].Name != "broken" || found[1].Columns != nil || len(found[2].Columns) != 1) {
		t.Errorf("%v", found)
	}
	var trouble *Trouble
	if _, _, err = c.Look(t.Context(), &Look{Only: &Place{Name: "broken"}, Most: 1}, time.Second); !errors.As(err, &trouble) {
		t.Errorf("%v", err)
	}
	// and the conversation goes on after it
	if found, _, err = c.Look(t.Context(), &Look{Only: &Place{Name: "none"}, Most: 1}, time.Second); err != nil || found != nil {
		t.Errorf("%v %v", found, err)
	}
	c.Close()
	if !d.closed {
		t.Error("it did not sign out")
	}
}

func TestRowsInPieces(t *testing.T) {
	const all = 3*someRows + 7
	large := strings.Repeat("x", someBytes)
	d := &told{ask: func(take func([]Cell) error) error {
		row := []Cell{{Kind: Text}} // the driver's own, used again for every row
		for n := range all {
			row[0].Text = strings.Repeat("y", n%5)
			if n == 3 {
				row[0].Text = large
			}
			if err := take(row); err != nil {
				return err
			}
		}
		return &Trouble{State: "08S01", Native: 7, During: "read"}
	}}
	c := dialled(t, d)
	defer c.Close()
	n := 0
	err := c.Ask(t.Context(), &Ask{Rows: all, Within: time.Second}, func(row []Cell) error {
		if n != 3 && row[0].Text != strings.Repeat("y", n%5) || n == 3 && row[0].Text != large {
			t.Fatalf("row %d is %.20q", n, row[0].Text)
		}
		n++
		return nil
	})
	var trouble *Trouble
	if !errors.As(err, &trouble) || trouble.State != "08S01" || n != all {
		t.Errorf("%d rows, then %v", n, err)
	}
	if words := trouble.Error(); words != "the ODBC driver answered with SQLSTATE 08S01 (7): read" {
		t.Error(words)
	}
}

func TestATakeThatHasEnough(t *testing.T) {
	stopped := make(chan struct{})
	d := &told{ask: func(take func([]Cell) error) error {
		defer close(stopped)
		for {
			if err := take([]Cell{{Kind: Text, Text: strings.Repeat("z", 1000)}}); err != nil {
				return err
			}
		}
	}}
	c := dialled(t, d)
	enough := errors.New("enough")
	if err := c.Ask(t.Context(), &Ask{Rows: 1 << 40, Within: time.Second}, func([]Cell) error { return enough }); !errors.Is(err, enough) {
		t.Error(err)
	}
	<-stopped
	if err := c.Ask(t.Context(), &Ask{Within: time.Second}, nil); !errors.Is(err, ErrHelper) {
		t.Errorf("the helper has ended: %v", err)
	}
	c.Close()
}

// A driver that does not come back is ended with its helper: after its time, or when nobody waits any more.
func TestADriverThatHangs(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		for _, one := range []struct {
			patience time.Duration // the caller's; 0: it waits
			took     time.Duration
			check    func(error) bool
		}{
			{0, time.Minute + late, func(err error) bool {
				var trouble *Trouble
				return errors.As(err, &trouble) && trouble.State == "HYT00"
			}},
			{time.Second, time.Second, func(err error) bool { return errors.Is(err, context.DeadlineExceeded) }},
		} {
			ended := make(chan struct{})
			d := &told{ask: func(take func([]Cell) error) error {
				if err := take([]Cell{{}}); err != nil {
					return err
				}
				<-ended
				return nil
			}}
			c := dialled(t, d)
			kill := c.helper.(pipes).kill
			end := sync.OnceFunc(func() { close(ended) })
			c.helper = pipes{c.helper, c.helper, func() {}, func() { kill(); end() }, c.helper.(pipes).gone}
			ctx := t.Context()
			if one.patience > 0 {
				within, cancel := context.WithTimeout(ctx, one.patience)
				defer cancel()
				ctx = within
			}
			began := time.Now()
			err := c.Ask(ctx, &Ask{Rows: 9, Within: time.Minute}, func([]Cell) error { return nil })
			if !one.check(err) || time.Since(began) != one.took {
				t.Errorf("%v after %s", err, time.Since(began))
			}
		}
	})
}

func TestAHelperThatIsNotOne(t *testing.T) {
	for name, one := range map[string]struct {
		work func(io.Reader, io.Writer) error
		want string
	}{
		"another release": {func(_ io.Reader, output io.Writer) error {
			return gob.NewEncoder(output).Encode(&Reply{Speaks: 2, Done: true})
		}, "it speaks 2, and this agent 1"},
		"never says a word": {func(io.Reader, io.Writer) error { return nil }, ErrUnfit.Error()},
		"crashes when it signs in": {func(input io.Reader, output io.Writer) error {
			return Converse(input, output, func(*Open) (Source, error) { return nil, errors.New("crash") })
		}, ErrHelper.Error()},
	} {
		if _, err := Dial(t.Context(), beside(one.work), &Open{Within: time.Second}); err == nil || !strings.Contains(err.Error(), one.want) {
			t.Errorf("%s: %v", name, err)
		}
	}
	none := errors.New("no such program")
	if _, err := Dial(t.Context(), func() (Process, error) { return nil, none }, &Open{}); !errors.Is(err, none) {
		t.Error(err)
	}
}

func TestAQuestionOutOfTurn(t *testing.T) {
	d := &told{}
	open := func(*Open) (Source, error) { return d, nil }
	for name, questions := range map[string][]*Request{
		"before it is open": {{Look: &Look{}}}, "nothing": {{}}, "opened twice": {{Open: &Open{}}, {Open: &Open{}}},
	} {
		input, asks := io.Pipe()
		go func() {
			say := gob.NewEncoder(asks)
			for _, one := range questions {
				if say.Encode(one) != nil {
					return
				}
			}
		}()
		if err := Converse(input, io.Discard, open); err == nil {
			t.Errorf("%s: it was answered", name)
		}
		_ = input.Close()
	}
}

func TestKindsOfColumns(t *testing.T) {
	var kinds []Kind
	for _, number := range []int{-7, 5, -5, 3, 7, 91, 10, 93, -4, -9, 12, -11, 0, 9999} {
		kinds = append(kinds, Column{Type: number}.Kind())
	}
	want := []Kind{Truth, Whole, Whole, Decimal, Float, Day, Clock, Moment, Bytes, Text, Text, Text, Text, Text}
	if !slices.Equal(kinds, want) {
		t.Errorf("%v", kinds)
	}
}
