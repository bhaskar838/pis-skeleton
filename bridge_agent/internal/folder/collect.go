package folder

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"errors"
	"io"
	"io/fs"
	"log/slog"
	"os"
	"strings"
	"time"
	"unicode/utf8"

	"google.golang.org/protobuf/types/known/timestamppb"

	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	blockBytes = 1 << 20
	maxName    = 255 // FilePart.name
)

var (
	errChanging = errors.New("a file changes while it is read")
	errGone     = errors.New("a file is gone")
)

// Do is Adapter's.
func (f *Folder) Do(
	ctx context.Context, resource settings.Resource, job *bridgev1.Job, out work.Output,
) (*bridgev1.JobFinished, error) {
	at, err := reachOf(resource)
	if err != nil {
		return nil, err
	}
	root, err := open(ctx, at)
	if err != nil {
		if ctx.Err() != nil {
			return nil, context.Cause(ctx)
		}
		return nil, work.Fail(whyClosed(err), bare(err))
	}
	defer root.Close() //nolint:errcheck // only read
	spec := job.GetCollectFiles()
	c := &collecting{
		Folder: f, spec: spec, job: job.GetJobId(), root: root, out: out, began: time.Now(),
		known: f.recall(ctx, resource.ID, spec.GetLastKeptJobId(), spec.GetResend()),
	}
	return c.all(ctx, at)
}

// collecting is one job's work.
type collecting struct {
	*Folder
	spec  *bridgev1.CollectFiles
	job   string
	root  *os.Root
	out   work.Output
	began time.Time
	known *ledger

	count bridgev1.FilesCollected
	bytes uint64
	// missing is what the job says it lacks: the first of these that is so.
	full     bool
	lacking  bridgev1.JobReason
	tooLarge bool // one that DCS has not heard of
}

func (c *collecting) all(ctx context.Context, at reach) (*bridgev1.JobFinished, error) {
	found, err := c.list(ctx, c.root, at)
	if err != nil {
		return nil, told(ctx, err)
	}
	c.lacking = found.lacking
	for _, one := range found.units {
		if err := c.unit(ctx, one); err != nil {
			return nil, err
		}
		if c.full {
			break
		}
	}
	if found.lacking == bridgev1.JobReason_JOB_REASON_UNSPECIFIED {
		c.known.only(found.there)
	}
	c.keep(ctx, c.known)
	end := &bridgev1.JobFinished{
		Outcome: bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED,
		Result:  &bridgev1.JobFinished_FilesCollected{FilesCollected: &c.count},
	}
	switch {
	case c.full:
		end.Reason = bridgev1.JobReason_JOB_REASON_TOO_MANY_FILES
	case c.lacking != bridgev1.JobReason_JOB_REASON_UNSPECIFIED:
		end.Reason = c.lacking
	case c.tooLarge:
		end.Reason = bridgev1.JobReason_JOB_REASON_FILE_TOO_LARGE
	case c.count.GetSent() == 0:
		end.Outcome = bridgev1.JobOutcome_JOB_OUTCOME_UNCHANGED
	}
	if end.GetReason() != bridgev1.JobReason_JOB_REASON_UNSPECIFIED {
		end.Outcome = bridgev1.JobOutcome_JOB_OUTCOME_PARTIAL
	}
	return end, nil
}

// unit sends one, unless there is a reason not to. An error ends the job.
func (c *collecting) unit(ctx context.Context, one unit) error {
	files, size := uint32(len(one)), uint64(max(one.size(), 0)) //nolint:gosec // one or two
	same, whole := c.known.knows(one)
	switch {
	case size > c.spec.GetMaxFileBytes():
		c.count.TooLarge += files
		if !same {
			c.tooLarge = true
			c.known.note(one, make([]sum, len(one)), "")
		}
		return nil
	case same && whole:
		c.count.SeenBefore += files
		return nil
	case c.count.GetSent()+files > c.spec.GetMaxFiles() || c.bytes+size > c.spec.GetMaxBytes():
		// a job always sends something, or the same file would be in its way for ever
		if c.count.GetSent() > 0 {
			c.full = true
			return nil
		}
	}
	if err := c.out.Rest(); err != nil {
		return err
	}
	sums, err := c.sums(ctx, one)
	if err == nil && c.known.sent(sums) {
		c.known.note(one, sums, c.job)
		c.count.SeenBefore += files
		return nil
	}
	if err == nil {
		err = c.send(ctx, one, sums)
	}
	switch {
	case err == nil:
		c.known.note(one, sums, c.job)
		c.count.Sent += files
		c.bytes += size
		return nil
	case ctx.Err() != nil:
		return context.Cause(ctx)
	case errors.Is(err, errGone):
		return nil
	case errors.Is(err, errChanging):
		c.count.StillChanging += files
		return nil
	}
	var bad *unreadable
	if !errors.As(err, &bad) { // not the file's: the spool's
		return err
	}
	c.lacking = reasonOf(bad.err)
	c.log.WarnContext(ctx, "a file cannot be read", slog.String("reason", c.lacking.String()), slog.Any("error", bare(bad.err)))
	return nil
}

// sums reads a unit's files once, for what they hold now.
func (c *collecting) sums(ctx context.Context, one unit) ([]sum, error) {
	sums := make([]sum, len(one))
	for i, part := range one {
		var err error
		if sums[i], err = c.read(ctx, part, io.Discard); err != nil {
			return nil, err
		}
	}
	return sums, nil
}

// send reads them again, later, into the job's parts: what holds still has the same bytes both times.
func (c *collecting) send(ctx context.Context, one unit, sums []sum) error {
	if err := c.wait(ctx); err != nil {
		return err
	}
	for _, part := range one { // before the first is sent: a table without its memo file is of little use
		if is, err := c.root.Stat(part.path); err != nil {
			return why(err)
		} else if !part.same(is) {
			return errChanging
		}
	}
	for i, part := range one {
		is := &bridgev1.Part{Content: &bridgev1.Part_File{File: &bridgev1.FilePart{
			Name: named(part.name()), ModifiedAt: timestamppb.New(part.time),
		}}}
		if err := c.out.Part(is, func(into io.Writer) error {
			again, err := c.read(ctx, part, into)
			if err == nil && again != sums[i] {
				err = errChanging
			}
			return err
		}); err != nil {
			return err
		}
	}
	return nil
}

// wait is until the files have had time to change since they were listed.
func (c *collecting) wait(ctx context.Context) error {
	timer := time.NewTimer(time.Until(c.began.Add(c.still)))
	defer timer.Stop()
	select {
	case <-timer.C:
		return nil
	case <-ctx.Done():
		return context.Cause(ctx)
	}
}

func (f file) same(is fs.FileInfo) bool { return is.Size() == f.size && is.ModTime().Equal(f.time) }

// read passes a file on, if it is the one that was listed from its beginning to its end.
func (c *collecting) read(ctx context.Context, part file, into io.Writer) (sum, error) {
	from, err := c.root.Open(part.path)
	if err != nil {
		return "", why(err)
	}
	defer from.Close() //nolint:errcheck // only read
	if is, err := from.Stat(); err != nil {
		return "", why(err)
	} else if !part.same(is) {
		return "", errChanging
	}
	whole, block, size := sha256.New(), make([]byte, blockBytes), int64(0)
	for {
		if ctx.Err() != nil {
			return "", context.Cause(ctx)
		}
		n, err := from.Read(block)
		size += int64(n)
		whole.Write(block[:n])
		if _, full := into.Write(block[:n]); full != nil {
			return "", full
		}
		if errors.Is(err, io.EOF) {
			break
		} else if err != nil {
			return "", why(err)
		}
	}
	if is, err := from.Stat(); err != nil {
		return "", why(err)
	} else if !part.same(is) || size != part.size {
		return "", errChanging
	}
	return sum(base64.RawStdEncoding.EncodeToString(whole.Sum(nil))), nil
}

// unreadable is an error of the file's own.
type unreadable struct{ err error }

func (e *unreadable) Error() string { return e.err.Error() }

func (e *unreadable) Unwrap() error { return e.err }

func why(err error) error {
	switch {
	case errors.Is(err, fs.ErrNotExist):
		return errGone
	case inUse(err):
		return errChanging
	default:
		return &unreadable{err}
	}
}

// told is an error of the folder's as the engine wants it.
func told(ctx context.Context, err error) error {
	var failure *work.Failure
	if ctx.Err() != nil || errors.As(err, &failure) {
		return err
	}
	return work.Fail(whyClosed(err), bare(err))
}

// bare is err without a file's name, which may be a customer's: the log has none.
func bare(err error) error {
	var at *fs.PathError
	if errors.As(err, &at) {
		return at.Err
	}
	return err
}

// named is a file's name as the protocol takes it.
func named(name string) string {
	name = strings.Map(func(r rune) rune {
		if r < ' ' || r == '/' || r == '\\' {
			return '_'
		}
		return r
	}, strings.ToValidUTF8(name, "_"))
	if over := utf8.RuneCountInString(name) - maxName; over > 0 { // its end says what it is
		kept := []rune(name)
		name = string(kept[:maxName/2]) + string(kept[maxName/2+over:])
	}
	return name
}
