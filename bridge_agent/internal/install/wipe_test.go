package install

import (
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"testing"
)

func put(t *testing.T, dir string, names ...string) {
	t.Helper()
	for _, name := range names {
		path := filepath.Join(dir, filepath.FromSlash(name))
		if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
}

func left(t *testing.T, dir string) []string {
	t.Helper()
	var found []string
	err := filepath.WalkDir(dir, func(path string, one fs.DirEntry, err error) error {
		if err == nil && !one.IsDir() {
			name, _ := filepath.Rel(dir, path)
			found = append(found, filepath.ToSlash(name))
		}
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	return found
}

func TestARemovedAgentLeavesNothing(t *testing.T) {
	home := t.TempDir()
	data, logs := filepath.Join(home, "data"), filepath.Join(home, "logs")
	put(t, data, "vault.key", "identity.sealed", "settings.sealed", "policy.sealed", "spool.db", "spool.db-wal", "spool.db-shm",
		"page.key", "pairing-code", "update/state.json", "update/1.2.0/dcs-bridge", "helper/dcs-bridge-odbc32-1a2b.exe",
		".next-123", "helper/.next-456",
		"unreadable-20261224-101500/vault.key", "unreadable-20261224-101500/settings.sealed")
	put(t, logs, "bridge.log", "bridge.1.log", "bridge.2.log", "service.log")
	put(t, home, LinkFile, "agent.json")
	if err := Wipe(home, data, logs); err != nil {
		t.Fatal(err)
	}
	if found := left(t, home); !slices.Equal(found, []string{"agent.json"}) { // the administrator's own
		t.Error(found)
	}
	for _, dir := range []string{data, logs} {
		if _, err := os.Stat(dir); err == nil {
			t.Errorf("%s is still there", dir)
		}
	}
	if err := Wipe(home, data, logs); err != nil { // again: an installer may be asked twice
		t.Error(err)
	}
}

func TestWhatIsNotTheAgentsStays(t *testing.T) {
	home := t.TempDir()
	shared := filepath.Join(home, "shared")
	put(t, shared, "vault.key", "Books 2025.xlsx", "exports/a.csv", "sealed.txt", "bridge.log", "helper/notes.txt")
	if err := Wipe(home, shared, shared); err != nil {
		t.Fatal(err)
	}
	if found := left(t, shared); !slices.Equal(found, []string{"Books 2025.xlsx", "exports/a.csv", "helper/notes.txt", "sealed.txt"}) {
		t.Error(found)
	}
}
