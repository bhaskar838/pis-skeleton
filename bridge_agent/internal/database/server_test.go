//go:build integration

package database

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"google.golang.org/protobuf/encoding/protojson"

	"dcs-pis.app/bridge/agent/internal/update"
	"dcs-pis.app/bridge/agent/internal/work"
	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// TestJobsOnARealServer does the jobs tests/bridge/test_databases.py wrote (DCS_TEST_DATABASE: what the owner offers, and a
// folder of jobs) and leaves there what each brought. That test made the database, and compares it with what DCS's own
// connector reads.
func TestJobsOnARealServer(t *testing.T) {
	var asked struct {
		Offer  map[string]string
		Folder string
		State  string
		Old    bool // read as a server of before Oracle 12 is
		Pauses bool // between two pages, once, for what that test does meanwhile
	}
	if err := json.Unmarshal([]byte(os.Getenv("DCS_TEST_DATABASE")), &asked); err != nil {
		t.Fatal(err)
	}
	if asked.Old {
		oracleFetches = 99
	}
	var it work.Adapter = New()
	if asked.Offer["source"] != "" { // through an ODBC driver of this computer's, in a process of its own
		helpers, err := update.NewHelpers(t.TempDir(), nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		it = NewDataSources(helpers.Start)
	}
	resource, err := it.Offer(asked.Offer)
	if err != nil {
		t.Fatal(err)
	}
	if state := it.Look(t.Context(), resource); state.String() != asked.State {
		t.Fatalf("the database is %s", state)
	}
	jobs, err := filepath.Glob(filepath.Join(asked.Folder, "*.job.json"))
	if err != nil {
		t.Fatal(err)
	}
	for _, path := range jobs {
		t.Run(filepath.Base(path), func(t *testing.T) {
			name := strings.TrimSuffix(path, ".job.json")
			text, err := os.ReadFile(path)
			if err != nil {
				t.Fatal(err)
			}
			spec, out := &bridgev1.Job{}, &kept{}
			if asked.Pauses {
				out.rest = pause(name)
			}
			if err := protojson.Unmarshal(text, spec); err != nil {
				t.Fatal(err)
			}
			if err := protocol.Check(spec); err != nil {
				t.Fatal(err)
			}
			end, err := it.Do(t.Context(), resource, spec, out)
			if err != nil {
				if err := os.WriteFile(name+".why", []byte(err.Error()), 0o600); err != nil {
					t.Fatal(err)
				}
				end = &bridgev1.JobFinished{Outcome: bridgev1.JobOutcome_JOB_OUTCOME_FAILED, Reason: reasonOf(err)}
			}
			for i, part := range out.texts {
				if err := os.WriteFile(name+"."+strconv.Itoa(i)+".part", part, 0o600); err != nil {
					t.Fatal(err)
				}
			}
			said, err := protojson.Marshal(end)
			if err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(name+".end.json", said, 0o600); err != nil {
				t.Fatal(err)
			}
		})
	}
}

// pause says once that a page was read, and goes on when it is told to.
func pause(name string) func() error {
	paused := false
	return func() error {
		if paused {
			return nil
		}
		paused = true
		if err := os.WriteFile(name+".paused", nil, 0o600); err != nil {
			return err
		}
		for range 600 {
			if _, err := os.Stat(name + ".go-on"); err == nil {
				return nil
			}
			time.Sleep(100 * time.Millisecond)
		}
		return errors.New("nobody said to go on")
	}
}
