// Package tally reads TallyPrime and Tally.ERP 9 through their own XML server, with the reports an owner would export by
// hand: the companies that are open, the masters and the Day Book (ADR-0162).
//
// Tally does one thing at a time and its window stands still meanwhile. So it is asked one question at a time, whatever
// number of jobs and resources point at it, and left alone for a while between two exports.
package tally

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/netip"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	"google.golang.org/protobuf/proto"

	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	thisComputer = "localhost"
	usualPort    = "9000"
	// silence is the longest Tally may say nothing: it makes a whole report before it sends the first byte.
	silence = 10 * time.Minute
	// listing is the longest a small question may take.
	listing = 2 * time.Minute
	// breath is the longest Tally is left alone between two exports: as long as the last one took, at most this.
	breath = 10 * time.Second
	// maxParts is JobFinished.parts.
	maxParts = 2000
)

// Tally is the adapter.
type Tally struct {
	log     *slog.Logger
	client  *client
	breath  time.Duration
	listing time.Duration

	mu     sync.Mutex
	places map[string]chan struct{} // one question at a time, by address
}

// New is the adapter for Tally.
func New(log *slog.Logger) *Tally {
	return &Tally{log: log, client: newClient(silence), breath: breath, listing: listing, places: map[string]chan struct{}{}}
}

// Kind is Adapter's.
func (*Tally) Kind() bridgev1.Adapter { return bridgev1.Adapter_ADAPTER_TALLY }

// Takes is Adapter's.
func (*Tally) Takes(job *bridgev1.Job) bool {
	return job.GetListTallyCompanies() != nil || job.GetExportTally() != nil
}

// reach is where one Tally is.
type reach struct {
	Address string `json:"address"` // host:port
}

func reachOf(resource settings.Resource) (string, error) {
	var at reach
	if err := json.Unmarshal(resource.Reach, &at); err != nil {
		return "", err
	}
	return at.Address, nil
}

// Form is Adapter's.
func (*Tally) Form() work.Form {
	return work.Form{
		Title: "Tally",
		Help: "TallyPrime (or Tally.ERP 9) must be running with its server switched on. In TallyPrime press F1, then " +
			"Settings, then Connectivity (Advanced Configuration in older versions), and let TallyPrime act as a server. " +
			"DCS can read the companies that are open in Tally. It never changes anything in Tally.",
		Fields: []work.Field{
			{Name: "computer", Title: "Computer that runs Tally", Default: thisComputer},
			{Name: "port", Title: "Tally's port", Default: usualPort},
		},
	}
}

var hostName = regexp.MustCompile(`^[A-Za-z0-9_]([A-Za-z0-9._-]{0,251}[A-Za-z0-9_])?$`)

// Offer is Adapter's.
func (*Tally) Offer(values map[string]string) (settings.Resource, error) {
	computer, port := strings.TrimSpace(values["computer"]), strings.TrimSpace(values["port"])
	if computer == "" {
		computer = thisComputer
	}
	if port == "" {
		port = usualPort
	}
	if ip, err := netip.ParseAddr(computer); err == nil {
		if !near(ip) {
			return settings.Resource{}, settings.Wrong("DCS Bridge reads Tally on this computer or in the office's own network only.")
		}
	} else if !hostName.MatchString(computer) {
		return settings.Resource{}, settings.Wrong("Give the name or the IP address of the computer that runs Tally, such as localhost.")
	}
	number, err := strconv.ParseUint(port, 10, 16)
	if err != nil || number == 0 {
		return settings.Resource{}, settings.Wrong("Tally's port is a number from 1 to 65535. It is 9000 unless somebody changed it.")
	}
	at, err := json.Marshal(reach{Address: net.JoinHostPort(computer, strconv.FormatUint(number, 10))})
	return settings.Resource{Adapter: bridgev1.Adapter_ADAPTER_TALLY, Reach: at}, err
}

// Place is Adapter's.
func (*Tally) Place(resource settings.Resource) string {
	address, err := reachOf(resource)
	if err != nil {
		return ""
	}
	return address
}

// Look is Adapter's. It asks nothing that makes Tally work.
func (t *Tally) Look(ctx context.Context, resource settings.Resource) bridgev1.ResourceState {
	address, err := reachOf(resource)
	if err != nil {
		return bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE
	}
	select {
	case t.place(address) <- struct{}{}:
		defer t.leave(address)
	default: // it answers a job of another resource
		return bridgev1.ResourceState_RESOURCE_STATE_READY
	}
	if err := t.client.greet(ctx, address); err != nil {
		return bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE
	}
	return bridgev1.ResourceState_RESOURCE_STATE_READY
}

func (t *Tally) place(address string) chan struct{} {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.places[address] == nil {
		t.places[address] = make(chan struct{}, 1)
	}
	return t.places[address]
}

func (t *Tally) leave(address string) { <-t.place(address) }

// trouble is what went wrong with one question to Tally.
type trouble struct {
	reason bridgev1.JobReason
	err    error
}

func (e *trouble) Error() string { return e.err.Error() }

func (e *trouble) Unwrap() error { return e.err }

func answeredBadly(words string) error {
	return &trouble{bridgev1.JobReason_JOB_REASON_SOURCE_ERROR, errors.New(words)}
}

// told is err as the engine wants it.
func told(err error) error {
	var bad *trouble
	if errors.As(err, &bad) {
		return work.Fail(bad.reason, bad.err)
	}
	return err
}

// Do is Adapter's.
func (t *Tally) Do(
	ctx context.Context, resource settings.Resource, job *bridgev1.Job, out work.Output,
) (*bridgev1.JobFinished, error) {
	address, err := reachOf(resource)
	if err != nil {
		return nil, err
	}
	select {
	case t.place(address) <- struct{}{}:
		defer t.leave(address)
	case <-ctx.Done():
		return nil, context.Cause(ctx)
	}
	open, err := t.companies(ctx, address)
	if err != nil {
		return nil, told(err)
	}
	if job.GetListTallyCompanies() != nil {
		return &bridgev1.JobFinished{
			Outcome: bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED,
			Result:  &bridgev1.JobFinished_TallyCompanies{TallyCompanies: &bridgev1.TallyCompanies{Companies: open}},
		}, nil
	}
	return t.export(ctx, address, open, job.GetExportTally(), out)
}

func (t *Tally) export(
	ctx context.Context, address string, open []*bridgev1.TallyCompany, spec *bridgev1.ExportTally, out work.Output,
) (*bridgev1.JobFinished, error) {
	exports, err := exportsOf(spec)
	if err != nil {
		return nil, work.Fail(bridgev1.JobReason_JOB_REASON_NOT_VALID, err)
	}
	company, err := find(open, spec.GetCompany())
	if err != nil {
		return nil, told(err)
	}
	ids := company.GetAlterationIds()
	end := &bridgev1.JobFinished{
		Outcome: bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED,
		Result:  &bridgev1.JobFinished_TallyExported{TallyExported: &bridgev1.TallyExported{AlterationIds: ids}},
	}
	if last := spec.GetUnlessUnchanged(); last != nil && ids != nil && proto.Equal(last, ids) {
		end.Outcome = bridgev1.JobOutcome_JOB_OUTCOME_UNCHANGED
		return end, nil
	}
	var bad *trouble
	parts, took := 0, time.Duration(0)
	for _, one := range exports {
		if err := t.rest(ctx, out, took); err != nil {
			return nil, err
		}
		began := time.Now()
		err := out.Part(one.part(), func(into io.Writer) error { return t.one(ctx, address, company.GetCompany(), one, into) })
		took = time.Since(began)
		var wrong *trouble
		switch {
		case err == nil:
			parts++
			continue
		case errors.Is(err, errNothing): // DCS knows what it asked for: what is not there holds nothing
			continue
		case ctx.Err() != nil:
			return nil, context.Cause(ctx)
		case !errors.As(err, &wrong): // not Tally's: the spool's
			return nil, err
		}
		bad = wrong
		t.log.WarnContext(ctx, "an export of Tally failed", slog.String("export", one.String()),
			slog.String("reason", wrong.reason.String()), slog.Any("error", wrong.err))
		if wrong.reason != bridgev1.JobReason_JOB_REASON_SOURCE_ERROR {
			break // it would be the same for the others
		}
	}
	switch {
	case bad == nil:
		return end, nil
	case parts == 0:
		return nil, told(bad)
	default:
		end.Outcome, end.Reason = bridgev1.JobOutcome_JOB_OUTCOME_PARTIAL, bad.reason
		return end, nil
	}
}

// rest leaves Tally to the person who works in it, for as long as the last export kept it from them.
func (t *Tally) rest(ctx context.Context, out work.Output, took time.Duration) error {
	if err := out.Rest(); err != nil {
		return err
	}
	pause := time.NewTimer(min(took, t.breath))
	defer pause.Stop()
	select {
	case <-pause.C:
		return nil
	case <-ctx.Done():
		return context.Cause(ctx)
	}
}

// one is one export, passed on as Tally sends it and read on the way: that it is whole, about this company, of the kind
// and the days asked for. Tally has been known to answer with something else and call it a success.
func (t *Tally) one(ctx context.Context, address string, company *bridgev1.TallyCompanyRef, asked export, into io.Writer) error {
	empty, err := t.pass(ctx, address, company, asked, into)
	var bad *trouble
	if err != nil && (!errors.As(err, &bad) || bad.reason != bridgev1.JobReason_JOB_REASON_SOURCE_ERROR) {
		return err
	}
	// somebody may have closed the company meanwhile, and another one is then the current one
	open, gone := t.companies(ctx, address)
	if gone == nil {
		_, gone = find(open, company)
	}
	if gone != nil {
		return gone
	}
	if err == nil && empty {
		return errNothing
	}
	return err
}

func (t *Tally) pass(
	ctx context.Context, address string, company *bridgev1.TallyCompanyRef, asked export, into io.Writer,
) (empty bool, err error) {
	answer, err := t.client.ask(ctx, address, asked.request(company.GetName()))
	if err != nil {
		return false, err
	}
	defer answer.Close() //nolint:errcheck // read to its end, or given up
	found, err := readExport(io.TeeReader(answer, into), answer.charset, asked)
	if err != nil {
		return false, err
	}
	return found.wanted == 0, found.fits(asked, company.GetName())
}

// errNothing is an export with nothing in it: a month without vouchers, a business without godowns.
var errNothing = errors.New("nothing to export")

// find is the open company a job means. Its GUID decides: a company may be renamed. But Tally knows it by its name, so
// no other open one may have the same.
func find(open []*bridgev1.TallyCompany, wanted *bridgev1.TallyCompanyRef) (*bridgev1.TallyCompany, error) {
	var found *bridgev1.TallyCompany
	for _, one := range open {
		if one.GetCompany().GetGuid() != wanted.GetGuid() {
			continue
		}
		if found == nil || one.GetCompany().GetName() == wanted.GetName() {
			found = one
		}
	}
	if found == nil {
		return nil, &trouble{bridgev1.JobReason_JOB_REASON_COMPANY_NOT_LOADED, errors.New("the company is not open in Tally")}
	}
	for _, one := range open {
		if one != found && strings.EqualFold(one.GetCompany().GetName(), found.GetCompany().GetName()) {
			return nil, answeredBadly("two companies of the same name are open in Tally")
		}
	}
	return found, nil
}

func (t *Tally) companies(ctx context.Context, address string) ([]*bridgev1.TallyCompany, error) {
	within, cancel := context.WithTimeout(ctx, t.listing)
	defer cancel()
	answer, err := t.client.ask(within, address, companiesRequest)
	if err == nil {
		defer answer.Close() //nolint:errcheck // read to its end, or given up
		var open []*bridgev1.TallyCompany
		if open, err = readCompanies(answer, answer.charset); err == nil {
			return open, nil
		}
	}
	if ctx.Err() != nil {
		return nil, context.Cause(ctx)
	}
	return nil, err
}
