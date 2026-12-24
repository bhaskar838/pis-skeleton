package folder

import (
	"bytes"
	"context"
	"errors"
	"io"
	"io/fs"
	"log/slog"
	"maps"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/timestamppb"

	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/work"
	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/protocol/jsonlog"
)

const (
	first  = "11111111-1111-4111-8111-111111111111"
	second = "22222222-2222-4222-8222-222222222222"
	third  = "33333333-3333-4333-8333-333333333333"
)

var day = time.Date(2026, 4, 1, 9, 0, 0, 0, time.UTC)

// memory is a vault that forgets at the end of the test.
type memory map[string][]byte

func (m memory) Read(name string) ([]byte, error) {
	if data, ok := m[name]; ok {
		return data, nil
	}
	return nil, fs.ErrNotExist
}

func (m memory) Write(name string, data []byte) error { m[name] = bytes.Clone(data); return nil }

func (m memory) Remove(name string) error { delete(m, name); return nil }

func (m memory) Names(prefix string) (names []string, err error) {
	for name := range m {
		if strings.HasPrefix(name, prefix) {
			names = append(names, name)
		}
	}
	return names, nil
}

// kept is an Output that keeps what it gets in memory.
type kept struct {
	parts  []*bridgev1.Part
	texts  []string
	rest   func() error
	before func(name string) // a file is read for the last time
	full   error
}

func (k *kept) Part(part *bridgev1.Part, write func(io.Writer) error) error {
	if k.before != nil {
		k.before(part.GetFile().GetName())
	}
	var text bytes.Buffer
	if err := write(&text); err != nil {
		return err
	}
	if k.full != nil {
		return k.full
	}
	k.parts, k.texts = append(k.parts, part), append(k.texts, text.String())
	return nil
}

func (k *kept) Rest() error {
	if k.rest == nil {
		return nil
	}
	return k.rest()
}

func (k *kept) names() []string {
	names := []string{}
	for _, part := range k.parts {
		names = append(names, part.GetFile().GetName())
	}
	return names
}

type rig struct {
	*testing.T
	*Folder
	dir      string
	vault    memory
	resource settings.Resource
}

// watched is a folder its owner allowed, with values besides its path.
func watched(t *testing.T, values map[string]string) *rig {
	t.Helper()
	r := &rig{T: t, dir: t.TempDir(), vault: memory{}}
	r.Folder = Files(r.vault, []string{filepath.Join(r.dir, "own")}, jsonlog.New(io.Discard, "test", slog.LevelInfo))
	r.still = 0
	all := map[string]string{"folder": r.dir, "kinds": "csv, dbf, mdb, txt"}
	maps.Copy(all, values)
	resource, err := r.Offer(all)
	if err != nil {
		t.Fatal(err)
	}
	r.resource = resource
	r.resource.ID = "folder"
	return r
}

// put writes a file as if days after the first.
func (r *rig) put(name, text string, days int) {
	r.Helper()
	at := filepath.Join(r.dir, filepath.FromSlash(name))
	if err := os.MkdirAll(filepath.Dir(at), 0o750); err != nil {
		r.Fatal(err)
	}
	if err := os.WriteFile(at, []byte(text), 0o600); err != nil {
		r.Fatal(err)
	}
	when := day.AddDate(0, 0, days)
	if err := os.Chtimes(at, when, when); err != nil {
		r.Fatal(err)
	}
}

func asking(job string, change func(*bridgev1.CollectFiles)) *bridgev1.Job {
	spec := &bridgev1.CollectFiles{MaxFiles: 100, MaxFileBytes: 1000, MaxBytes: 10_000}
	if change != nil {
		change(spec)
	}
	return &bridgev1.Job{JobId: job, Spec: &bridgev1.Job_CollectFiles{CollectFiles: spec}}
}

func after(job string) func(*bridgev1.CollectFiles) {
	return func(spec *bridgev1.CollectFiles) { spec.LastKeptJobId = job }
}

func (r *rig) collect(job *bridgev1.Job, out *kept) *bridgev1.JobFinished {
	r.Helper()
	end, err := r.Do(r.Context(), r.resource, job, out)
	if err != nil {
		r.Fatal(err)
	}
	return end
}

// is checks a job's end: how it ended, and why, what was sent, and the counts of what was not.
func (r *rig) is(end *bridgev1.JobFinished, out *kept, outcome bridgev1.JobOutcome, why bridgev1.JobReason, count *bridgev1.FilesCollected, names ...string) {
	r.Helper()
	count.Sent = uint32(len(names)) //nolint:gosec // a few
	if end.GetOutcome() != outcome || end.GetReason() != why || !proto.Equal(end.GetFilesCollected(), count) {
		r.Errorf("%v", end)
	}
	if !slices.Equal(out.names(), append([]string{}, names...)) {
		r.Errorf("sent %q, not %q", out.names(), names)
	}
	if err := protocol.Check(end.GetFilesCollected()); err != nil {
		r.Error(err)
	}
	for _, part := range out.parts {
		if err := protocol.Check(part.GetFile()); err != nil {
			r.Error(err)
		}
	}
}

func reason(err error) bridgev1.JobReason {
	var failure *work.Failure
	if errors.As(err, &failure) {
		return failure.Reason
	}
	return bridgev1.JobReason_JOB_REASON_UNSPECIFIED
}

const (
	succeeded = bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED
	partial   = bridgev1.JobOutcome_JOB_OUTCOME_PARTIAL
	unchanged = bridgev1.JobOutcome_JOB_OUTCOME_UNCHANGED
	fine      = bridgev1.JobReason_JOB_REASON_UNSPECIFIED
	tooMany   = bridgev1.JobReason_JOB_REASON_TOO_MANY_FILES
	tooLarge  = bridgev1.JobReason_JOB_REASON_FILE_TOO_LARGE
)

func TestAFileIsSentOnceAndAgainWhenItChanges(t *testing.T) {
	r := watched(t, nil)
	r.put("b.csv", "b", 1)
	r.put("a.csv", "a", 2)
	r.put("photo.jpg", "not of a kind the owner named", 0)
	out := &kept{}
	r.is(r.collect(asking(first, nil), out), out, succeeded, fine, &bridgev1.FilesCollected{}, "b.csv", "a.csv")
	if !out.parts[0].GetFile().GetModifiedAt().AsTime().Equal(day.AddDate(0, 0, 1)) || out.texts[1] != "a" {
		t.Errorf("%v: %q", out.parts, out.texts)
	}

	out = &kept{}
	r.is(r.collect(asking(second, after(first)), out), out, unchanged, fine, &bridgev1.FilesCollected{SeenBefore: 2})

	r.put("a.csv", "a, changed", 3)
	r.put("c.csv", "", 4)                // an empty file is a file
	r.put("b.csv", "b", 5)               // saved again, the same
	r.put("a copy.csv", "a, changed", 6) // the same bytes twice
	out = &kept{}
	r.is(r.collect(asking(third, after(second)), out), out, succeeded, fine, &bridgev1.FilesCollected{SeenBefore: 2}, "a.csv", "c.csv")

	// one that moves is not a new one
	if err := os.Rename(filepath.Join(r.dir, "c.csv"), filepath.Join(r.dir, "c, old.csv")); err != nil {
		t.Fatal(err)
	}
	out = &kept{}
	r.is(r.collect(asking(first, after(third)), out), out, unchanged, fine, &bridgev1.FilesCollected{SeenBefore: 4})
}

func TestWhatDCSDidNotKeepIsSentAgain(t *testing.T) {
	r := watched(t, nil)
	r.put("a.csv", "a", 1)
	out := &kept{}
	r.collect(asking(first, nil), out)
	r.put("b.csv", "b", 2)
	r.collect(asking(second, after(first)), &kept{}) // b went, and never arrived
	out = &kept{}
	r.is(r.collect(asking(third, after(first)), out), out, succeeded, fine, &bridgev1.FilesCollected{SeenBefore: 1}, "b.csv")
	// the same job once more, as its next attempt
	out = &kept{}
	r.is(r.collect(asking(third, after(first)), out), out, succeeded, fine, &bridgev1.FilesCollected{SeenBefore: 1}, "b.csv")

	out = &kept{}
	again := asking(first, func(spec *bridgev1.CollectFiles) { spec.Resend, spec.LastKeptJobId = true, third })
	r.is(r.collect(again, out), out, succeeded, fine, &bridgev1.FilesCollected{}, "a.csv", "b.csv")

	r.vault[ledgerPrefix+"folder"] = []byte("{") // damaged
	out = &kept{}
	r.is(r.collect(asking(second, after(first)), out), out, succeeded, fine, &bridgev1.FilesCollected{}, "a.csv", "b.csv")
}

func TestAFileThatIsBeingWrittenWaits(t *testing.T) {
	for name, change := range map[string]func(r *rig){
		"longer":                   func(r *rig) { r.put("a.csv", "a, and more", 1) },
		"as long, at another time": func(r *rig) { r.put("a.csv", "b", 2) },
		"other bytes and nothing else": func(r *rig) { // a program that keeps it open: its time is told late
			r.put("a.csv", "b", 1)
		},
		"gone": func(r *rig) { _ = os.Remove(filepath.Join(r.dir, "a.csv")) },
	} {
		t.Run(name, func(t *testing.T) {
			r := watched(t, nil)
			r.put("a.csv", "a", 1)
			r.put("z.csv", "z", 2)
			out := &kept{before: func(name string) {
				if name == "a.csv" {
					change(r)
				}
			}}
			count := &bridgev1.FilesCollected{StillChanging: 1}
			if name == "gone" {
				count.StillChanging = 0
			}
			r.is(r.collect(asking(first, nil), out), out, succeeded, fine, count, "z.csv")
			if name == "gone" {
				return
			}
			out = &kept{}
			r.is(r.collect(asking(second, after(first)), out), out, succeeded, fine, &bridgev1.FilesCollected{SeenBefore: 1}, "a.csv")
		})
	}
}

func TestItLooksTwice(t *testing.T) {
	r := watched(t, nil)
	r.put("a.csv", "a", 1)
	r.put("b.csv", "b", 2)
	synctest.Test(t, func(t *testing.T) {
		r.still = still
		began := time.Now()
		if _, err := r.Do(t.Context(), r.resource, asking(first, nil), &kept{}); err != nil {
			t.Fatal(err)
		}
		if took := time.Since(began); took != still { // once, however many files there are
			t.Errorf("it took %s", took)
		}
		ctx, cancel := context.WithTimeout(t.Context(), time.Second)
		defer cancel()
		if _, err := r.Do(ctx, r.resource, asking(second, nil), &kept{}); !errors.Is(err, context.DeadlineExceeded) {
			t.Errorf("a job that is over: %v", err)
		}
	})
}

func TestWhatOneJobTakes(t *testing.T) {
	r := watched(t, nil)
	for i, name := range []string{"a.csv", "b.csv", "c.csv", "d.csv", "e.csv"} {
		r.put(name, strings.Repeat(name[:1], 100), i)
	}
	r.put("large.csv", strings.Repeat("x", 1001), 9)
	two := func(job string, last string) (*bridgev1.JobFinished, *kept) {
		out := &kept{}
		return r.collect(asking(job, func(spec *bridgev1.CollectFiles) { spec.MaxFiles, spec.LastKeptJobId = 2, last }), out), out
	}
	end, out := two(first, "")
	r.is(end, out, partial, tooMany, &bridgev1.FilesCollected{}, "a.csv", "b.csv")
	end, out = two(second, first)
	r.is(end, out, partial, tooMany, &bridgev1.FilesCollected{SeenBefore: 2}, "c.csv", "d.csv")
	end, out = two(third, second)
	r.is(end, out, partial, tooLarge, &bridgev1.FilesCollected{SeenBefore: 4, TooLarge: 1}, "e.csv")
	end, out = two(first, third) // said once, counted every time
	r.is(end, out, unchanged, fine, &bridgev1.FilesCollected{SeenBefore: 5, TooLarge: 1})

	out = &kept{} // DCS takes larger ones now, but not many at once
	end = r.collect(asking(second, func(spec *bridgev1.CollectFiles) {
		spec.Resend, spec.MaxFileBytes, spec.MaxBytes = true, 2000, 250
	}), out)
	r.is(end, out, partial, tooMany, &bridgev1.FilesCollected{}, "a.csv", "b.csv")
	out = &kept{} // one that is more than a whole job takes still goes, alone
	end = r.collect(asking(third, func(spec *bridgev1.CollectFiles) {
		spec.LastKeptJobId, spec.MaxFileBytes, spec.MaxBytes = second, 2000, 99
	}), out)
	r.is(end, out, partial, tooMany, &bridgev1.FilesCollected{SeenBefore: 2}, "c.csv")
}

func TestATableGoesWithItsMemoFile(t *testing.T) {
	r := watched(t, nil)
	r.put("SALES.DBF", "table", 3)
	r.put("Sales.fpt", "texts", 1)
	r.put("alone.fpt", "of no table", 1)
	r.put("items.dbf", "no memo", 2)
	out := &kept{}
	r.is(r.collect(asking(first, nil), out), out, succeeded, fine, &bridgev1.FilesCollected{}, "items.dbf", "SALES.DBF", "Sales.fpt")
	r.put("Sales.fpt", "other texts", 4)
	out = &kept{}
	r.is(r.collect(asking(second, after(first)), out), out, succeeded, fine, &bridgev1.FilesCollected{SeenBefore: 1}, "SALES.DBF", "Sales.fpt")
	r.put("Sales.fpt", strings.Repeat("x", 1000), 5) // the two together are too large
	out = &kept{}
	r.is(r.collect(asking(third, after(second)), out), out, partial, tooLarge, &bridgev1.FilesCollected{SeenBefore: 1, TooLarge: 2})
}

func TestWhatIsLeftOut(t *testing.T) {
	put := func(r *rig) {
		for _, name := range []string{
			"a.csv", "in/B.CSV", "in/deep/c.csv", "~$open.csv", ".hidden.csv", "own/vault.csv", ".git/d.csv", "$RECYCLE.BIN/e.csv",
			"half.csv.tmp", "run.exe", "shop.db-wal", "shop.db-journal",
		} {
			r.put(name, name, 1)
		}
		if err := os.Symlink(filepath.Dir(r.dir), filepath.Join(r.dir, "out.csv")); err != nil && runtime.GOOS != "windows" {
			r.Fatal(err)
		}
	}
	r := watched(t, nil)
	put(r)
	out := &kept{}
	r.is(r.collect(asking(first, nil), out), out, succeeded, fine, &bridgev1.FilesCollected{}, "a.csv")
	r = watched(t, map[string]string{"inside": "yes", "kinds": "*"})
	put(r)
	out = &kept{}
	r.is(r.collect(asking(first, nil), out), out, succeeded, fine, &bridgev1.FilesCollected{}, "a.csv", "B.CSV", "c.csv")
}

func TestWhatCannotBeRead(t *testing.T) {
	r := watched(t, map[string]string{"inside": "yes"})
	r.put("a.csv", "a", 1)
	r.put("in/b.csv", "b", 1)
	r.collect(asking(first, nil), &kept{})
	if runtime.GOOS != "windows" && os.Geteuid() != 0 { // modes mean little on Windows, and nothing to root
		in := filepath.Join(r.dir, "in")
		if err := os.Chmod(in, 0); err != nil {
			t.Fatal(err)
		}
		out := &kept{}
		denied := bridgev1.JobReason_JOB_REASON_UNAUTHORIZED
		r.is(r.collect(asking(second, after(first)), out), out, partial, denied, &bridgev1.FilesCollected{SeenBefore: 1})
		if err := os.Chmod(in, 0o700); err != nil { //nolint:gosec // to look into it again
			t.Fatal(err)
		}
		out = &kept{} // and what was sent from there is not forgotten meanwhile
		r.is(r.collect(asking(third, after(second)), out), out, unchanged, fine, &bridgev1.FilesCollected{SeenBefore: 2})
	}

	full := work.Fail(bridgev1.JobReason_JOB_REASON_SPOOL_FULL, nil)
	r.put("c.csv", "c", 2)
	if _, err := r.Do(t.Context(), r.resource, asking(first, after(third)), &kept{full: full}); !errors.Is(err, full) {
		t.Errorf("the spool's own reason: %v", err)
	}
	stop := errors.New("the office opened, and the job ran out of time")
	if _, err := r.Do(t.Context(), r.resource, asking(first, after(third)), &kept{rest: func() error { return stop }}); !errors.Is(err, stop) {
		t.Errorf("the engine's: %v", err)
	}

	if r.Look(t.Context(), r.resource) != bridgev1.ResourceState_RESOURCE_STATE_READY {
		t.Error("it can be read")
	}
	if err := os.RemoveAll(r.dir); err != nil {
		t.Fatal(err)
	}
	if r.Look(t.Context(), r.resource) != bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE {
		t.Error("it is gone")
	}
	_, err := r.Do(t.Context(), r.resource, asking(second, nil), &kept{})
	if reason(err) != bridgev1.JobReason_JOB_REASON_UNREACHABLE || strings.Contains(err.Error(), filepath.Base(r.dir)) {
		t.Errorf("a folder that is gone: %v", err)
	}
	over, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := r.Do(over, r.resource, asking(second, nil), &kept{}); !errors.Is(err, context.Canceled) {
		t.Errorf("a job that is over: %v", err)
	}
}

func TestWhatTheOwnerMayChoose(t *testing.T) {
	r := watched(t, nil)
	r.put("a.csv", "a", 1)
	r.put("own/x", "", 1)
	disk := filepath.VolumeName(r.dir) + string(filepath.Separator)
	for name, it := range map[string]struct {
		values map[string]string
		words  string // "": it is allowed
	}{
		"as Windows copies a path":     {map[string]string{"folder": ` "` + r.dir + `" `}, ""},
		"kinds in any words":           {map[string]string{"kinds": "*.CSV; .txt pdf"}, ""},
		"nothing":                      {map[string]string{"folder": " "}, "whole path"},
		"half a path":                  {map[string]string{"folder": "Exports"}, "whole path"},
		"a disk":                       {map[string]string{"folder": disk}, "whole disk"},
		"a file":                       {map[string]string{"folder": filepath.Join(r.dir, "a.csv")}, "That is a file"},
		"nowhere":                      {map[string]string{"folder": filepath.Join(r.dir, "nowhere")}, "no such folder"},
		"the agent's own":              {map[string]string{"folder": filepath.Join(r.dir, "own", "x")}, "DCS Bridge's own"},
		"no kinds":                     {map[string]string{"kinds": " , "}, "Name the kinds"},
		"a pattern":                    {map[string]string{"kinds": "sales*.csv"}, "as files end"},
		"too many kinds":               {map[string]string{"kinds": many(maxKinds + 1)}, "50 at most"},
		"a password alone":             {map[string]string{"password": "x"}, "user name"},
		"a sign-in to its own machine": {map[string]string{"user": "me"}, "shared folder"},
	} {
		t.Run(name, func(t *testing.T) {
			values := map[string]string{"folder": r.dir, "kinds": "csv"}
			maps.Copy(values, it.values)
			_, err := r.Offer(values)
			var wrong *settings.Invalid
			if it.words == "" && err != nil || it.words != "" && (!errors.As(err, &wrong) || !strings.Contains(err.Error(), it.words)) {
				t.Errorf("%v", err)
			}
		})
	}
	if place := r.Place(r.resource); place != r.dir+" (csv, dbf, mdb, txt)" {
		t.Error(place)
	}
	whole := watched(t, map[string]string{"inside": "yes", "kinds": "*"})
	if place := whole.Place(whole.resource); place != whole.dir+", with the folders inside it (every kind)" {
		t.Error(place)
	}
	reports := Reports(r.vault, nil, r.log)
	if reports.Kind() != bridgev1.Adapter_ADAPTER_REPORT_SPOOL || !reports.Takes(asking(first, nil)) || reports.Takes(&bridgev1.Job{}) {
		t.Error("it takes a folder's jobs and no others")
	}
	for _, field := range reports.Form().Fields {
		if field.Name == "kinds" && field.Default != "txt, prn, lst, pdf" {
			t.Errorf("%v", field)
		}
	}
}

func many(n int) string {
	kinds := make([]string, n)
	for i := range kinds {
		kinds[i] = "k" + strings.Repeat("a", i/26%10) + string(rune('a'+i%26))
	}
	return strings.Join(kinds, " ")
}

func TestAFilesNameFitsTheProtocol(t *testing.T) {
	for name, want := range map[string]string{
		"बिक्री 2026.csv":                 "बिक्री 2026.csv",
		"a\\b\x01\xff.csv":                "a_b__.csv",
		strings.Repeat("ब", 300) + ".csv": strings.Repeat("ब", 251) + ".csv",
	} {
		got := named(name)
		if got != want {
			t.Errorf("%q became %q", name, got)
		}
		if err := protocol.Check(&bridgev1.FilePart{Name: got, ModifiedAt: timestamppb.New(day)}); err != nil {
			t.Error(err)
		}
	}
}

func TestAFolderNoLongerOfferedIsForgotten(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		vault := memory{"settings": nil, ledgerPrefix + first: nil, ledgerPrefix + second: nil}
		ctx, cancel := context.WithCancel(t.Context())
		owner, err := settings.Open(memory{})
		if err != nil {
			t.Fatal(err)
		}
		if err := owner.Change(func(v *settings.Values) error {
			v.Resources = []settings.Resource{{ID: first, Adapter: bridgev1.Adapter_ADAPTER_FILES, Label: "Exports"}}
			return nil
		}); err != nil {
			t.Fatal(err)
		}
		go Forget(ctx, vault, owner, jsonlog.New(io.Discard, "test", slog.LevelInfo))
		synctest.Wait()
		if _, there := vault[ledgerPrefix+first]; !there || len(vault) != 2 {
			t.Errorf("%v", vault)
		}
		if err := owner.Change(func(v *settings.Values) error { v.Resources = nil; return nil }); err != nil {
			t.Fatal(err)
		}
		synctest.Wait()
		if _, there := vault["settings"]; !there || len(vault) != 1 {
			t.Errorf("%v", vault)
		}
		cancel()
		synctest.Wait()
	})
}
