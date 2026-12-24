package folder

import (
	"context"
	"encoding/json"
	"errors"
	"io/fs"
	"log/slog"
	"strings"
	"time"
)

const ledgerPrefix = "folder-" // the resource's ID follows

// entry is a file as it was last looked at.
type entry struct {
	Size int64 `json:"s"`
	Time int64 `json:"t"`           // nanoseconds, by the clock of wherever the folder is
	Sum  sum   `json:"h,omitempty"` // of its bytes; none: too large to send
	// The job that sent it. DCS may never have got it: the next job says. Empty: DCS has it.
	Job string `json:"j,omitempty"`
}

func (e entry) is(one file) bool { return e.Size == one.size && e.Time == one.time.UnixNano() }

type sum string // SHA-256, in base64

// ledger is what is remembered of one folder, by each file's path in it.
type ledger struct {
	name    string
	files   map[string]entry
	bytes   map[sum]string // what was sent, and the job (as entry.Job)
	changed bool
}

// recall is the folder's ledger as a job begins. What another job sent counts only if DCS kept it.
func (f *Folder) recall(ctx context.Context, resource, lastKept string, resend bool) *ledger {
	l := &ledger{name: ledgerPrefix + resource, files: map[string]entry{}, bytes: map[sum]string{}}
	text, err := f.vault.Read(l.name)
	if err == nil {
		err = json.Unmarshal(text, &l.files)
	}
	if err != nil && !errors.Is(err, fs.ErrNotExist) { // every file is sent again, and DCS knows those it has
		f.log.WarnContext(ctx, "what was sent of a folder is not known", slog.Any("error", err))
		l.files, l.changed = map[string]entry{}, true
	}
	for path, one := range l.files {
		switch {
		case resend, one.Job != "" && one.Job != lastKept:
			delete(l.files, path)
			l.changed = true
			continue
		case one.Job != "":
			one.Job = ""
			l.files[path] = one
			l.changed = true
		}
		if one.Sum != "" {
			l.bytes[one.Sum] = ""
		}
	}
	return l
}

// knows says whether each file of a unit is as it was when it was last looked at, and whether each was sent then: one
// may have been too large.
func (l *ledger) knows(one unit) (same, whole bool) {
	same, whole = true, true
	for _, part := range one {
		was, ok := l.files[part.path]
		same = same && ok && was.is(part)
		whole = whole && was.Sum != ""
	}
	return same, whole
}

// sent says whether the same bytes went before, perhaps under another name.
func (l *ledger) sent(sums []sum) bool {
	for _, one := range sums {
		if _, ok := l.bytes[one]; !ok {
			return false
		}
	}
	return true
}

// note remembers a unit by its files' sums: sent by job, or by the job that sent the same bytes before.
func (l *ledger) note(one unit, sums []sum, job string) {
	for i, part := range one {
		by, before := l.bytes[sums[i]]
		if !before && sums[i] != "" {
			by = job
			l.bytes[sums[i]] = job
		}
		l.files[part.path] = entry{Size: part.size, Time: part.time.UnixNano(), Sum: sums[i], Job: by}
	}
	l.changed = true
}

// only forgets the files that are gone.
func (l *ledger) only(there map[string]bool) {
	for path := range l.files {
		if !there[path] {
			delete(l.files, path)
			l.changed = true
		}
	}
}

// keep writes the ledger down. Without it the next job sends the files again, which costs time and nothing else.
func (f *Folder) keep(ctx context.Context, l *ledger) {
	if !l.changed {
		return
	}
	text, err := json.Marshal(l.files)
	if err == nil {
		err = f.vault.Write(l.name, text)
	}
	if err != nil {
		f.log.WarnContext(ctx, "what was sent of a folder was not kept", slog.Any("error", err))
	}
}

// file is one in the folder, as it was seen.
type file struct {
	path string // in the folder, with slashes
	size int64
	time time.Time
}

func (f file) name() string { return f.path[strings.LastIndex(f.path, "/")+1:] }

// unit is what only makes sense together: a file, or a FoxPro table and its memo file.
type unit []file

func (u unit) size() (all int64) {
	for _, one := range u {
		all += one.size
	}
	return all
}

func (u unit) latest() time.Time {
	latest := u[0].time
	for _, one := range u[1:] {
		if one.time.After(latest) {
			latest = one.time
		}
	}
	return latest
}
