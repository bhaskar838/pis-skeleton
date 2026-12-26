package work_test

import (
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"os"
	"testing"
	"testing/synctest"
	"time"

	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"

	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/spool"
	"dcs-pis.app/bridge/agent/internal/work"
	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/protocol/jsonlog"
)

// taker is an adapter that would do anything, and notes what it was given.
type taker struct {
	clerk
	resources []string
	jobs      []*bridgev1.Job
}

func (*taker) Takes(*bridgev1.Job) bool { return true }

func (k *taker) Do(_ context.Context, on settings.Resource, job *bridgev1.Job, _ work.Output) (*bridgev1.JobFinished, error) {
	k.resources, k.jobs = append(k.resources, on.ID), append(k.jobs, job)
	return done(), nil
}

// FuzzJob: whatever arrives as a job, only one that is typed throughout and keeps the contract, about what the owner
// offers, reaches what reads their software. Every other ends with a reason (ADR-0161 §4).
func FuzzJob(f *testing.F) {
	text, err := os.ReadFile("../../../contracts/examples/bridge/messages.json")
	if err != nil {
		f.Fatal(err)
	}
	var examples []struct {
		Message string
		JSON    json.RawMessage
	}
	if err := json.Unmarshal(text, &examples); err != nil {
		f.Fatal(err)
	}
	for _, example := range examples { // the hostile ones too
		answer := &bridgev1.ConnectResponse{}
		if example.Message != "ConnectResponse" || protojson.Unmarshal(example.JSON, answer) != nil || answer.GetJob() == nil {
			continue
		}
		for _, resource := range []string{answer.GetJob().GetResourceId(), books} {
			answer.GetJob().ResourceId = resource
			text, err := proto.Marshal(answer.GetJob())
			if err != nil {
				f.Fatal(err)
			}
			f.Add(text)
			f.Add(append(text, 0xfa, 0x7f, 1, 'x')) // a field no version of the protocol has: 2047
		}
	}
	f.Fuzz(func(t *testing.T, text []byte) {
		spec := &bridgev1.Job{}
		if proto.Unmarshal(text, spec) != nil {
			t.Skip("no job")
		}
		synctest.Test(t, func(t *testing.T) {
			reader := &taker{}
			e, err := work.NewEngine(spool.NewMemory(1<<20), []work.Adapter{reader}, offered, nil, time.Now,
				jsonlog.New(io.Discard, "test", slog.LevelInfo))
			if err != nil {
				t.Fatal(err)
			}
			defer e.Stop()
			if err := e.Give(spec); err != nil {
				t.Fatal(err)
			}
			synctest.Wait()
			_, offers := offered(spec.GetResourceId())
			keeps := protocol.Check(spec) == nil && !protocol.HasUnknown(spec) && offers
			if len(reader.jobs) > 0 && !keeps {
				t.Errorf("done: %v", spec)
			}
			for _, resource := range reader.resources {
				if resource != spec.GetResourceId() {
					t.Errorf("%s was read, not %s", resource, spec.GetResourceId())
				}
			}
			jobs, err := e.Jobs()
			if err != nil || len(jobs) != 1 {
				t.Fatalf("%v %v", jobs, err)
			}
			if end := jobs[0].Finished; !keeps && (end == nil || end.GetReason() == bridgev1.JobReason_JOB_REASON_UNSPECIFIED) {
				t.Errorf("it has no reason: %v", end)
			}
		})
	})
}
