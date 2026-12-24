// Package policy is what DCS last said about when this machine may work, and how much it may use (ADR-0161 §7). It is
// kept: the machine may start before it can reach DCS, and has jobs to go on with.
package policy

import (
	"context"
	"errors"
	"io/fs"
	"log/slog"
	"slices"
	"sync"
	"time"
	_ "time/tzdata" // Windows has no list of time zones that Go can read

	"google.golang.org/protobuf/proto"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	file = "policy"
	// again is how often a job that waits looks at the clock: a machine sleeps, and its clock is put right.
	again = time.Minute
)

// Files is the vault, for the policy.
type Files interface {
	Read(name string) ([]byte, error)
	Write(name string, data []byte) error
}

// Policy is the current one, and whoever waits for the next.
type Policy struct {
	files Files
	clock func() time.Time // DCS's
	log   *slog.Logger

	mu      sync.Mutex
	current *bridgev1.Policy // nil until DCS has said
	zone    *time.Location
	changed chan struct{}
}

// Open reads the last policy. One that cannot be read is as good as none: the next connection brings another.
func Open(files Files, clock func() time.Time, log *slog.Logger) (*Policy, error) {
	p := &Policy{files: files, clock: clock, log: log, zone: time.UTC, changed: make(chan struct{})}
	text, err := files.Read(file)
	if errors.Is(err, fs.ErrNotExist) {
		return p, nil
	} else if err != nil {
		return nil, err
	}
	kept := &bridgev1.Policy{}
	if proto.Unmarshal(text, kept) == nil && protocol.Check(kept) == nil {
		p.use(kept)
	}
	return p, nil
}

// use is called with p.mu held, or before anyone else has p.
func (p *Policy) use(next *bridgev1.Policy) {
	zone, err := time.LoadLocation(next.GetTimeZone())
	if err != nil { // a zone newer than this agent
		p.log.Warn("an unknown time zone: UTC instead", slog.String("zone", next.GetTimeZone())) //nolint:sloglint // no context
		zone = time.UTC
	}
	p.current, p.zone = next, zone
	close(p.changed)
	p.changed = make(chan struct{})
}

// Set is what DCS says now.
func (p *Policy) Set(next *bridgev1.Policy) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if proto.Equal(next, p.current) {
		return
	}
	p.use(proto.CloneOf(next))
	text, err := proto.Marshal(next)
	if err == nil {
		err = p.files.Write(file, text)
	}
	if err != nil {
		p.log.Error("the policy was not kept", slog.Any("error", err)) //nolint:sloglint // it holds for now all the same
	}
}

// Now is the current policy, nil when DCS has never said, and a channel that closes when it changes.
func (p *Policy) Now() (*bridgev1.Policy, <-chan struct{}) {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.current, p.changed
}

// Gate waits until a job may go on: heavy ones not during the office's hours, unless somebody asked for it now, or DCS
// says that it has waited long enough.
func (p *Policy) Gate(ctx context.Context, job *bridgev1.Job) error {
	if job.GetRunNow() || light(job) {
		return nil
	}
	told := false
	for {
		now := p.clock()
		p.mu.Lock()
		open := within(p.current.GetBusinessHours(), now.In(p.zone))
		changed := p.changed
		p.mu.Unlock()
		if !open || job.GetHoldUntil() != nil && !now.Before(job.GetHoldUntil().AsTime()) {
			return nil
		}
		if !told {
			told = true
			p.log.InfoContext(ctx, "a job waits until business hours are over", slog.String("job_id", job.GetJobId()))
		}
		late := time.NewTimer(again)
		select {
		case <-late.C:
		case <-changed:
			late.Stop()
		case <-ctx.Done():
			late.Stop()
			return context.Cause(ctx)
		}
	}
}

const (
	// When DCS does not say, as the contract has it.
	usualTrial    = 15 * time.Minute
	usualPatience = 3 * 24 * time.Hour
)

// Updates is when a new release may take this one's place (package update): now, in the maintenance window; or once the
// release has waited for the window longer than patience. trial is how long it then has to connect.
func (p *Policy) Updates() (now bool, patience, trial time.Duration) {
	p.mu.Lock()
	defer p.mu.Unlock()
	patience, trial = usualPatience, usualTrial
	if p.current.GetUpdatePatience() != nil {
		patience = p.current.GetUpdatePatience().AsDuration()
	}
	if p.current.GetUpdateTrial() != nil {
		trial = p.current.GetUpdateTrial().AsDuration()
	}
	window := p.current.GetMaintenanceWindow()
	return window == nil || within([]*bridgev1.Hours{window}, p.clock().In(p.zone)), patience, trial
}

// light are the jobs that ask one short question: the owner waits for the answer on S-07.
func light(job *bridgev1.Job) bool {
	return job.GetListTallyCompanies() != nil || job.GetDiscoverTables() != nil
}

func within(hours []*bridgev1.Hours, now time.Time) bool {
	minute := uint32(now.Hour()*60 + now.Minute()) //nolint:gosec // at most 1439
	today, yesterday := weekday(now), weekday(now.AddDate(0, 0, -1))
	for _, h := range hours {
		from, to := h.GetStartMinute(), h.GetEndMinute()
		if from < to {
			if slices.Contains(h.GetDays(), today) && from <= minute && minute < to {
				return true
			}
			continue
		}
		if slices.Contains(h.GetDays(), today) && minute >= from || slices.Contains(h.GetDays(), yesterday) && minute < to {
			return true
		}
	}
	return false
}

// weekday is the protocol's: Monday is 1.
func weekday(day time.Time) bridgev1.Weekday {
	return bridgev1.Weekday((int32(day.Weekday())+6)%7 + 1) //nolint:gosec // 0 to 6
}
