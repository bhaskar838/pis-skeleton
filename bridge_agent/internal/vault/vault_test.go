package vault

import (
	"bytes"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"testing"
	"time"
)

func open(t *testing.T, dir string) *Vault {
	t.Helper()
	v, err := Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	return v
}

func TestWhatIsSealedOpensAgain(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "vault")
	secret := []byte("the owner's password")
	if err := open(t, dir).Write("settings", secret); err != nil {
		t.Fatal(err)
	}
	again := open(t, dir)
	if got, err := again.Read("settings"); err != nil || !bytes.Equal(got, secret) {
		t.Fatalf("%q, %v", got, err)
	}
	files, err := os.ReadDir(dir)
	if err != nil || len(files) != 2 {
		t.Fatalf("%v, %v", files, err) // the key and the file, nothing half written
	}
	for _, file := range files {
		data, err := os.ReadFile(filepath.Join(dir, file.Name()))
		if err != nil || bytes.Contains(data, secret) {
			t.Errorf("%s: %v", file.Name(), err)
		}
	}
	if err := errors.Join(again.Remove("settings"), again.Remove("settings")); err != nil {
		t.Error(err)
	}
	if _, err := again.Read("settings"); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("removed: %v", err)
	}
}

func TestASealedFileIsItsNamesAndWhole(t *testing.T) {
	dir := t.TempDir()
	v := open(t, dir)
	if err := v.Write("settings", []byte("a")); err != nil {
		t.Fatal(err)
	}
	sealed, err := os.ReadFile(v.path("settings"))
	if err != nil {
		t.Fatal(err)
	}
	changed := bytes.Clone(sealed)
	changed[len(changed)-1] ^= 1
	for name, data := range map[string][]byte{"identity": sealed, "changed": changed, "cut": sealed[:8], "empty": nil} {
		if err := os.WriteFile(v.path(name), data, 0o600); err != nil {
			t.Fatal(err)
		}
		if _, err := v.Read(name); !errors.Is(err, errDamaged) {
			t.Errorf("%s: %v", name, err)
		}
	}
}

func TestSealedFilesAreFoundByName(t *testing.T) {
	dir := t.TempDir()
	v := open(t, dir)
	for _, name := range []string{"folder-a", "folder-b", "settings"} {
		if err := v.Write(name, []byte("x")); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(dir, "folder-c.tmp"), nil, 0o600); err != nil { // half written
		t.Fatal(err)
	}
	if names, err := v.Names("folder-"); err != nil || !slices.Equal(names, []string{"folder-a", "folder-b"}) {
		t.Errorf("%v, %v", names, err)
	}
	if names, err := v.Names("spool-"); err != nil || len(names) != 0 {
		t.Errorf("%v, %v", names, err)
	}
}

func TestDerivedKeysDifferByPurposeAndVault(t *testing.T) {
	dir := t.TempDir()
	key := func(v *Vault, purpose string) string {
		derived, err := v.Derive(purpose)
		if err != nil || len(derived) != keySize {
			t.Fatalf("%d bytes, %v", len(derived), err)
		}
		return string(derived)
	}
	one, other := open(t, dir), open(t, t.TempDir())
	if key(one, "spool") != key(open(t, dir), "spool") {
		t.Error("a vault's key changed")
	}
	if key(one, "spool") == key(one, "page") || key(one, "spool") == key(other, "spool") {
		t.Error("two purposes or vaults share a key")
	}
}

func TestAKeyThatIsNotOursIsSetAside(t *testing.T) {
	dir := t.TempDir()
	v := open(t, dir)
	if err := v.Write("identity", []byte("a")); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, keyFile), []byte("copied from another machine"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := Open(dir); !errors.Is(err, ErrNotOurs) {
		t.Fatalf("%v", err)
	}
	aside, err := SetAside(dir, time.Now())
	if err != nil {
		t.Fatal(err)
	}
	if _, err := open(t, dir).Read("identity"); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("a new vault: %v", err)
	}
	if kept, err := os.ReadDir(aside); err != nil || len(kept) != 2 {
		t.Errorf("%v, %v", kept, err)
	}
}

func TestAKeyOthersCanReadIsRefused(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Windows has access lists, and DPAPI")
	}
	dir := t.TempDir()
	open(t, dir)
	if err := os.Chmod(filepath.Join(dir, keyFile), 0o640); err != nil { //nolint:gosec // on purpose
		t.Fatal(err)
	}
	if _, err := Open(dir); err == nil {
		t.Error("opened")
	}
}
