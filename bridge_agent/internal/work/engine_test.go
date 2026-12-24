package work_test

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"errors"
	"io"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/google/uuid"
	"github.com/klauspost/compress/zstd"
	"google.golang.org/protobuf/encoding/protowire"
	"google.golang.org/protobuf/types/known/timestamppb"

	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/spool"
	"dcs-pis.app/bridge/agent/internal/work"
	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/protocol/jsonlog"
)

const (
	books   = "b6b0a4f2-0d1c-4f52-9a8f-3f6e2a1c9d10"
	another = "0c0de9a1-6a35-4a0f-8a1c-0f4a5b6c7d8e"
)

// clerk is an adapter that does what a test says.
type clerk struct {
	do func(ctx context.Context, job *bridgev1.Job, out work.Output) (*bridgev1.JobFinished, error)
}

func (clerk) Kind() bridgev1.Adapter { return bridgev1.Adapter_ADAPTER_TALLY }

func (clerk) Takes(job *bridgev1.Job) bool { return job.GetListTallyCompanies() != nil }

func (clerk) Look(context.Context, settings.Resource) bridgev1.ResourceState {
	return bridgev1.ResourceState_RESOURCE_STATE_READY
}

func (c clerk) Do(ctx context.Context, _ settings.Resource, job *bridgev1.Job, out work.Output) (*bridgev1.JobFinished, error) {
	return c.do(ctx, job, out)
}

func (clerk) Form() work.Form { return work.Form{} }

func (clerk) Offer(map[string]string) (settings.Resource, error) { return settings.Resource{}, nil }

func (clerk) Place(settings.Resource) string { return "" }

func done() *bridgev1.JobFinished {
	return &bridgev1.JobFinished{Outcome: bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED}
}

func offered(id string) (settings.Resource, bool) {
	return settings.Resource{ID: id, Adapter: bridgev1.Adapter_ADAPTER_TALLY}, id == books || id == another
}

func engine(t *testing.T, kept spool.Spool, gate work.Gate, do func(context.Context, *bridgev1.Job, work.Output) (
	*bridgev1.JobFinished, error)) *work.Engine {
	t.Helper()
	e, err := work.NewEngine(kept, []work.Adapter{clerk{do}}, offered, gate, time.Now,
		jsonlog.New(io.Discard, "test", slog.LevelInfo))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(e.Stop)
	return e
}

func companies(resource string) *bridgev1.Job {
	return &bridgev1.Job{
		JobId: uuid.NewString(), Attempt: 1, ResourceId: resource, Deadline: timestamppb.New(time.Now().Add(time.Hour)),
		Spec: &bridgev1.Job_ListTallyCompanies{ListTallyCompanies: &bridgev1.ListTallyCompanies{}},
	}
}

func key(job *bridgev1.Job) spool.Key {
	return spool.Key{Job: job.GetJobId(), Attempt: job.GetAttempt()}
}

func give(t *testing.T, e *work.Engine, job *bridgev1.Job) spool.Key {
	t.Helper()
	if err := e.Give(job); err != nil {
		t.Fatal(err)
	}
	return key(job)
}

func standing(t *testing.T, e *work.Engine, of spool.Key) (work.Standing, bool) {
	t.Helper()
	jobs, err := e.Jobs()
	if err != nil {
		t.Fatal(err)
	}
	for _, job := range jobs {
		if job.Key == of {
			return job, true
		}
	}
	return work.Standing{}, false
}

// finished waits for a job's end.
func finished(t *testing.T, e *work.Engine, of spool.Key) *bridgev1.JobFinished {
	t.Helper()
	late := time.After(10 * time.Second)
	for {
		if job, ok := standing(t, e, of); ok && job.Finished != nil {
			if err := protocol.Check(job.Finished); err != nil {
				t.Errorf("%v: %v", job.Finished, err)
			}
			return job.Finished
		}
		select {
		case <-e.Changed():
		case <-late:
			t.Fatal("the job did not end")
		}
	}
}

func whole(t *testing.T, e *work.Engine, of spool.Key, part *bridgev1.Part) []byte {
	t.Helper()
	unpack, err := zstd.NewReader(nil)
	if err != nil {
		t.Fatal(err)
	}
	defer unpack.Close()
	var all []byte
	for index := part.GetFirstChunk(); index < part.GetFirstChunk()+part.GetChunkCount(); index++ {
		piece, err := e.Piece(of, index)
		if err != nil {
			t.Fatal(err)
		}
		if sum := sha256.Sum256(piece.Data); !bytes.Equal(sum[:], piece.SHA256) || len(piece.Data) == 0 || len(piece.Data) > 2<<20 {
			t.Errorf("piece %d: %d bytes", index, len(piece.Data))
		}
		if piece.Compression == bridgev1.Compression_COMPRESSION_ZSTD {
			if piece.Data, err = unpack.DecodeAll(piece.Data, nil); err != nil {
				t.Fatal(err)
			}
		}
		all = append(all, piece.Data...)
	}
	if sum := sha256.Sum256(all); !bytes.Equal(sum[:], part.GetSha256()) || uint64(len(all)) != part.GetSizeBytes() {
		t.Errorf("a part is not what it says: %d bytes, not %d", len(all), part.GetSizeBytes())
	}
	return all
}

func exported(master bridgev1.TallyMaster) *bridgev1.Part {
	return &bridgev1.Part{Content: &bridgev1.Part_TallyExport{TallyExport: &bridgev1.TallyExportPart{
		Report: &bridgev1.TallyExportPart_Masters{Masters: master},
	}}}
}

func TestWhatAJobReadsIsCutIntoPieces(t *testing.T) {
	random := make([]byte, 1<<20+5)
	_, _ = rand.Read(random)
	docs := [][]byte{[]byte(strings.Repeat("<VOUCHER/>", 300_000)), random, nil}
	e := engine(t, spool.NewMemory(1<<30), nil, func(_ context.Context, _ *bridgev1.Job, out work.Output) (*bridgev1.JobFinished, error) {
		for i, doc := range docs {
			if err := out.Part(exported(bridgev1.TallyMaster(i+1)), func(w io.Writer) error {
				_, err := io.Copy(w, bytes.NewReader(doc))
				return err
			}); err != nil {
				return nil, err
			}
			if i == 0 { // a document whose source failed half way is no part, and the job goes on
				if err := out.Part(exported(9), func(w io.Writer) error {
					_, _ = w.Write(random)
					return io.ErrUnexpectedEOF
				}); !errors.Is(err, io.ErrUnexpectedEOF) {
					t.Errorf("%v", err)
				}
			}
		}
		return done(), nil
	})
	job := give(t, e, companies(books))
	end := finished(t, e, job)
	if end.GetOutcome() != bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED || len(end.GetParts()) != 3 {
		t.Fatalf("%v", end)
	}
	for i, doc := range docs {
		if got := whole(t, e, job, end.GetParts()[i]); !bytes.Equal(got, doc) {
			t.Errorf("document %d: %d bytes, not %d", i, len(got), len(doc))
		}
	}
	if _, waiting := e.Doing(); waiting > uint64(len(random))*2+100_000 {
		t.Errorf("%d bytes wait: text was not compressed", waiting)
	}
	now, _ := standing(t, e, job)
	if now.Produced != end.GetChunkCount() {
		t.Errorf("%d pieces, %d counted", now.Produced, end.GetChunkCount())
	}
	if err := e.Acknowledge(job, end.GetChunkCount()); err != nil {
		t.Fatal(err)
	}
	if _, waiting := e.Doing(); waiting != 0 {
		t.Errorf("%d bytes left", waiting)
	}
}

func TestWhatIsNotDone(t *testing.T) {
	e := engine(t, spool.NewMemory(1<<30), nil, func(_ context.Context, job *bridgev1.Job, out work.Output) (*bridgev1.JobFinished, error) {
		if job.GetResourceId() == another {
			panic("a list ended early")
		}
		switch job.GetAttempt() {
		case 1:
			return nil, work.Fail(bridgev1.JobReason_JOB_REASON_UNREACHABLE, errors.New("connection refused"))
		case 2:
			return nil, errors.New("something else")
		case 3:
			return &bridgev1.JobFinished{Outcome: bridgev1.JobOutcome_JOB_OUTCOME_PARTIAL}, nil // and no reason
		default:
			return nil, nil //nolint:nilnil // an adapter's mistake
		}
	})
	attempt := func(n uint32) *bridgev1.Job { job := companies(books); job.Attempt, job.RunNow = n, true; return job }
	unknown := companies(books)
	unknown.ProtoReflect().SetUnknown(protowire.AppendVarint(protowire.AppendTag(nil, 99, protowire.VarintType), 1))
	untyped := companies(books)
	untyped.Spec = nil
	wrongAdapter := companies(books)
	wrongAdapter.Spec = &bridgev1.Job_CollectFiles{CollectFiles: &bridgev1.CollectFiles{MaxFiles: 1, MaxFileBytes: 1}}
	late := companies(books)
	late.Deadline = timestamppb.New(time.Now().Add(-time.Second))
	for name, c := range map[string]struct {
		job  *bridgev1.Job
		want bridgev1.JobReason
	}{
		"unreachable":       {attempt(1), bridgev1.JobReason_JOB_REASON_UNREACHABLE},
		"another error":     {attempt(2), bridgev1.JobReason_JOB_REASON_AGENT_ERROR},
		"an end that broke": {attempt(3), bridgev1.JobReason_JOB_REASON_AGENT_ERROR},
		"no end":            {attempt(4), bridgev1.JobReason_JOB_REASON_AGENT_ERROR},
		"a panic":           {companies(another), bridgev1.JobReason_JOB_REASON_AGENT_ERROR},
		"not offered":       {companies(uuid.NewString()), bridgev1.JobReason_JOB_REASON_RESOURCE_NOT_OFFERED},
		"a newer field":     {unknown, bridgev1.JobReason_JOB_REASON_UNSUPPORTED},
		"no spec":           {untyped, bridgev1.JobReason_JOB_REASON_NOT_VALID},
		"not its adapter's": {wrongAdapter, bridgev1.JobReason_JOB_REASON_NOT_VALID},
		"too late":          {late, bridgev1.JobReason_JOB_REASON_DEADLINE_PASSED},
	} {
		end := finished(t, e, give(t, e, c.job))
		if end.GetOutcome() != bridgev1.JobOutcome_JOB_OUTCOME_FAILED || end.GetReason() != c.want {
			t.Errorf("%s: %v", name, end)
		}
	}
}

func TestOneJobAtATimeForEachResource(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		var mu sync.Mutex
		running, most := map[string]int{}, map[string]int{}
		e := engine(t, spool.NewMemory(1<<30), nil, func(_ context.Context, job *bridgev1.Job, _ work.Output) (*bridgev1.JobFinished, error) {
			mu.Lock()
			running[job.GetResourceId()]++
			running["all"]++
			most["all"] = max(most["all"], running["all"])
			most[job.GetResourceId()] = max(most[job.GetResourceId()], running[job.GetResourceId()])
			mu.Unlock()
			time.Sleep(time.Second)
			mu.Lock()
			defer mu.Unlock()
			running[job.GetResourceId()]--
			running["all"]--
			return done(), nil
		})
		for range 3 {
			give(t, e, companies(books))
			give(t, e, companies(another))
		}
		time.Sleep(time.Minute)
		synctest.Wait()
		if most[books] != 1 || most[another] != 1 || most["all"] != 2 {
			t.Errorf("%v", most)
		}
	})
}

// waits is an adapter that works until it is stopped.
func waits(ctx context.Context, _ *bridgev1.Job, out work.Output) (*bridgev1.JobFinished, error) {
	if err := out.Part(exported(1), func(w io.Writer) error { _, err := w.Write([]byte("a")); return err }); err != nil {
		return nil, err
	}
	<-ctx.Done()
	if err := out.Part(exported(2), func(w io.Writer) error { _, err := w.Write([]byte("b")); return err }); err == nil {
		return nil, errors.New("it wrote after it was stopped")
	}
	return nil, ctx.Err()
}

func TestAJobIsStopped(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		kept := spool.NewMemory(1 << 30)
		e := engine(t, kept, nil, waits)
		cancelled, paused, late := companies(books), companies(books), companies(books)
		first := give(t, e, cancelled)
		synctest.Wait()
		if running, waiting := e.Doing(); running != 1 || waiting == 0 || !e.Busy(books) || e.Busy(another) {
			t.Errorf("%d running, %d bytes", running, waiting)
		}
		if err := e.Drop(first); err != nil {
			t.Fatal(err)
		}
		synctest.Wait()
		if _, ok := standing(t, e, first); ok || kept.Bytes() != 0 || e.Busy(books) {
			t.Error("a job DCS gave up is still here")
		}

		second := give(t, e, paused)
		synctest.Wait()
		e.Pause(true)
		if end := finished(t, e, second); end.GetReason() != bridgev1.JobReason_JOB_REASON_PAUSED || end.GetChunkCount() != 1 {
			t.Errorf("%v", end)
		}
		if end := finished(t, e, give(t, e, companies(books))); end.GetReason() != bridgev1.JobReason_JOB_REASON_PAUSED {
			t.Errorf("while paused: %v", end)
		}
		e.Pause(false)

		third := give(t, e, late)
		time.Sleep(time.Hour - time.Second)
		synctest.Wait()
		if now, _ := standing(t, e, third); now.Finished != nil {
			t.Errorf("before its deadline: %v", now.Finished)
		}
		time.Sleep(time.Second)
		if end := finished(t, e, third); end.GetReason() != bridgev1.JobReason_JOB_REASON_DEADLINE_PASSED {
			t.Errorf("%v", end)
		}
	})
}

func TestTheNextAttemptTakesTheLastOnesPlace(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		e := engine(t, spool.NewMemory(1<<30), nil, waits)
		job := companies(books)
		first := give(t, e, job)
		synctest.Wait()
		give(t, e, job) // the relay did not hear that the agent has it
		if jobs, err := e.Jobs(); err != nil || len(jobs) != 1 {
			t.Fatalf("%v, %v", jobs, err)
		}
		job.Attempt = 2
		second := give(t, e, job)
		synctest.Wait()
		if _, ok := standing(t, e, first); ok {
			t.Error("the last attempt is still here")
		}
		if now, ok := standing(t, e, second); !ok || now.Produced != 1 {
			t.Errorf("%+v", now)
		}
		if err := e.Wipe(); err != nil {
			t.Fatal(err)
		}
		if jobs, err := e.Jobs(); err != nil || len(jobs) != 0 {
			t.Errorf("%v, %v", jobs, err)
		}
	})
}

func TestAJobWaitsForItsHours(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		open := time.Now().Add(30 * time.Minute)
		gate := func(ctx context.Context, job *bridgev1.Job) error {
			if job.GetRunNow() {
				return nil
			}
			select {
			case <-time.After(time.Until(open)):
				return nil
			case <-ctx.Done():
				return context.Cause(ctx)
			}
		}
		began := time.Now()
		e := engine(t, spool.NewMemory(1<<30), gate, func(context.Context, *bridgev1.Job, work.Output) (*bridgev1.JobFinished, error) {
			return done(), nil
		})
		finishedAt := func(job *bridgev1.Job) (bridgev1.JobReason, time.Duration) {
			of := give(t, e, job)
			for {
				if now, ok := standing(t, e, of); ok && now.Finished != nil {
					return now.Finished.GetReason(), time.Since(began)
				}
				<-e.Changed()
			}
		}
		now := companies(books)
		now.RunNow = true
		if reason, took := finishedAt(now); reason != 0 || took != 0 {
			t.Errorf("at once: %s after %s", reason, took)
		}
		late := companies(books)
		late.Deadline = timestamppb.New(time.Now().Add(time.Minute))
		if reason, took := finishedAt(late); reason != bridgev1.JobReason_JOB_REASON_DEADLINE_PASSED || took != time.Minute {
			t.Errorf("before its hours: %s after %s", reason, took)
		}
		if reason, took := finishedAt(companies(books)); reason != 0 || took != 30*time.Minute {
			t.Errorf("in its hours: %s after %s", reason, took)
		}
	})
}

func TestAJobRestsWhenTheOfficeOpens(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		var asked int
		gate := func(ctx context.Context, _ *bridgev1.Job) error {
			if asked++; asked == 3 { // before the job, between its first two questions, and now
				<-ctx.Done()
				return context.Cause(ctx)
			}
			return nil
		}
		var rested []error
		e := engine(t, spool.NewMemory(1<<30), gate, func(_ context.Context, _ *bridgev1.Job, out work.Output) (*bridgev1.JobFinished, error) {
			for range 3 {
				if err := out.Rest(); err != nil {
					return nil, err
				}
				rested = append(rested, nil)
			}
			return done(), nil
		})
		job := companies(books)
		job.Deadline = timestamppb.New(time.Now().Add(5 * time.Second))
		end := finished(t, e, give(t, e, job))
		if len(rested) != 1 || end.GetReason() != bridgev1.JobReason_JOB_REASON_DEADLINE_PASSED {
			t.Errorf("%d questions, %v", len(rested), end)
		}
	})
}

func TestAJobNobodyWaitsForWaitsForItsSoftware(t *testing.T) {
	closed := work.Fail(bridgev1.JobReason_JOB_REASON_UNREACHABLE, errors.New("nothing answers"))
	for name, c := range map[string]struct {
		opens  time.Duration // when the software is there
		fails  error         // what it says before
		now    bool
		reason bridgev1.JobReason
		took   time.Duration
	}{
		"Tally is opened at last":    {opens: 42 * time.Minute, fails: closed, took: 45 * time.Minute},
		"the company is opened":      {opens: 5 * time.Minute, fails: work.Fail(bridgev1.JobReason_JOB_REASON_COMPANY_NOT_LOADED, nil), took: 5 * time.Minute},
		"never":                      {opens: 24 * time.Hour, fails: closed, reason: bridgev1.JobReason_JOB_REASON_UNREACHABLE, took: 105 * time.Minute},
		"somebody waits for the job": {opens: 5 * time.Minute, fails: closed, now: true, reason: bridgev1.JobReason_JOB_REASON_UNREACHABLE},
		"it is there, and refuses": {
			opens: 5 * time.Minute, fails: work.Fail(bridgev1.JobReason_JOB_REASON_UNAUTHORIZED, nil),
			reason: bridgev1.JobReason_JOB_REASON_UNAUTHORIZED,
		},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				began := time.Now()
				e := engine(t, spool.NewMemory(1<<30), nil, func(context.Context, *bridgev1.Job, work.Output) (*bridgev1.JobFinished, error) {
					if time.Since(began) < c.opens {
						return nil, c.fails
					}
					return done(), nil
				})
				job := companies(books)
				job.RunNow, job.Deadline = c.now, timestamppb.New(began.Add(2*time.Hour))
				of := give(t, e, job)
				synctest.Wait()
				if running, _ := e.Doing(); running != 0 || e.Busy(books) {
					t.Error("a job that waits runs")
				}
				time.Sleep(c.took)
				synctest.Wait()
				if now, _ := standing(t, e, of); now.Finished == nil || now.Finished.GetReason() != c.reason {
					t.Errorf("after %s: %v", c.took, now.Finished)
				}
			})
		})
	}
	synctest.Test(t, func(t *testing.T) { // the owner stops it meanwhile
		e := engine(t, spool.NewMemory(1<<30), nil, func(context.Context, *bridgev1.Job, work.Output) (*bridgev1.JobFinished, error) {
			return nil, closed
		})
		of := give(t, e, companies(books))
		synctest.Wait()
		e.Pause(true)
		synctest.Wait()
		if now, _ := standing(t, e, of); now.Finished.GetReason() != bridgev1.JobReason_JOB_REASON_PAUSED {
			t.Errorf("%v", now.Finished)
		}
	})
}

func TestAFullSpoolWaitsForRoom(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		random := make([]byte, 1<<20)
		_, _ = rand.Read(random)
		e := engine(t, spool.NewMemory(2<<20), nil, func(_ context.Context, _ *bridgev1.Job, out work.Output) (*bridgev1.JobFinished, error) {
			for range 3 {
				if err := out.Part(exported(1), func(w io.Writer) error { _, err := w.Write(random); return err }); err != nil {
					return nil, err
				}
			}
			return done(), nil
		})
		job := give(t, e, companies(books))
		time.Sleep(9 * time.Minute)
		if now, _ := standing(t, e, job); now.Produced != 2 || now.Finished != nil {
			t.Fatalf("%+v", now)
		}
		if err := e.Acknowledge(job, 1); err != nil {
			t.Fatal(err)
		}
		if end := finished(t, e, job); end.GetOutcome() != bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED {
			t.Errorf("%v", end)
		}
		// the next one finds it full, and nothing leaves it
		next := give(t, e, companies(books))
		time.Sleep(11 * time.Minute)
		synctest.Wait()
		if now, _ := standing(t, e, next); now.Finished.GetReason() != bridgev1.JobReason_JOB_REASON_SPOOL_FULL {
			t.Errorf("%+v", now)
		}
	})
}

func TestARestart(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		kept := spool.NewMemory(1 << 30)
		shut := func(ctx context.Context, _ *bridgev1.Job) error { <-ctx.Done(); return context.Cause(ctx) }
		first := engine(t, kept, nil, func(ctx context.Context, job *bridgev1.Job, out work.Output) (*bridgev1.JobFinished, error) {
			if job.GetResourceId() == another {
				return waits(ctx, job, out)
			}
			return done(), out.Part(exported(1), func(w io.Writer) error { _, err := w.Write([]byte("a")); return err })
		})
		ran, ended := give(t, first, companies(another)), give(t, first, companies(books))
		finished(t, first, ended)
		synctest.Wait()
		first.Stop()
		second := engine(t, kept, shut, waits)
		if _, ok := standing(t, second, ran); ok {
			t.Error("a job that ran when the agent stopped goes on")
		}
		if now, ok := standing(t, second, ended); !ok || now.Produced != 1 || len(now.Finished.GetParts()) != 1 {
			t.Errorf("%+v", now)
		}
		waited := give(t, second, companies(books))
		synctest.Wait()
		second.Stop()
		third := engine(t, kept, nil, func(context.Context, *bridgev1.Job, work.Output) (*bridgev1.JobFinished, error) {
			return done(), nil
		})
		if end := finished(t, third, waited); end.GetOutcome() != bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED {
			t.Errorf("%v", end)
		}
	})
}

func TestNoMoreJobsThanHelloCanName(t *testing.T) {
	e := engine(t, spool.NewMemory(1<<30), nil, waits)
	for range 100 {
		give(t, e, companies(uuid.NewString())) // refused, but held until DCS has heard it
	}
	if err := e.Give(companies(books)); !errors.Is(err, work.ErrTooMany) {
		t.Errorf("%v", err)
	}
}
