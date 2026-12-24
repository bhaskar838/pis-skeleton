// Package work does the jobs DCS sends (ADR-0161 §4): it takes only what the protocol types, about only what the owner
// offers, hands each to its adapter, and keeps what they read in the spool.
package work

import (
	"context"
	"errors"
	"fmt"
	"io"

	"dcs-pis.app/bridge/agent/internal/settings"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// Adapter reads one kind of software.
type Adapter interface {
	// Kind is the adapter's name in the protocol.
	Kind() bridgev1.Adapter
	// Takes says whether the adapter does this type of job.
	Takes(job *bridgev1.Job) bool
	// Look says how a resource stands, within ctx.
	Look(ctx context.Context, resource settings.Resource) bridgev1.ResourceState
	// Do does one job about resource, one at a time for each. What it reads it writes as out's parts. What it answers
	// besides is the message's outcome (SUCCEEDED, PARTIAL with a reason, or UNCHANGED) and result; the rest of the
	// message is not the adapter's. A *Failure says why it could not.
	Do(ctx context.Context, resource settings.Resource, job *bridgev1.Job, out Output) (*bridgev1.JobFinished, error)

	// Form is what the owner fills in on the local page to let DCS read one more.
	Form() Form
	// Offer makes a resource of what they filled in: Reach, and a database's Engine. Its error is worded for them.
	Offer(values map[string]string) (settings.Resource, error)
	// Place is where a resource is, for its owner's eyes on the local page: never a password.
	Place(resource settings.Resource) string
}

// Form is an adapter's part of the local page.
type Form struct {
	Title  string  `json:"title"`
	Help   string  `json:"help"`
	Fields []Field `json:"fields"`
}

// Field is one thing to fill in.
type Field struct {
	Name    string `json:"name"`
	Title   string `json:"title"`
	Default string `json:"default,omitempty"`
	Secret  bool   `json:"secret,omitempty"`
	// The answers to choose from, when there are only a few.
	Choices []Choice `json:"choices,omitempty"`
}

// Choice is one of a field's answers.
type Choice struct {
	Value string `json:"value"`
	Title string `json:"title"`
}

// Output takes what a job reads.
type Output interface {
	// Part keeps one document: what write gives, which is not all held in memory. part has its content set, by the time
	// write returns at the latest; where its pieces are is Output's to fill in. When write fails there is no part.
	Part(part *bridgev1.Part, write func(io.Writer) error) error
	// Rest is for between two questions to the software. It waits while the job may not go on (the office has opened),
	// and fails once the job is over.
	Rest() error
}

// Failure is why a job was not done. DCS gets the reason; the error stays in this machine's log.
type Failure struct {
	Reason bridgev1.JobReason
	Err    error
}

// Fail is a *Failure.
func Fail(reason bridgev1.JobReason, err error) error { return &Failure{Reason: reason, Err: err} }

func (f *Failure) Error() string {
	if f.Err == nil {
		return f.Reason.String()
	}
	return fmt.Sprintf("%s: %s", f.Reason, f.Err)
}

func (f *Failure) Unwrap() error { return f.Err }

// ended is why the engine itself stops a job: the cause of its context.
type ended struct{ reason bridgev1.JobReason }

func (e *ended) Error() string { return e.reason.String() }

var (
	errDeadline = &ended{bridgev1.JobReason_JOB_REASON_DEADLINE_PASSED}
	errPaused   = &ended{bridgev1.JobReason_JOB_REASON_PAUSED}
	errDropped  = errors.New("DCS no longer wants it")
	errStopping = errors.New("the agent is stopping")
)

// reasonOf is what DCS is told about err: what stopped the job, before what the adapter made of being stopped.
func reasonOf(ctx context.Context, err error) bridgev1.JobReason {
	var stop *ended
	if errors.As(context.Cause(ctx), &stop) {
		return stop.reason
	}
	var failure *Failure
	if errors.As(err, &failure) {
		return failure.Reason
	}
	return bridgev1.JobReason_JOB_REASON_AGENT_ERROR
}
