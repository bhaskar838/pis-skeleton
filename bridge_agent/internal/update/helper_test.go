package update

import (
	"bufio"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"testing"
	"time"

	"dcs-pis.app/bridge/agent/internal/odbc"
)

// echo is a helper that says who it is, and then every line it hears.
func echo(who string) {
	fmt.Println(who)
	_, _ = io.Copy(os.Stdout, os.Stdin)
	os.Exit(0)
}

func says(t *testing.T, it odbc.Process, who string) {
	t.Helper()
	heard := bufio.NewReader(it)
	if line, err := heard.ReadString('\n'); err != nil || line != who+"\n" {
		t.Fatalf("%q, %v", line, err)
	}
	if _, err := io.WriteString(it, "hello\n"); err != nil {
		t.Fatal(err)
	}
	if line, err := heard.ReadString('\n'); err != nil || line != "hello\n" {
		t.Fatalf("%q, %v", line, err)
	}
	it.End()
	if _, err := it.Read(make([]byte, 1)); err == nil {
		t.Error("it can still be heard")
	}
	it.Kill() // once more
}

func TestTheHelpersOfAnAgent(t *testing.T) {
	own, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	program, err := os.ReadFile(own)
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	helpers, err := NewHelpers(dir, program, 32)
	if err != nil {
		t.Fatal(err)
	}
	helpers.native = true // whatever this build of the tests is
	start := func(bits int) odbc.Process {
		t.Helper()
		it, err := helpers.Start(bits)
		if err != nil {
			t.Fatal(err)
		}
		return it
	}
	says(t, start(strconv.IntSize), "own")
	if strconv.IntSize == 32 {
		return // its own is the one for 32 bits
	}
	says(t, start(32), "32")

	// what somebody put in its place is not what starts, and what another release left goes
	held := filepath.Join(dir, helperFolder)
	files, err := os.ReadDir(held)
	if err != nil || len(files) != 1 {
		t.Fatalf("%v, %v", files, err)
	}
	for _, name := range []string{files[0].Name(), "dcs-bridge-odbc32-older.exe"} {
		if err := os.WriteFile(filepath.Join(held, name), []byte("something else"), 0o700); err != nil { //nolint:gosec // a program
			t.Fatal(err)
		}
	}
	says(t, start(32), "32")
	if files, err = os.ReadDir(held); err != nil || len(files) != 1 {
		t.Errorf("%v, %v", files, err)
	}

	// an agent into which no driver can be loaded carries what it needs, or has nothing
	if helpers, err = NewHelpers(dir, program, strconv.IntSize); err != nil {
		t.Fatal(err)
	}
	helpers.native = false
	says(t, start(strconv.IntSize), "64")
	if !helpers.Any() {
		t.Error("it has one")
	}
	if helpers, err = NewHelpers(dir, nil, 32); err != nil {
		t.Fatal(err)
	}
	helpers.native = false
	if helpers.Any() {
		t.Error("it has none")
	}
	for _, bits := range []int{strconv.IntSize, 32, 16} {
		if _, err := helpers.Start(bits); !errors.Is(err, odbc.ErrNoHelper) {
			t.Errorf("%d bits: %v", bits, err)
		}
	}
}

func TestAHelperThatHangs(t *testing.T) {
	own, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	it, err := startHelper(own, "hangs")
	if err != nil {
		t.Fatal(err)
	}
	if line, err := bufio.NewReader(it).ReadString('\n'); err != nil || line != "up\n" {
		t.Fatalf("%q, %v", line, err)
	}
	began := time.Now()
	it.End()
	if took := time.Since(began); took < endWithin || took > 4*endWithin {
		t.Errorf("it took %s", took)
	}
	if _, err := startHelper(filepath.Join(t.TempDir(), "none")); err == nil {
		t.Error("a program that is not there started")
	}
}
