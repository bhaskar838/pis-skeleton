package folder

import (
	"cmp"
	"context"
	"errors"
	"io/fs"
	"log/slog"
	"os"
	"path"
	"path/filepath"
	"slices"
	"strings"

	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// Files that are never somebody's data, by how they end: half-written ones, locks, links and programs.
var never = map[string]bool{
	"tmp": true, "temp": true, "part": true, "partial": true, "crdownload": true, "download": true, "swp": true,
	"lock": true, "lck": true, "ldb": true, "laccdb": true, "lnk": true, "url": true,
	"exe": true, "dll": true, "msi": true, "sys": true, "drv": true, "ocx": true, "com": true, "scr": true,
}

// Files that a program changes in place while it runs. What a folder's list says of one is old until it is closed, so it
// is asked itself.
var inPlace = map[string]bool{
	"mdb": true, "accdb": true, "dbf": true, "fpt": true, "dbt": true, "db": true, "sqlite": true, "sqlite3": true,
}

// What SQLite keeps beside a database while a program has it open ("shop.db-wal"): nothing without it.
var beside = []string{"-wal", "-shm", "-journal"}

// A table's memo file, which holds the text of its long fields: of no use alone, and the table is not whole without it.
var memos = map[string]bool{"fpt": true, "dbt": true}

func kindOf(name string) string { return strings.ToLower(strings.TrimPrefix(path.Ext(name), ".")) }

// hidden is a file or a folder that is not for people: Office's own beside an open document, a system's.
func hidden(name string) bool {
	return strings.HasPrefix(name, ".") || strings.HasPrefix(name, "~$") || strings.HasPrefix(name, "$") ||
		strings.EqualFold(name, "Thumbs.db") || strings.EqualFold(name, "desktop.ini") ||
		strings.EqualFold(name, "System Volume Information")
}

func (r reach) wants(name string) bool {
	kind := kindOf(name)
	if slices.ContainsFunc(beside, func(end string) bool { return strings.HasSuffix(kind, end) }) {
		return false
	}
	return !hidden(name) && !never[kind] && (len(r.Kinds) == 0 || slices.Contains(r.Kinds, kind))
}

// listed is what is in the folder now.
type listed struct {
	units []unit // the oldest first, so that what is newest reaches DCS last
	there map[string]bool
	// lacking is why some of it could not be looked at: UNSPECIFIED when all of it was.
	lacking bridgev1.JobReason
}

type memo struct {
	of   string // the table's path without its ending, in small letters: Windows does not tell them apart
	file file
}

// list looks at the folder. A link is not followed: it leads out of what the owner chose.
func (f *Folder) list(ctx context.Context, root *os.Root, at reach) (*listed, error) {
	l := &listed{there: map[string]bool{}}
	found, texts, looked := []file{}, []memo{}, 0
	err := fs.WalkDir(root.FS(), ".", func(name string, entry fs.DirEntry, err error) error {
		if ctx.Err() != nil {
			return context.Cause(ctx)
		}
		if err != nil {
			return f.missed(ctx, l, name, entry, err)
		}
		if looked++; looked > maxLooked {
			return work.Fail(bridgev1.JobReason_JOB_REASON_TOO_MANY_FILES, nil)
		}
		if entry.IsDir() {
			if name != "." && (!at.Inside || strings.Count(name, "/") >= maxDepth || hidden(entry.Name())) ||
				f.mine(filepath.Join(at.Folder, filepath.FromSlash(name))) {
				return fs.SkipDir
			}
			return nil
		}
		text := memos[kindOf(name)]
		if !entry.Type().IsRegular() || !text && !at.wants(entry.Name()) || text && hidden(entry.Name()) {
			return nil
		}
		is, err := entry.Info()
		if err == nil && inPlace[kindOf(name)] {
			is, err = root.Stat(name)
		}
		if err != nil {
			return f.missed(ctx, l, name, nil, err)
		}
		one := file{path: name, size: is.Size(), time: is.ModTime()}
		if text {
			texts = append(texts, memo{stem(name), one})
			return nil
		}
		found = append(found, one)
		return nil
	})
	if err != nil {
		return nil, err
	}
	l.pair(found, texts)
	return l, nil
}

func stem(name string) string { return strings.ToLower(strings.TrimSuffix(name, path.Ext(name))) }

// pair makes units of the files, a table with its memo file.
func (l *listed) pair(found []file, texts []memo) {
	of := make(map[string]file, len(texts))
	for _, text := range texts {
		of[text.of] = text.file
	}
	for _, one := range found {
		whole := unit{one}
		if text, ok := of[stem(one.path)]; ok && kindOf(one.path) == "dbf" {
			whole = append(whole, text)
		}
		for _, part := range whole {
			l.there[part.path] = true
		}
		l.units = append(l.units, whole)
	}
	slices.SortFunc(l.units, func(a, b unit) int {
		return cmp.Or(a.latest().Compare(b.latest()), strings.Compare(a[0].path, b[0].path))
	})
}

// missed is something in the folder that could not be looked at: the rest of it can.
func (f *Folder) missed(ctx context.Context, l *listed, name string, entry fs.DirEntry, err error) error {
	switch {
	case name == ".":
		return err
	case errors.Is(err, fs.ErrNotExist): // gone since its folder was listed
		return nil
	}
	l.lacking = reasonOf(err)
	f.log.WarnContext(ctx, "a part of a folder cannot be read", slog.String("reason", l.lacking.String()),
		slog.Any("error", bare(err)))
	if entry != nil && entry.IsDir() {
		return fs.SkipDir
	}
	return nil
}

// reasonOf is why something in a folder that is open cannot be read.
func reasonOf(err error) bridgev1.JobReason {
	if errors.Is(err, fs.ErrPermission) {
		return bridgev1.JobReason_JOB_REASON_UNAUTHORIZED
	}
	return bridgev1.JobReason_JOB_REASON_SOURCE_ERROR
}
