package spool

import (
	"bytes"
	"crypto/sha256"
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

var (
	secret = bytes.Repeat([]byte{7}, 32)
	quiet  = slog.New(slog.DiscardHandler)
	one    = Key{Job: "5d0f4c5e-3f61-4a5e-8d0c-5b1f0f1c2a01", Attempt: 1}
	two    = Key{Job: "5d0f4c5e-3f61-4a5e-8d0c-5b1f0f1c2a02", Attempt: 3}
)

func disk(t *testing.T, path string, limit uint64) *Disk {
	t.Helper()
	d, err := Open(path, secret, limit, quiet)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = d.Close() })
	return d
}

func must(t *testing.T, errs ...error) {
	t.Helper()
	if err := errors.Join(errs...); err != nil {
		t.Fatal(err)
	}
}

func piece(text string) Piece {
	sum := sha256.Sum256([]byte(text))
	return Piece{Compression: bridgev1.Compression_COMPRESSION_NONE, Data: []byte(text), SHA256: sum[:]}
}

// TestBothSpoolsDoTheSame runs one story over each.
func TestBothSpoolsDoTheSame(t *testing.T) {
	for name, s := range map[string]Spool{"memory": NewMemory(20), "disk": disk(t, filepath.Join(t.TempDir(), "spool.db"), 20)} {
		t.Run(name, func(t *testing.T) {
			must(t, s.Add(one, []byte("spec 1")), s.Add(two, []byte("spec 2")), s.Begin(one))
			if s.Add(one, []byte("again")) == nil {
				t.Error("the same job twice")
			}
			must(t, s.Append(one, 0, piece("0123456789")), s.Append(two, 0, piece("ab")), s.Append(one, 1, piece("cdefgh")))
			if err := s.Append(one, 2, piece("one too many")); !errors.Is(err, ErrFull) {
				t.Errorf("%v", err)
			}
			if s.Append(one, 5, piece("x")) == nil || s.Append(one, 1, piece("x")) == nil {
				t.Error("a piece out of order")
			}
			if s.Bytes() != 18 {
				t.Errorf("%d bytes", s.Bytes())
			}
			must(t, s.Acknowledge(one, 1), s.Acknowledge(one, 1), s.Acknowledge(one, 0), s.Append(one, 2, piece("ij")))
			if _, err := s.Piece(one, 0); !errors.Is(err, ErrGone) {
				t.Errorf("a piece DCS has: %v", err)
			}
			if got, err := s.Piece(one, 1); err != nil || !reflect.DeepEqual(got, piece("cdefgh")) {
				t.Errorf("%+v, %v", got, err)
			}
			must(t, s.Finish(one, []byte("end 1")))
			jobs, err := s.Jobs()
			must(t, err)
			if want := []Job{
				{Key: one, State: Finished, Spec: []byte("spec 1"), Produced: 3, Acknowledged: 1, End: []byte("end 1")},
				{Key: two, State: Waiting, Spec: []byte("spec 2"), Produced: 1},
			}; !reflect.DeepEqual(jobs, want) {
				t.Errorf("%+v", jobs)
			}
			must(t, s.Acknowledge(one, 99)) // no more than there is
			if s.Bytes() != 2 {
				t.Errorf("%d bytes", s.Bytes())
			}
			must(t, s.Drop(one), s.Drop(one))
			gone := Key{Job: one.Job, Attempt: 2}
			for _, err := range []error{s.Begin(gone), s.Finish(one, nil), s.Append(one, 3, piece("x")), s.Acknowledge(one, 1)} {
				if !errors.Is(err, ErrGone) {
					t.Errorf("%v", err)
				}
			}
			s.Limit(4)
			if err := s.Append(two, 1, piece("abc")); !errors.Is(err, ErrFull) {
				t.Errorf("%v", err)
			}
			must(t, s.Wipe())
			if jobs, err = s.Jobs(); err != nil || len(jobs) != 0 || s.Bytes() != 0 {
				t.Errorf("%+v, %v, %d bytes", jobs, err, s.Bytes())
			}
		})
	}
}

func TestARestartKeepsWhatWasThere(t *testing.T) {
	path := filepath.Join(t.TempDir(), "spool.db")
	d := disk(t, path, 1<<20)
	must(t, d.Add(one, []byte("the books of Shree Traders")), d.Add(two, []byte("spec 2")), d.Begin(two))
	must(t, d.Append(one, 0, piece("first")), d.Append(one, 1, piece("Shree Traders owes")), d.Finish(one, []byte("end")))
	must(t, d.Acknowledge(one, 1))
	before, err := d.Jobs()
	must(t, err)
	if _, err := Open(path, secret, 1<<20, quiet); !errors.Is(err, ErrInUse) {
		t.Errorf("a second agent: %v", err)
	}
	must(t, d.Close())
	files, err := os.ReadDir(filepath.Dir(path))
	must(t, err)
	for _, file := range files {
		text, err := os.ReadFile(filepath.Join(filepath.Dir(path), file.Name()))
		if err != nil || bytes.Contains(text, []byte("Shree")) {
			t.Errorf("%s says whose books they are, or %v", file.Name(), err)
		}
	}

	d = disk(t, path, 1<<20)
	after, err := d.Jobs()
	if err != nil || !reflect.DeepEqual(before, after) || d.Bytes() != 18 {
		t.Errorf("%+v, %v, %d bytes", after, err, d.Bytes())
	}
	if got, err := d.Piece(one, 1); err != nil || string(got.Data) != "Shree Traders owes" {
		t.Errorf("%s, %v", got.Data, err)
	}
	must(t, d.Append(one, 2, piece("and on")))
}

func TestASpoolThatCannotBeReadIsBegunAnew(t *testing.T) {
	made := func(t *testing.T) string {
		path := filepath.Join(t.TempDir(), "spool.db")
		d := disk(t, path, 1<<20)
		must(t, d.Add(one, []byte("spec")), d.Close())
		return path
	}
	anew := func(t *testing.T, path string, key []byte) {
		t.Helper()
		d, err := Open(path, key, 1<<20, quiet)
		must(t, err)
		defer d.Close() //nolint:errcheck // a test's
		if jobs, err := d.Jobs(); err != nil || len(jobs) != 0 {
			t.Errorf("%+v, %v", jobs, err)
		}
		must(t, d.Add(two, []byte("spec")))
	}
	t.Run("another vault's", func(t *testing.T) { anew(t, made(t), bytes.Repeat([]byte{8}, 32)) })
	t.Run("not a spool", func(t *testing.T) {
		path := made(t)
		must(t, os.WriteFile(path, bytes.Repeat([]byte("not a database"), 1000), 0o600))
		anew(t, path, secret)
	})
	t.Run("a newer agent's", func(t *testing.T) {
		path := made(t)
		d := disk(t, path, 1<<20)
		_, err := d.db.ExecContext(t.Context(), "PRAGMA user_version = 99")
		must(t, err, d.Close())
		anew(t, path, secret)
	})
}

func TestAPieceThatWasChangedIsNotSent(t *testing.T) {
	d := disk(t, filepath.Join(t.TempDir(), "spool.db"), 1<<20)
	must(t, d.Add(one, []byte("spec")), d.Append(one, 0, piece("abc")), d.Append(one, 1, piece("def")))
	_, err := d.db.ExecContext(t.Context(), // each other's place
		"UPDATE piece SET data = (SELECT data FROM piece WHERE position = 1) WHERE position = 0")
	must(t, err)
	if _, err := d.Piece(one, 0); !errors.Is(err, ErrDamaged) {
		t.Errorf("%v", err)
	}
}

func TestTheDiskIsNotTheAgentsToFill(t *testing.T) {
	path := filepath.Join(t.TempDir(), "spool.db")
	d := disk(t, path, 1<<30)
	must(t, d.Add(one, []byte("spec")))
	d.free = func() (uint64, error) { return spare + 5, nil }
	if err := d.Append(one, 0, piece("123456")); !errors.Is(err, ErrFull) {
		t.Errorf("%v", err)
	}
	must(t, d.Append(one, 0, piece("12345")))
	d.free = func() (uint64, error) { return 1 << 40, nil }
	random := bytes.Repeat([]byte("0123456789abcdef"), 1<<16) // 1 MiB
	for i := range uint64(24) {
		must(t, d.Append(one, i+1, piece(string(random))))
	}
	full := size(t, path)
	must(t, d.Drop(one))
	must(t, d.Close())
	if empty := size(t, path); full < 20<<20 || empty > 1<<20 {
		t.Errorf("%d bytes full, %d empty", full, empty)
	}
}

func size(t *testing.T, path string) int64 {
	t.Helper()
	info, err := os.Stat(path)
	must(t, err)
	return info.Size()
}
