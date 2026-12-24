package vault

import (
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
