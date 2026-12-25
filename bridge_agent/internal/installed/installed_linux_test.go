//go:build installed

package installed

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"

	_ "modernc.org/sqlite" // makes the file a driver reads

	"dcs-pis.app/bridge/agent/internal/config"
)

var kind = map[string]string{"amd64": "x64", "arm64": "arm64"}[runtime.GOARCH] + ".deb"

func administrators(*testing.T, string) {} // the test is root's, and so is what it writes

func install(t *testing.T, version string) {
	t.Helper()
	said := run(t, "dpkg", "--install", installer(t, version))
	if version != first {
		return
	}
	if !strings.Contains(said, "sudo dcs-bridge pair") {
		t.Errorf("nobody is told what comes next: %s", said)
	}
	if said := run(t, "dcs-bridge", "pair", code); said != "paired with Shop\n" {
		t.Errorf("%q", said)
	}
}

func remove(t *testing.T) { t.Helper(); run(t, "dpkg", "--remove", "dcs-bridge") }

func look(t *testing.T, given config.Config) {
	t.Helper()
	if said := run(t, "systemctl", "is-active", "dcs-bridge"); said != "active\n" {
		t.Error(said)
	}
	if said := run(t, "systemctl", "is-enabled", "dcs-bridge"); said != "enabled\n" {
		t.Error(said)
	}
	account, err := user.Lookup("dcs-bridge")
	if err != nil {
		t.Fatal(err)
	}
	for _, dir := range []string{given.DataDir, given.LogDir} {
		info, err := os.Stat(dir)
		if err != nil {
			t.Fatal(err)
		}
		owner, _ := info.Sys().(*syscall.Stat_t)
		if info.Mode().Perm() != 0o700 || strconv.Itoa(int(owner.Uid)) != account.Uid {
			t.Errorf("%s: %s, %d", dir, info.Mode(), owner.Uid)
		}
	}
	if info, err := os.Stat("/usr/bin/dcs-bridge"); err != nil || info.Mode().Perm() != 0o755 {
		t.Errorf("%v, %v", info, err)
	}
}

func listens(t *testing.T, given config.Config) {
	t.Helper()
	pages := 0
	for line := range strings.Lines(run(t, "ss", "--no-header", "--listening", "--numeric", "--processes", "--tcp", "--udp")) {
		if !strings.Contains(line, `"dcs-bridge"`) {
			continue
		}
		if !strings.Contains(line, " "+given.Page+" ") {
			t.Errorf("it listens: %s", line)
		}
		pages++
	}
	if pages != 1 {
		t.Errorf("%d pages", pages)
	}
}

// driven is a data source set up for this whole computer: a file of SQLite's, whose driver has to be here.
func driven(t *testing.T) map[string]string {
	t.Helper()
	found, _ := filepath.Glob("/usr/lib/*/odbc/libsqlite3odbc.so")
	if len(found) == 0 {
		t.Fatal("this test needs SQLite's ODBC driver: libsqliteodbc")
	}
	dir, err := os.MkdirTemp("/srv", "dcs-test-") // not /tmp: the agent has one of its own
	if err != nil {
		t.Fatal(err)
	}
	const list = "/etc/odbc.ini"
	before, none := os.ReadFile(list)
	t.Cleanup(func() {
		err := os.Remove(list)
		if none == nil {
			err = os.WriteFile(list, before, 0o644) //nolint:gosec // as it was: everybody's
		}
		if err := errors.Join(err, os.RemoveAll(dir)); err != nil {
			t.Error(err)
		}
	})
	file := filepath.Join(dir, "shop.db")
	db, err := sql.Open("sqlite", file)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := db.ExecContext(t.Context(), "CREATE TABLE parties (id INTEGER PRIMARY KEY, name TEXT)"); err != nil {
		t.Fatal(err)
	}
	if err := errors.Join(db.Close(), os.Chmod(dir, 0o755)); err != nil { //nolint:gosec // the agent's account reads it
		t.Fatal(err)
	}
	text := fmt.Appendf(slices.Clip(before), "\n[DCS test shop]\nDriver = %s\nDatabase = %s\n", found[0], file)
	if err := os.WriteFile(list, text, 0o644); err != nil { //nolint:gosec // as above
		t.Fatal(err)
	}
	return map[string]string{"source": "64:DCS test shop"}
}

func gone(t *testing.T, _ config.Config) {
	t.Helper()
	if out, err := exec.CommandContext(t.Context(), "systemctl", "is-active", "dcs-bridge").Output(); err == nil {
		t.Errorf("the service is still %s", out)
	}
	for _, name := range []string{
		"/usr/bin/dcs-bridge", "/usr/lib/systemd/system/dcs-bridge.service", "/usr/share/doc/dcs-bridge",
		"/etc/systemd/system/multi-user.target.wants/dcs-bridge.service",
	} {
		if _, err := os.Lstat(name); err == nil {
			t.Errorf("it left %s", name)
		}
	}
	// a new install must not be taken for an update
	if out, err := exec.CommandContext(t.Context(), "dpkg-query", "--show", "--showformat=${db:Status-Status}", "dcs-bridge").Output(); err == nil {
		t.Errorf("dpkg remembers it: %s", out)
	}
}

func about(t *testing.T) {
	t.Helper()
	over := context.WithoutCancel(t.Context()) // the test is
	out, _ := exec.CommandContext(over, "journalctl", "--no-pager", "--lines=60", "--unit=dcs-bridge").CombinedOutput()
	t.Logf("journal:\n%s", out)
	found, _ := filepath.Glob("/var/lib/dcs-bridge/*")
	t.Logf("%v", found)
}
