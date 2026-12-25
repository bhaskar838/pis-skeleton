package odbc

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func TestTheDataSourcesOfAnOdbcIni(t *testing.T) {
	const list = "\ufeff; what software and people write\n[ODBC Data Sources]\nShop = PostgreSQL\n\n" +
		"[Shop]\n  Driver = PostgreSQL Unicode  \nServername = accounts-pc\nPassword = secret\n" +
		"# a driver by where it is\n[ accounts 2024 ]\ndriver=/usr/lib64/libfbodbc.so\nDriver64=another\n" +
		"[लेखा]\nDRIVER=/opt/old/drv.so\n[Nothing said]\nDescription=no driver\n[a;b]\nDriver=x\n[a}b]\nDriver=x\n[]\nDriver=x\n" +
		"[ODBC]\nDriver=x\n[Never closed\nDriver=y\n"
	found, err := listedIn(strings.NewReader(list))
	want := []Installation{
		{"accounts 2024", "libfbodbc", 64}, {"Never closed", "y", 64}, {"Shop", "PostgreSQL Unicode", 64}, {"लेखा", "drv", 64},
	}
	if err != nil || !slices.Equal(found, want) {
		t.Errorf("%v, %v", found, err)
	}
}

func TestWhereTheListIs(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("ODBCSYSINI", dir)
	if found, err := Installed(); err != nil || found != nil {
		t.Errorf("%v, %v", found, err)
	}
	if err := os.WriteFile(filepath.Join(dir, "odbc.ini"), []byte("[Shop]\nDriver=SQLite3\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if found, err := Installed(); err != nil || len(found) != 1 || found[0].Name != "Shop" {
		t.Errorf("%v, %v", found, err)
	}
	if err := os.WriteFile(filepath.Join(dir, "odbc.ini"), []byte(strings.Repeat("x", maxList)), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := Installed(); err == nil {
		t.Error("a line without an end is no list")
	}
}
