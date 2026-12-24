// Package settings is what the owner decides on the agent's local page: what DCS may read from this machine, how the
// machine reaches the internet, and whether the agent works at all. It is sealed in the vault and never sent to DCS: the
// inventory names each resource by its label alone (ADR-0157).
package settings

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"slices"
	"strings"
	"sync"
	"unicode/utf8"

	"github.com/google/uuid"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	file         = "settings"
	maxResources = 200 // Inventory.resources
	maxLabel     = 100 // Resource.label
)

// Resource is something on or near this machine that the owner lets DCS read.
type Resource struct {
	ID      string           `json:"id"`
	Adapter bridgev1.Adapter `json:"adapter"`
	Label   string           `json:"label"`
	// A database's engine.
	Engine bridgev1.DatabaseEngine `json:"engine,omitempty"`
	// What the adapter needs to reach it, passwords included: the adapter reads it.
	Reach json.RawMessage `json:"reach"`
}

// Values are the owner's decisions.
type Values struct {
	// Of the organisation the resources were allowed for: another one, paired later, starts with none.
	Organisation string     `json:"organisation"`
	Resources    []Resource `json:"resources"`
	// How to get out: "" as the machine does, "direct", or a proxy's address.
	Proxy  string `json:"proxy"`
	Paused bool   `json:"paused"`
}

// Invalid is something the owner typed that cannot be, in words for them.
type Invalid struct{ words string }

func (e *Invalid) Error() string { return e.words }

// Wrong is an *Invalid.
func Wrong(format string, about ...any) error { return &Invalid{fmt.Sprintf(format, about...)} }

// Files is the vault, for the settings.
type Files interface {
	Read(name string) ([]byte, error)
	Write(name string, data []byte) error
}

// Settings are the values, and whoever waits for their next change.
type Settings struct {
	files Files

	mu      sync.Mutex
	values  Values
	changed chan struct{}
}

// Open reads the settings, or begins with none.
func Open(files Files) (*Settings, error) {
	s := &Settings{files: files, changed: make(chan struct{})}
	text, err := files.Read(file)
	if errors.Is(err, fs.ErrNotExist) {
		return s, nil
	} else if err != nil {
		return nil, err
	}
	if err := json.Unmarshal(text, &s.values); err != nil {
		return nil, fmt.Errorf("the settings cannot be read: %w", err)
	}
	return s, nil
}

// Now is the current values, and a channel that closes when they next change.
func (s *Settings) Now() (Values, <-chan struct{}) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.values.clone(), s.changed
}

func (v Values) clone() Values {
	v.Resources = slices.Clone(v.Resources)
	return v
}

// Change makes one change and keeps it, or changes nothing.
func (s *Settings) Change(change func(*Values) error) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	next := s.values.clone()
	if err := change(&next); err != nil {
		return err
	}
	if err := next.check(); err != nil {
		return err
	}
	text, err := json.Marshal(next)
	if err != nil {
		return err
	}
	if err := s.files.Write(file, text); err != nil {
		return err
	}
	s.values = next
	close(s.changed)
	s.changed = make(chan struct{})
	return nil
}

// For keeps the resources for organisation only: a machine paired with another one offers it nothing until the owner
// allows it.
func (s *Settings) For(organisation string) error {
	return s.Change(func(v *Values) error {
		if v.Organisation != organisation {
			v.Organisation, v.Resources = organisation, nil
		}
		return nil
	})
}

// Allow offers a new resource and gives its ID, which is never used for another.
func (s *Settings) Allow(resource Resource) (string, error) {
	resource.ID = uuid.NewString()
	return resource.ID, s.Change(func(v *Values) error {
		v.Resources = append(v.Resources, resource)
		return nil
	})
}

// Find is the resource with that ID, if the owner offers it now.
func (v Values) Find(id string) (Resource, bool) {
	i := slices.IndexFunc(v.Resources, func(r Resource) bool { return r.ID == id })
	if i < 0 {
		return Resource{}, false
	}
	return v.Resources[i], true
}

func (v Values) check() error {
	if len(v.Resources) > maxResources {
		return Wrong("DCS Bridge reads from at most %d places.", maxResources)
	}
	seen := map[string]bool{}
	for _, r := range v.Resources {
		label := strings.TrimSpace(r.Label)
		database := r.Adapter == bridgev1.Adapter_ADAPTER_SQL
		switch {
		case seen[r.ID] || uuid.Validate(r.ID) != nil:
			return errors.New("a resource has an ID of its own")
		case label == "" || label != r.Label || utf8.RuneCountInString(label) > maxLabel || !utf8.ValidString(label):
			return Wrong("Give it a name of at most %d characters.", maxLabel)
		case bridgev1.Adapter_name[int32(r.Adapter)] == "" || r.Adapter == bridgev1.Adapter_ADAPTER_UNSPECIFIED:
			return errors.New("a resource has an adapter")
		case database != (r.Engine != bridgev1.DatabaseEngine_DATABASE_ENGINE_UNSPECIFIED):
			return errors.New("a database names its engine, and nothing else does")
		}
		seen[r.ID] = true
	}
	return nil
}
