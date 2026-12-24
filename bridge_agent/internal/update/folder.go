package update

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"time"

	"google.golang.org/protobuf/proto"

	"dcs-pis.app/bridge/agent/internal/vault"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	folderName = "update"
	stateFile  = "state.json"
	offerFile  = "release" // the offer as DCS sent it, with its signature
	partial    = ".download-*"
	mostKept   = 20 // refused releases remembered
)

// ErrHash is a file that is not the one the manifest names.
var ErrHash = errors.New("the file is not the release's")

// State is what the keeper remembers. It alone writes it; the agent it started reads it.
type State struct {
	// Runs is the release that runs, and Before what ran before it, to go back to. "": the installed program.
	Runs   string `json:"runs,omitempty"`
	Before string `json:"before,omitempty"`
	// Trial is there until Runs has connected for the first time.
	Trial *Trial `json:"trial,omitempty"`
	// Back is the release that did not connect in time. Whether that was its own fault is known once the one before it
	// has connected.
	Back *Trial `json:"back,omitempty"`
	// Refused are the releases that do not work on this machine. They are not tried again.
	Refused []string `json:"refused,omitempty"`
}

// Trial is a release that has yet to connect.
type Trial struct {
	Version string        `json:"version"`
	Within  time.Duration `json:"within"`
	Starts  int           `json:"starts,omitempty"`
}

// refuse remembers a release that does not work here.
func (s *State) refuse(version string) {
	if !slices.Contains(s.Refused, version) {
		s.Refused = append(s.Refused, version)
	}
	s.Refused = s.Refused[max(0, len(s.Refused)-mostKept):]
}

// Tried says whether a release was tried here and did not work.
func (s *State) Tried(version string) bool {
	return slices.Contains(s.Refused, version) || s.Back != nil && s.Back.Version == version
}

// Folder holds the keeper's state and the releases on this machine.
type Folder struct {
	dir   string
	trust Trust
	host  *bridgev1.Host
}

// OpenFolder opens the folder in the agent's own, and makes it the first time.
func OpenFolder(dataDir string, trust Trust, host *bridgev1.Host) (*Folder, error) {
	dir := filepath.Join(dataDir, folderName)
	if err := vault.Folder(dir); err != nil {
		return nil, err
	}
	return &Folder{dir: dir, trust: trust, host: host}, nil
}

// State is the keeper's. One that cannot be read is as good as none: the installed program runs.
func (f *Folder) State() State {
	state := State{}
	text, err := os.ReadFile(filepath.Join(f.dir, stateFile))
	if err != nil || json.Unmarshal(text, &state) != nil {
		return State{}
	}
	return state
}

func (f *Folder) keep(state State) error {
	text, err := json.Marshal(state)
	if err != nil {
		return err
	}
	return vault.Replace(filepath.Join(f.dir, stateFile), text)
}

// versions are what the contract takes for one: a folder's name is made of it.
var versions = regexp.MustCompile(`^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(-[0-9A-Za-z.]{1,32})?$`)

// Program is the program of a release that is on this machine, once its signature and its hash are found good.
func (f *Folder) Program(version string) (string, error) {
	if !versions.MatchString(version) {
		return "", errors.New("not a version")
	}
	text, err := os.ReadFile(filepath.Join(f.dir, version, offerFile)) //nolint:gosec // a version, as checked above
	if err != nil {
		return "", err
	}
	offer := &bridgev1.UpdateOffer{}
	if err := proto.Unmarshal(text, offer); err != nil {
		return "", errors.New("the release's offer cannot be read")
	}
	manifest, err := f.trust.Open(offer)
	if err != nil {
		return "", err
	}
	if manifest.GetVersion() != version {
		return "", errors.New("another release is in its folder")
	}
	for _, file := range manifest.GetFiles() {
		if file.GetOs() == f.host.GetOs() && file.GetArchitecture() == f.host.GetArchitecture() {
			path := filepath.Join(f.dir, version, programFile)
			return path, check(path, file)
		}
	}
	return "", errors.New("the release has no file for this machine")
}

func check(path string, want *bridgev1.ReleaseFile) error {
	file, err := os.Open(path) //nolint:gosec // in the agent's own folder
	if err != nil {
		return err
	}
	defer file.Close() //nolint:errcheck // read only
	return same(io.Discard, file, want)
}

// same copies from into to, and says whether it was the manifest's file.
func same(to io.Writer, from io.Reader, want *bridgev1.ReleaseFile) error {
	sum := sha256.New()
	most := int64(want.GetSizeBytes()) + 1 //nolint:gosec // the contract allows 512 MiB
	got, err := io.Copy(io.MultiWriter(to, sum), io.LimitReader(from, most))
	if err != nil {
		return err
	}
	if got != most-1 || !bytes.Equal(sum.Sum(nil), want.GetSha256()) {
		return fmt.Errorf("%w: %d bytes, SHA-256 %s", ErrHash, got, hex.EncodeToString(sum.Sum(nil)))
	}
	return nil
}

// Save keeps a release: its offer, and its program from body. A program that is not the manifest's is not kept.
func (f *Folder) Save(offer *bridgev1.UpdateOffer, version string, want *bridgev1.ReleaseFile, body io.Reader) error {
	if err := f.tidy(version); err != nil {
		return err
	}
	file, err := os.CreateTemp(f.dir, partial)
	if err != nil {
		return err
	}
	defer os.Remove(file.Name()) //nolint:errcheck // gone once it is renamed
	err = same(file, body, want)
	if err == nil {
		err = file.Sync()
	}
	if err = errors.Join(err, file.Close()); err != nil {
		return err
	}
	text, err := proto.Marshal(offer)
	if err != nil {
		return err
	}
	dir, now := filepath.Join(f.dir, version), time.Now()
	return errors.Join(
		os.Chmod(file.Name(), 0o700), //nolint:gosec // a program, for its own account
		os.MkdirAll(dir, 0o700),
		os.Rename(file.Name(), filepath.Join(dir, programFile)),
		vault.Replace(filepath.Join(dir, offerFile), text),
		os.Chtimes(filepath.Join(dir, offerFile), now, now), // what since reads
	)
}

// tidy deletes the releases that neither run nor ran before, and downloads that were cut off.
func (f *Folder) tidy(but string) error {
	found, err := os.ReadDir(f.dir)
	if err != nil {
		return err
	}
	state := f.State()
	for _, one := range found {
		name := one.Name()
		cut, _ := filepath.Match(partial, name)
		if cut || one.IsDir() && versions.MatchString(name) && name != state.Runs && name != state.Before && name != but {
			err = errors.Join(err, os.RemoveAll(filepath.Join(f.dir, name)))
		}
	}
	return err
}

// since is when a release came onto this machine.
func (f *Folder) since(version string) time.Time {
	about, err := os.Stat(filepath.Join(f.dir, version, offerFile))
	if err != nil {
		return time.Now()
	}
	return about.ModTime()
}
