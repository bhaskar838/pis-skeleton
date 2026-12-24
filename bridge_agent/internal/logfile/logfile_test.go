package logfile

import (
	"fmt"
	"os"
	"strings"
	"testing"
)

func write(t *testing.T, f *File, from, to int) {
	t.Helper()
	for i := from; i < to; i++ {
		if _, err := fmt.Fprintf(f, "line %03d\n", i); err != nil {
			t.Fatal(err)
		}
	}
}

func TestTheNewestLinesAreKept(t *testing.T) {
	dir := t.TempDir()
	f, err := Open(dir, 90, 2) // ten lines a file
	if err != nil {
		t.Fatal(err)
	}
	write(t, f, 0, 25)
	if err := f.Close(); err != nil {
		t.Fatal(err)
	}
	if f, err = Open(dir, 90, 2); err != nil { // the next start goes on in the same file
		t.Fatal(err)
	}
	defer f.Close() //nolint:errcheck // a test's
	write(t, f, 25, 42)
	files, err := os.ReadDir(dir)
	if err != nil || len(files) != 3 {
		t.Fatalf("%v, %v", files, err)
	}
	tail, err := f.Tail(1 << 20)
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(tail)), "\n")
	if len(lines) != 22 || lines[0] != "line 020" || lines[21] != "line 041" {
		t.Errorf("%d lines, %s to %s", len(lines), lines[0], lines[len(lines)-1])
	}
	if tail, err = f.Tail(20); err != nil || string(tail) != "line 040\nline 041\n" {
		t.Errorf("%q, %v", tail, err)
	}
}
