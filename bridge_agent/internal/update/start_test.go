package update

import (
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// TestMain is also the program these tests start: this test's own.
func TestMain(m *testing.M) {
	for _, bits := range []string{"32", "64"} {
		if strings.HasPrefix(filepath.Base(os.Args[0]), "dcs-bridge-odbc"+bits+"-") {
			echo(bits)
		}
	}
	if len(os.Args) > 1 {
		switch os.Args[1] {
		case "until-asked": // says a word, then waits for its input to close
			fmt.Println(wordConnected)
			_, _ = io.Copy(io.Discard, os.Stdin)
			fmt.Println("the last word")
			os.Exit(0)
		case helperVerb:
			echo("own")
		case "hangs":
			fmt.Println("up")
			time.Sleep(time.Hour)
		case "fails":
			fmt.Println(asks("1.2.0", trial))
			os.Exit(3)
		}
	}
	os.Exit(m.Run())
}

func started(t *testing.T, argument string) process {
	t.Helper()
	own, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	running, err := Starter([]string{argument}, os.Stderr)(own)
	if err != nil {
		t.Fatal(err)
	}
	return running
}

func TestAProgramSaysWhatItSaysAndStopsWhenAsked(t *testing.T) {
	running := started(t, "until-asked")
	if line := <-running.Lines(); line != wordConnected {
		t.Errorf("it said %q", line)
	}
	select {
	case err := <-running.Ended():
		t.Fatalf("it ended by itself: %v", err)
	case <-time.After(100 * time.Millisecond):
	}
	began := time.Now()
	running.Stop()
	if err := <-running.Ended(); err != nil {
		t.Error(err)
	}
	if took := time.Since(began); took > stopWithin/2 {
		t.Errorf("it took %s to stop", took)
	}
}

func TestAProgramThatFails(t *testing.T) {
	running := started(t, "fails")
	var said []string
	for line := range running.Lines() {
		said = append(said, line)
	}
	if len(said) != 1 || said[0] != asks("1.2.0", trial) {
		t.Errorf("it said %q", said)
	}
	if err := <-running.Ended(); err == nil {
		t.Error("it failed, and nobody hears it")
	}
	if _, err := Starter(nil, os.Stderr)(t.TempDir() + "/none"); err == nil {
		t.Error("a program that is not there was started")
	}
}
