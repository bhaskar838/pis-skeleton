package settings_test

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/vault"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

func opened(t *testing.T, dir string) *settings.Settings {
	t.Helper()
	files, err := vault.Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	s, err := settings.Open(files)
	if err != nil {
		t.Fatal(err)
	}
	return s
}

func tally(label string) settings.Resource {
	return settings.Resource{
		Adapter: bridgev1.Adapter_ADAPTER_TALLY, Label: label, Reach: json.RawMessage(`{"address":"127.0.0.1:9000"}`),
	}
}

func TestTheOwnersDecisionsAreKept(t *testing.T) {
	dir := t.TempDir()
	s := opened(t, dir)
	before, changed := s.Now()
	if len(before.Resources) != 0 || before.Paused {
		t.Fatalf("%+v", before)
	}
	if err := s.For("org-a"); err != nil {
		t.Fatal(err)
	}
	id, err := s.Allow(tally("Tally on this PC"))
	if err != nil {
		t.Fatal(err)
	}
	select {
	case <-changed:
	default:
		t.Error("nobody was told")
	}
	values, _ := opened(t, dir).Now()
	if found, ok := values.Find(id); !ok || found.Label != "Tally on this PC" || !strings.Contains(string(found.Reach), "9000") {
		t.Errorf("%+v", values)
	}
	if _, ok := values.Find("b6b0a4f2-0d1c-4f52-9a8f-3f6e2a1c9d10"); ok {
		t.Error("found what is not offered")
	}
}

func TestAnotherOrganisationIsOfferedNothing(t *testing.T) {
	s := opened(t, t.TempDir())
	if err := s.For("org-a"); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Allow(tally("Books")); err != nil {
		t.Fatal(err)
	}
	for _, c := range []struct {
		organisation string
		want         int
	}{{"org-a", 1}, {"org-b", 0}, {"org-a", 0}} {
		if err := s.For(c.organisation); err != nil {
			t.Fatal(err)
		}
		if values, _ := s.Now(); len(values.Resources) != c.want {
			t.Errorf("%s: %d resources", c.organisation, len(values.Resources))
		}
	}
}

func TestAChangeThatIsWrongChangesNothing(t *testing.T) {
	s := opened(t, t.TempDir())
	id, err := s.Allow(tally("Books"))
	if err != nil {
		t.Fatal(err)
	}
	wrong := errors.New("wrong")
	for name, change := range map[string]func(*settings.Values) error{
		"its own error":   func(*settings.Values) error { return wrong },
		"no name":         func(v *settings.Values) error { v.Resources[0].Label = " "; return nil },
		"a long name":     func(v *settings.Values) error { v.Resources[0].Label = strings.Repeat("ж", 101); return nil },
		"no adapter":      func(v *settings.Values) error { v.Resources[0].Adapter = 0; return nil },
		"no such adapter": func(v *settings.Values) error { v.Resources[0].Adapter = 99; return nil },
		"an engine": func(v *settings.Values) error {
			v.Resources[0].Engine = bridgev1.DatabaseEngine_DATABASE_ENGINE_MYSQL
			return nil
		},
		"the same ID twice": func(v *settings.Values) error { v.Resources = append(v.Resources, v.Resources[0]); return nil },
		"too many": func(v *settings.Values) error {
			for len(v.Resources) < 201 {
				v.Resources = append(v.Resources, v.Resources[0])
			}
			return nil
		},
	} {
		if err := s.Change(change); err == nil {
			t.Errorf("%s was kept", name)
		}
	}
	values, _ := s.Now()
	if found, ok := values.Find(id); !ok || found.Label != "Books" || len(values.Resources) != 1 {
		t.Errorf("%+v", values)
	}
}
