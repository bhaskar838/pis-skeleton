package vault

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"golang.org/x/sys/windows"
)

func access(t *testing.T, path string) string {
	t.Helper()
	has, err := windows.GetNamedSecurityInfo(path, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		t.Fatal(err)
	}
	return has.String()
}

func TestTheFolderIsNobodyElses(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "data")
	if err := open(t, dir).Write("settings", []byte("a")); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{dir, filepath.Join(dir, keyFile), filepath.Join(dir, "settings"+extension)} {
		list := access(t, path)
		// everyone, signed-in users, users
		if strings.Contains(list, ";;;WD)") || strings.Contains(list, ";;;AU)") || strings.Contains(list, ";;;BU)") ||
			strings.Count(list, "(A;") != 3 {
			t.Errorf("%s: %s", path, list)
		}
	}
	if list := access(t, dir); !strings.HasPrefix(list, "D:P") {
		t.Errorf("it inherits: %s", list)
	}
}

func TestAKeyThatIsDamagedIsNotOurs(t *testing.T) {
	dir := t.TempDir()
	open(t, dir)
	path := filepath.Join(dir, keyFile)
	kept, err := os.ReadFile(path) //nolint:gosec // the test's own folder
	if err != nil {
		t.Fatal(err)
	}
	flipped := append([]byte(nil), kept...)
	flipped[len(flipped)-1] ^= 1
	for name, now := range map[string][]byte{
		"empty": {}, "its first bytes": kept[:8], "half of it": kept[:len(kept)/2], "one bit": flipped,
		"no key at all": make([]byte, len(kept)),
	} {
		if err := os.WriteFile(path, now, 0o600); err != nil {
			t.Fatal(err)
		}
		if _, err := Open(dir); !errors.Is(err, ErrNotOurs) {
			t.Errorf("%s: %v", name, err)
		}
	}
	if err := os.WriteFile(path, kept, 0o600); err != nil {
		t.Fatal(err)
	}
	open(t, dir)
}
