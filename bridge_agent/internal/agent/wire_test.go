package agent_test

import (
	"context"
	"crypto/x509"
	"errors"
	"io"
	"log/slog"
	"testing"
	"time"

	"google.golang.org/protobuf/types/known/timestamppb"

	"dcs-pis.app/bridge/agent/internal/agent"
	"dcs-pis.app/bridge/agent/internal/link"
	this "dcs-pis.app/bridge/agent/internal/machine"
	"dcs-pis.app/bridge/agent/internal/relaytest"
	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/spool"
	"dcs-pis.app/bridge/agent/internal/vault"
	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/protocol/jsonlog"
)

// TestOverTheWire is the whole agent against a relay on the loopback: real TLS and certificates, over both ways in.
func TestOverTheWire(t *testing.T) {
	for name, blocked := range map[string]bool{"gRPC": false, "a network that ends HTTP/2": true} {
		t.Run(name, func(t *testing.T) {
			relay := relaytest.Start(t)
			relay.NoHTTP2 = blocked
			relay.OnPair = func(asked *bridgev1.PairRequest) (*bridgev1.PairResponse, *bridgev1.PairRefusal) {
				now := time.Now()
				return &bridgev1.PairResponse{
					AgentId: who, OrganisationName: "Shop",
					Certificate: relay.Issue(t, asked.GetCsrDer(), org, who, now.Add(-time.Minute), now.Add(time.Hour)),
				}, nil
			}
			type served struct {
				hello  *bridgev1.Hello
				chunks int
				end    *bridgev1.JobFinished
				err    error
			}
			got := make(chan served, 1)
			offered := make(chan string, 1)
			relay.OnConnect = func(_ context.Context, _ *x509.Certificate, stream relaytest.Stream) error {
				var s served
				defer func() { got <- s }()
				first, err := stream.Recv()
				if s.hello = first.GetHello(); err != nil || s.hello == nil {
					s.err = errors.Join(err, errors.New("no Hello"))
					return nil
				}
				job := companies(<-offered)
				s.err = errors.Join(stream.Send(welcome()),
					stream.Send(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Job{Job: job}}))
				for s.err == nil && s.end == nil {
					msg, err := stream.Recv()
					if err != nil {
						s.err = err
						return nil
					}
					if chunk := msg.GetChunk(); chunk != nil {
						s.chunks++
						s.err = stream.Send(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_ChunkAck{
							ChunkAck: &bridgev1.ChunkAck{JobId: job.GetJobId(), Attempt: 1, NextIndex: chunk.GetIndex() + 1},
						}})
					}
					s.end = msg.GetJobFinished()
				}
				return errors.Join(s.err, stream.Send(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Disconnect{
					Disconnect: &bridgev1.Disconnect{Reason: bridgev1.DisconnectReason_DISCONNECT_REASON_REVOKED},
				}}))
			}

			files, err := vault.Open(t.TempDir())
			if err != nil {
				t.Fatal(err)
			}
			owner, err := settings.Open(files)
			if err != nil {
				t.Fatal(err)
			}
			way, err := link.New(relay.Address, relay.Roots, func() string { return link.Direct })
			if err != nil {
				t.Fatal(err)
			}
			log := jsonlog.New(io.Discard, "test", slog.LevelInfo)
			adapter := &clerk{state: bridgev1.ResourceState_RESOURCE_STATE_READY}
			adapter.do = func(_ context.Context, _ *bridgev1.Job, out work.Output) (*bridgev1.JobFinished, error) {
				part := &bridgev1.Part{Content: &bridgev1.Part_File{File: &bridgev1.FilePart{Name: "a.bin", ModifiedAt: timestamppb.Now()}}}
				return &bridgev1.JobFinished{Outcome: bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED},
					out.Part(part, func(w io.Writer) error { _, err := w.Write(make([]byte, 5<<20)); return err })
			}
			engine, err := work.NewEngine(spool.NewMemory(1<<30), []work.Adapter{adapter},
				func(id string) (settings.Resource, bool) { values, _ := owner.Now(); return values.Find(id) }, nil, time.Now, log)
			if err != nil {
				t.Fatal(err)
			}
			defer engine.Stop()
			it, err := agent.New(agent.Options{
				Relay: way, Files: files, Settings: owner, Engine: engine, Adapters: []work.Adapter{adapter},
				Clock: &agent.Clock{}, Host: this.Host(), Version: "1.2.3", Log: log, Updates: &updates{},
			})
			if err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithCancel(t.Context())
			ran := make(chan struct{})
			go func() { defer close(ran); it.Run(ctx) }()
			defer func() { cancel(); <-ran }()

			if err := it.Pair(ctx, code); err != nil {
				t.Fatal(err)
			}
			id, err := owner.Allow(settings.Resource{Adapter: bridgev1.Adapter_ADAPTER_TALLY, Label: "Books", Reach: []byte(`{}`)})
			if err != nil {
				t.Fatal(err)
			}
			offered <- id
			select {
			case s := <-got:
				if s.err != nil || s.hello.GetAgentVersion() != "1.2.3" || s.chunks != 5 ||
					s.end.GetOutcome() != bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED {
					t.Errorf("%+v", s)
				}
			case <-time.After(30 * time.Second):
				t.Fatal("nothing happened")
			}
			for late := time.Now().Add(10 * time.Second); it.Status().Problem != agent.Revoked; time.Sleep(10 * time.Millisecond) {
				if time.Now().After(late) {
					t.Fatalf("%+v", it.Status())
				}
			}
		})
	}
}
