package work

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"runtime/debug"
	"sync"
	"time"

	"google.golang.org/protobuf/proto"

	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/spool"
	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// maxJobs is what Hello can name. The relay sends four at once.
const maxJobs = 100

const (
	// lookAgain is how often a job that waits for its software tries.
	lookAgain = 5 * time.Minute
	// lastWord is how long before its deadline such a job stops waiting: DCS hears what was missing before it gives up.
	lastWord = 15 * time.Minute
)

// ErrTooMany is more jobs than an agent can hold: the relay does not do that.
var ErrTooMany = errors.New("more jobs than an agent holds")

// Gate says when a job may begin, or go on (the office's hours): it returns nil, or ctx's end.
type Gate func(ctx context.Context, job *bridgev1.Job) error

// Offers finds a resource the owner offers now.
type Offers func(id string) (settings.Resource, bool)

// Engine has the machine's jobs. It works on them whether or not the relay can be reached.
type Engine struct {
	spool    spool.Spool
	adapters map[bridgev1.Adapter]Adapter
	offers   Offers
	gate     Gate
	now      func() time.Time // the relay's clock, as far as it is known
	log      *slog.Logger

	ctx  context.Context //nolint:containedctx // every job's parent, ended by Stop
	stop context.CancelCauseFunc
	runs sync.WaitGroup

	mu      sync.Mutex
	jobs    map[spool.Key]*job
	order   []spool.Key
	busy    map[string]chan struct{} // a resource's one place
	paused  bool
	changed chan struct{} // holds one word: something can be sent
	room    chan struct{} // closed when pieces leave the spool
}

type job struct {
	spec     *bridgev1.Job
	cancel   context.CancelCauseFunc // nil once it is finished
	running  bool
	finished *bridgev1.JobFinished
}

// Standing is a job as the connection sees it.
type Standing struct {
	spool.Key
	Produced     uint64
	Acknowledged uint64
	Finished     *bridgev1.JobFinished // nil: not yet
}

// NewEngine goes on with what the spool holds: jobs that waited begin, and what finished ones read is still there to
// send. One that ran when the agent stopped is dropped; DCS sends it again.
func NewEngine(
	kept spool.Spool, adapters []Adapter, offers Offers, gate Gate, now func() time.Time, log *slog.Logger,
) (*Engine, error) {
	e := &Engine{
		spool: kept, adapters: map[bridgev1.Adapter]Adapter{}, offers: offers, gate: gate, now: now, log: log,
		jobs: map[spool.Key]*job{}, busy: map[string]chan struct{}{}, changed: make(chan struct{}, 1), room: make(chan struct{}),
	}
	for _, adapter := range adapters {
		e.adapters[adapter.Kind()] = adapter
	}
	e.ctx, e.stop = context.WithCancelCause(context.Background())
	jobs, err := kept.Jobs()
	if err != nil {
		return nil, err
	}
	for _, one := range jobs {
		spec, end := &bridgev1.Job{}, &bridgev1.JobFinished{}
		err := proto.Unmarshal(one.Spec, spec)
		if err == nil && one.State == spool.Finished {
			err = proto.Unmarshal(one.End, end)
		}
		if err != nil || one.State == spool.Running {
			if err := kept.Drop(one.Key); err != nil {
				return nil, err
			}
			continue
		}
		e.order = append(e.order, one.Key)
		if one.State == spool.Finished {
			e.jobs[one.Key] = &job{spec: spec, finished: end}
		} else {
			e.start(one.Key, spec)
		}
	}
	return e, nil
}

// Stop ends every job and waits for them. The spool keeps what it has.
func (e *Engine) Stop() {
	e.stop(errStopping)
	e.runs.Wait()
}

// Changed has a word when there is something new to send.
func (e *Engine) Changed() <-chan struct{} { return e.changed }

func (e *Engine) tell() {
	select {
	case e.changed <- struct{}{}:
	default: // already told
	}
}

func (e *Engine) roomed() <-chan struct{} {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.room
}

func (e *Engine) makeRoom() {
	e.mu.Lock()
	defer e.mu.Unlock()
	close(e.room)
	e.room = make(chan struct{})
}

// Give takes a job from the relay. One the agent will not do is finished at once, with the reason: DCS learns it as it
// learns any other end. A nil error means the machine has the job, and will still have it after a restart.
func (e *Engine) Give(spec *bridgev1.Job) error {
	key := spool.Key{Job: spec.GetJobId(), Attempt: spec.GetAttempt()}
	text, err := proto.Marshal(spec)
	if err != nil {
		return err
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.jobs[key] != nil { // the relay did not hear that the agent has it
		return nil
	}
	for _, held := range e.order { // an attempt the relay has given up
		if held.Job == key.Job {
			if err := e.drop(held); err != nil {
				return err
			}
			break
		}
	}
	if len(e.jobs) >= maxJobs {
		return ErrTooMany
	}
	if err := e.spool.Add(key, text); err != nil {
		return err
	}
	e.order = append(e.order, key)
	reason := e.refusal(spec)
	e.log.InfoContext(e.ctx, "job received", slog.String("job_id", key.Job), slog.Uint64("attempt", uint64(key.Attempt)),
		slog.String("resource_id", spec.GetResourceId()), slog.Bool("run_now", spec.GetRunNow()))
	if reason == bridgev1.JobReason_JOB_REASON_UNSPECIFIED {
		e.start(key, spec)
		return nil
	}
	e.jobs[key] = &job{spec: spec}
	return e.finish(key, &bridgev1.JobFinished{Outcome: bridgev1.JobOutcome_JOB_OUTCOME_FAILED, Reason: reason})
}

// refusal is why a job is not even begun: UNSPECIFIED when it is.
func (e *Engine) refusal(spec *bridgev1.Job) bridgev1.JobReason {
	switch {
	case protocol.HasUnknown(spec): // it may be a limit, which this agent would then ignore
		return bridgev1.JobReason_JOB_REASON_UNSUPPORTED
	case protocol.Check(spec) != nil:
		return bridgev1.JobReason_JOB_REASON_NOT_VALID
	case e.paused:
		return bridgev1.JobReason_JOB_REASON_PAUSED
	}
	resource, ok := e.offers(spec.GetResourceId())
	if !ok {
		return bridgev1.JobReason_JOB_REASON_RESOURCE_NOT_OFFERED
	}
	adapter := e.adapters[resource.Adapter]
	if adapter == nil {
		return bridgev1.JobReason_JOB_REASON_UNSUPPORTED
	}
	if !adapter.Takes(spec) {
		return bridgev1.JobReason_JOB_REASON_NOT_VALID
	}
	return bridgev1.JobReason_JOB_REASON_UNSPECIFIED
}

// start is called with e.mu held.
func (e *Engine) start(key spool.Key, spec *bridgev1.Job) {
	left := spec.GetDeadline().AsTime().Sub(e.now())
	ctx, cancel := context.WithCancelCause(e.ctx)
	ctx, done := context.WithTimeoutCause(ctx, left, errDeadline)
	e.jobs[key] = &job{spec: spec, cancel: cancel}
	place := e.busy[spec.GetResourceId()]
	if place == nil {
		place = make(chan struct{}, 1)
		e.busy[spec.GetResourceId()] = place
	}
	e.runs.Go(func() {
		defer cancel(nil)
		defer done()
		e.run(ctx, key, spec, place)
	})
}

// run waits for the job's turn, does it, and keeps its end.
func (e *Engine) run(ctx context.Context, key spool.Key, spec *bridgev1.Job, place chan struct{}) {
	log := e.log.With(slog.String("job_id", key.Job), slog.Uint64("attempt", uint64(key.Attempt)))
	began := time.Now()
	out := &output{ctx: ctx, engine: e, key: key, spec: spec}
	end, err := e.do(ctx, spec, place, out)
	if errors.Is(context.Cause(ctx), errDropped) || errors.Is(context.Cause(ctx), errStopping) {
		return // the spool no longer has it, or says at the next start that it ran
	}
	if err != nil {
		reason := reasonOf(ctx, err)
		log.WarnContext(ctx, "job failed", slog.String("reason", reason.String()), slog.Any("error", err))
		end = &bridgev1.JobFinished{Outcome: bridgev1.JobOutcome_JOB_OUTCOME_FAILED, Reason: reason}
	} else {
		end.Parts = out.parts
	}
	end.JobId, end.Attempt, end.ChunkCount = key.Job, key.Attempt, out.next
	if broken := protocol.Check(end); broken != nil { // an adapter's mistake: DCS must hear an end all the same
		log.ErrorContext(ctx, "a job's end breaks the protocol", slog.Any("error", broken))
		end = &bridgev1.JobFinished{
			Outcome: bridgev1.JobOutcome_JOB_OUTCOME_FAILED, Reason: bridgev1.JobReason_JOB_REASON_AGENT_ERROR,
			ChunkCount: out.next,
		}
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.jobs[key] == nil {
		return
	}
	if err := e.finish(key, end); err != nil {
		log.ErrorContext(ctx, "a job's end was not kept", slog.Any("error", err))
		return
	}
	log.InfoContext(ctx, "job finished", slog.String("outcome", end.GetOutcome().String()),
		slog.Int("parts", len(end.GetParts())), slog.Uint64("chunks", end.GetChunkCount()),
		slog.Duration("took", time.Since(began)))
}

// do does the job, or waits for its software when nobody waits for the job: a computer is on before Tally is.
func (e *Engine) do(
	ctx context.Context, spec *bridgev1.Job, place chan struct{}, out *output,
) (*bridgev1.JobFinished, error) {
	for told := false; ; told = true {
		end, err := e.once(ctx, spec, place, out)
		if err == nil || spec.GetRunNow() || !notThere(ctx, err) || len(out.parts) > 0 {
			return end, err
		}
		if spec.GetDeadline().AsTime().Sub(e.now()) < lastWord+lookAgain {
			return nil, err
		}
		if !told {
			e.log.InfoContext(ctx, "a job waits for its software", slog.String("job_id", out.key.Job), slog.Any("error", err))
		}
		e.idle(out.key)
		late := time.NewTimer(lookAgain)
		select {
		case <-late.C:
		case <-ctx.Done():
			late.Stop()
			return nil, context.Cause(ctx)
		}
	}
}

// notThere says whether the software may only have to be opened.
func notThere(ctx context.Context, err error) bool {
	switch reasonOf(ctx, err) {
	case bridgev1.JobReason_JOB_REASON_UNREACHABLE, bridgev1.JobReason_JOB_REASON_COMPANY_NOT_LOADED:
		return true
	default:
		return false
	}
}

func (e *Engine) once(
	ctx context.Context, spec *bridgev1.Job, place chan struct{}, out *output,
) (end *bridgev1.JobFinished, err error) {
	defer func() {
		if what := recover(); what != nil {
			end, err = nil, fmt.Errorf("an adapter panicked: %v\n%s", what, debug.Stack())
		}
	}()
	if err := e.mayGoOn(ctx, spec); err != nil {
		return nil, err
	}
	select { // the last job about this resource may still be letting go of it
	case place <- struct{}{}:
		defer func() { <-place }()
	case <-ctx.Done():
		return nil, context.Cause(ctx)
	}
	resource, ok := e.offers(spec.GetResourceId()) // it may have waited for hours
	if !ok {
		return nil, Fail(bridgev1.JobReason_JOB_REASON_RESOURCE_NOT_OFFERED, nil)
	}
	if err := e.begin(ctx, out.key); err != nil {
		return nil, err
	}
	end, err = e.adapters[resource.Adapter].Do(ctx, resource, spec, out)
	if err == nil && end == nil {
		err = errors.New("an adapter gave no answer")
	}
	return end, err
}

func (e *Engine) mayGoOn(ctx context.Context, spec *bridgev1.Job) error {
	if e.gate == nil {
		return nil
	}
	return e.gate(ctx, spec)
}

func (e *Engine) begin(ctx context.Context, key spool.Key) error {
	e.mu.Lock()
	defer e.mu.Unlock()
	job := e.jobs[key]
	if job == nil {
		return errDropped
	} else if ctx.Err() != nil {
		return context.Cause(ctx)
	}
	job.running = true
	return e.spool.Begin(key)
}

// idle is a job that has begun, and waits.
func (e *Engine) idle(key spool.Key) {
	e.mu.Lock()
	defer e.mu.Unlock()
	if job := e.jobs[key]; job != nil {
		job.running = false
	}
}

// finish is called with e.mu held.
func (e *Engine) finish(key spool.Key, end *bridgev1.JobFinished) error {
	end.JobId, end.Attempt = key.Job, key.Attempt
	text, err := proto.Marshal(end)
	if err != nil {
		return err
	}
	if err := e.spool.Finish(key, text); err != nil {
		return err
	}
	job := e.jobs[key]
	job.finished, job.running, job.cancel = end, false, nil
	e.tell()
	return nil
}

// drop is called with e.mu held.
func (e *Engine) drop(key spool.Key) error {
	job := e.jobs[key]
	if job == nil {
		return nil
	}
	if job.cancel != nil {
		job.cancel(errDropped)
	}
	delete(e.jobs, key)
	for i, held := range e.order {
		if held == key {
			e.order = append(e.order[:i:i], e.order[i+1:]...)
			break
		}
	}
	return e.spool.Drop(key)
}

// Drop forgets a job DCS no longer wants, or has all of.
func (e *Engine) Drop(key spool.Key) error {
	defer e.makeRoom()
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.drop(key)
}

// Wipe forgets every job: the machine is no longer paired.
func (e *Engine) Wipe() error {
	defer e.makeRoom()
	e.mu.Lock()
	defer e.mu.Unlock()
	for len(e.order) > 0 {
		if err := e.drop(e.order[0]); err != nil {
			return err
		}
	}
	return e.spool.Wipe()
}

// Acknowledge drops the pieces DCS has: a job's first next.
func (e *Engine) Acknowledge(key spool.Key, next uint64) error {
	defer e.makeRoom()
	return e.spool.Acknowledge(key, next)
}

// Pause is the owner stopping the agent's work, or letting it go on. What runs is ended, and DCS told why; what has been
// read is still sent.
func (e *Engine) Pause(paused bool) {
	e.mu.Lock()
	defer e.mu.Unlock()
	e.paused = paused
	if !paused {
		return
	}
	for _, job := range e.jobs {
		if job.cancel != nil {
			job.cancel(errPaused)
		}
	}
}

// Jobs are the machine's jobs, the oldest first.
func (e *Engine) Jobs() ([]Standing, error) {
	kept, err := e.spool.Jobs()
	if err != nil {
		return nil, err
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	all := make([]Standing, 0, len(kept))
	for _, one := range kept {
		if job := e.jobs[one.Key]; job != nil {
			all = append(all, Standing{
				Key: one.Key, Produced: one.Produced, Acknowledged: one.Acknowledged, Finished: job.finished,
			})
		}
	}
	return all, nil
}

// Piece is what one Chunk carries.
func (e *Engine) Piece(key spool.Key, index uint64) (spool.Piece, error) {
	return e.spool.Piece(key, index)
}

// Doing is how many jobs run now, and how many bytes wait to be sent.
func (e *Engine) Doing() (running uint32, waiting uint64) {
	e.mu.Lock()
	for _, job := range e.jobs {
		if job.running {
			running++
		}
	}
	e.mu.Unlock()
	return running, e.spool.Bytes()
}

// Busy says whether a job about the resource runs now.
func (e *Engine) Busy(resource string) bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	return len(e.busy[resource]) > 0
}

// Limit is the most the spool may hold.
func (e *Engine) Limit(bytes uint64) { e.spool.Limit(bytes) }
