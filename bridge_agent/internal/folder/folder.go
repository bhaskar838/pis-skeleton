// Package folder reads the files of a folder its owner chose (ADR-0168): the exports people keep there, or what software
// that has no other way out prints into it.
//
// Nothing in the folder is changed, moved or kept open for longer than it is read. A file is sent when it holds still,
// once, and again when its bytes change. DCS never learns where the folder is: a file goes by its own name alone.
package folder

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"time"

	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	// still is how long a file must not change before it is sent: a program may be writing it.
	still = 20 * time.Second
	// maxKinds and maxLooked keep a mistake (a whole server's share) from becoming a day's work.
	maxKinds  = 50
	maxLooked = 200_000
	maxDepth  = 10
	every     = "*" // of the kinds: any file
)

// Vault keeps what the adapter remembers of each folder.
type Vault interface {
	Read(name string) ([]byte, error)
	Write(name string, data []byte) error
	Remove(name string) error
	Names(prefix string) ([]string, error)
}

// Folder is the adapter for one of the two kinds of folder.
type Folder struct {
	kind  bridgev1.Adapter
	form  work.Form
	vault Vault
	own   []string // the agent's own folders, which are never read
	log   *slog.Logger
	still time.Duration
}

// Files is the adapter for a folder of exports. own are the agent's folders.
func Files(vault Vault, own []string, log *slog.Logger) *Folder {
	return &Folder{
		kind: bridgev1.Adapter_ADAPTER_FILES, vault: vault, own: own, log: log, still: still,
		form: work.Form{
			Title: "A folder with files",
			Help: "For software that saves its exports in a folder, or keeps its own data files there (FoxPro, Access, SQLite). DCS " +
				"gets each new or changed file of the kinds you name, by its own name. It never changes, moves or deletes one.",
			Fields: fields("csv, tsv, txt, xls, xlsx, xlsm, xlsb, ods, xml, json, dbf, mdb, accdb, db, sqlite, sqlite3, pdf, zip"),
		},
	}
}

// Reports is the adapter for a folder of printed reports.
func Reports(vault Vault, own []string, log *slog.Logger) *Folder {
	return &Folder{
		kind: bridgev1.Adapter_ADAPTER_REPORT_SPOOL, vault: vault, own: own, log: log, still: still,
		form: work.Form{
			Title: "A folder with printed reports",
			Help: "For older software that can only print. Have it print its reports to a file in one folder, as text or as a " +
				"PDF, and choose that folder here. DCS gets each new report. It never changes, moves or deletes one.",
			Fields: fields("txt, prn, lst, pdf"),
		},
	}
}

func fields(kinds string) []work.Field {
	return append([]work.Field{
		{Name: "folder", Title: folderTitle},
		{Name: "inside", Title: "The folders inside it", Default: "no", Choices: []work.Choice{
			{Value: "no", Title: "Leave them out"}, {Value: "yes", Title: "Read them too"},
		}},
		{Name: "kinds", Title: "Kinds of file (* for every kind)", Default: kinds},
	}, signIn...)
}

// Kind is Adapter's.
func (f *Folder) Kind() bridgev1.Adapter { return f.kind }

// Takes is Adapter's.
func (*Folder) Takes(job *bridgev1.Job) bool { return job.GetCollectFiles() != nil }

// Form is Adapter's.
func (f *Folder) Form() work.Form { return f.form }

// reach is where a folder is, and what of it is read.
type reach struct {
	Folder string   `json:"folder"`
	Inside bool     `json:"inside,omitempty"` // the folders inside it too
	Kinds  []string `json:"kinds,omitempty"`  // as files end, without the dot; none: every kind
	// To sign in to a share with (Windows).
	User     string `json:"user,omitempty"`
	Password string `json:"password,omitempty"`
}

func reachOf(resource settings.Resource) (at reach, err error) {
	err = json.Unmarshal(resource.Reach, &at)
	return at, err
}

var kindName = regexp.MustCompile(`^[a-z0-9_-]{1,12}$`)

// Offer is Adapter's.
func (f *Folder) Offer(values map[string]string) (settings.Resource, error) {
	at := reach{Inside: values["inside"] == "yes", User: strings.TrimSpace(values["user"]), Password: values["password"]}
	var err error
	if at.Folder, err = f.chosen(values["folder"]); err != nil {
		return settings.Resource{}, err
	}
	if at.Kinds, err = kindsOf(values["kinds"]); err != nil {
		return settings.Resource{}, err
	}
	if at.User == "" && at.Password != "" {
		return settings.Resource{}, settings.Wrong("Give the user name that goes with the password, or neither.")
	}
	if at.User != "" && shareOf(at.Folder) == "" {
		return settings.Resource{}, settings.Wrong(`A sign-in is for a shared folder of another computer, such as \\server\share.`)
	}
	where, err := json.Marshal(at) //nolint:gosec // its password too: the vault seals it
	return settings.Resource{Adapter: f.kind, Reach: where}, err
}

// chosen is the folder the owner typed, whole and as the system writes it.
func (f *Folder) chosen(typed string) (string, error) {
	typed = strings.Trim(strings.TrimSpace(typed), `"`) // Windows' "Copy as path" puts it in quotes
	if typed == "" || !filepath.IsAbs(typed) || strings.ContainsRune(typed, 0) {
		return "", settings.Wrong("Give the folder's whole path, such as %s.", example)
	}
	dir := filepath.Clean(typed)
	share := shareOf(dir)
	if share == "" && dir == filepath.VolumeName(dir)+string(filepath.Separator) {
		return "", settings.Wrong("That is a whole disk. Choose the one folder DCS should read.")
	}
	if f.mine(dir) {
		return "", settings.Wrong("That folder is DCS Bridge's own.")
	}
	if share != "" { // it may be far away: the list says how it stands
		return dir, nil
	}
	is, err := os.Stat(dir) //nolint:gosec // the owner's choice, on their own page
	switch {
	case errors.Is(err, fs.ErrPermission): // it can still be allowed: the list says so
	case err != nil:
		return "", settings.Wrong("%s", notThere)
	case !is.IsDir():
		return "", settings.Wrong("That is a file. Choose the folder it is in.")
	}
	return dir, nil
}

// mine says whether a folder is the agent's own, or in it.
func (f *Folder) mine(dir string) bool {
	return slices.ContainsFunc(f.own, func(own string) bool {
		inside, err := filepath.Rel(own, dir)
		return err == nil && (inside == "." || filepath.IsLocal(inside))
	})
}

func kindsOf(typed string) ([]string, error) {
	words := strings.FieldsFunc(strings.ToLower(typed), func(r rune) bool { return strings.ContainsRune(", ;\t\r\n", r) })
	var kinds []string
	for _, word := range words {
		if word == every || word == "*.*" {
			return nil, nil
		}
		word = strings.TrimPrefix(strings.TrimPrefix(word, "*"), ".")
		if !kindName.MatchString(word) {
			return nil, settings.Wrong("Name the kinds as files end, such as: csv, xlsx, pdf. A * alone means every kind.")
		}
		if !slices.Contains(kinds, word) {
			kinds = append(kinds, word)
		}
	}
	if len(kinds) == 0 || len(kinds) > maxKinds {
		return nil, settings.Wrong("Name the kinds of file DCS may read, %d at most, or * for every kind.", maxKinds)
	}
	return kinds, nil
}

// Place is Adapter's.
func (*Folder) Place(resource settings.Resource) string {
	at, err := reachOf(resource)
	if err != nil {
		return ""
	}
	kinds, inside := strings.Join(at.Kinds, ", "), ""
	if len(at.Kinds) == 0 {
		kinds = "every kind"
	}
	if at.Inside {
		inside = ", with the folders inside it"
	}
	return at.Folder + inside + " (" + kinds + ")"
}

// Look is Adapter's. A share on a computer that is off keeps its caller waiting for longer than anyone waits for it.
func (f *Folder) Look(ctx context.Context, resource settings.Resource) bridgev1.ResourceState {
	at, err := reachOf(resource)
	if err != nil {
		return bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE
	}
	root, err := open(ctx, at)
	if err != nil {
		if whyClosed(err) == bridgev1.JobReason_JOB_REASON_UNAUTHORIZED {
			return bridgev1.ResourceState_RESOURCE_STATE_UNAUTHORIZED
		}
		return bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE
	}
	defer root.Close() //nolint:errcheck // only looked at
	return bridgev1.ResourceState_RESOURCE_STATE_READY
}

type opened struct {
	root *os.Root
	err  error
}

// open opens the folder, for as long as ctx lasts, and reads its first name: some folders can be opened and not read.
func open(ctx context.Context, at reach) (*os.Root, error) {
	answer := make(chan opened)
	go func() {
		root, err := begin(at)
		select {
		case answer <- opened{root, err}:
		case <-ctx.Done():
			if err == nil {
				_ = root.Close() // too late
			}
		}
	}()
	select {
	case is := <-answer:
		return is.root, is.err
	case <-ctx.Done():
		return nil, context.Cause(ctx)
	}
}

func begin(at reach) (*os.Root, error) {
	if share := shareOf(at.Folder); share != "" && at.User != "" {
		if err := connect(share, at.User, at.Password); err != nil {
			return nil, err
		}
	}
	root, err := os.OpenRoot(at.Folder)
	if err != nil {
		return nil, err
	}
	names, err := root.Open(".")
	if err == nil {
		_, err = names.Readdirnames(1)
		_ = names.Close() //nolint:errcheck // only read
	}
	if err != nil && !errors.Is(err, io.EOF) { // which an empty folder says
		return nil, errors.Join(err, root.Close())
	}
	return root, nil
}

// whyClosed is why a folder could not be opened.
func whyClosed(err error) bridgev1.JobReason {
	if errors.Is(err, fs.ErrPermission) || refused(err) {
		return bridgev1.JobReason_JOB_REASON_UNAUTHORIZED
	}
	return bridgev1.JobReason_JOB_REASON_UNREACHABLE
}

// Forget has the vault lose what was remembered of folders their owner no longer offers, until ctx ends: it holds the
// names of their files.
func Forget(ctx context.Context, vault Vault, owner *settings.Settings, log *slog.Logger) {
	for {
		values, changed := owner.Now()
		names, err := vault.Names(ledgerPrefix)
		for _, name := range names {
			if _, offered := values.Find(strings.TrimPrefix(name, ledgerPrefix)); !offered {
				err = errors.Join(err, vault.Remove(name))
			}
		}
		if err != nil {
			log.WarnContext(ctx, "what was remembered of a folder was not deleted", slog.Any("error", err))
		}
		select {
		case <-changed:
		case <-ctx.Done():
			return
		}
	}
}
