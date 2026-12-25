//go:build installed

package installed

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
	"unicode/utf16"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/svc"
	"golang.org/x/sys/windows/svc/mgr"

	"dcs-pis.app/bridge/agent/internal/config"
)

const (
	kind    = "x64.msi"
	service = "DCSBridge"
	account = `NT SERVICE\DCSBridge`
)

func msi(t *testing.T, action, version string, more ...string) {
	t.Helper()
	log := filepath.Join(t.TempDir(), "msi.log")
	args := append([]string{action, installer(t, version), "/qn", "/norestart", "/l*v", log}, more...)
	err := exec.CommandContext(t.Context(), "msiexec.exe", args...).Run() //nolint:gosec // the test's own words
	said := read(t, log)
	if err != nil {
		t.Fatalf("msiexec %s: %v\n%s", strings.Join(args, " "), err, worst(said))
	}
	if strings.Contains(said, code) {
		t.Error("the installer's log has the pairing code")
	}
}

// read is a log of msiexec, which writes UTF-16.
func read(t *testing.T, path string) string {
	t.Helper()
	text, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if len(text) < 2 || text[0] != 0xff || text[1] != 0xfe {
		return string(text)
	}
	units := make([]uint16, 0, len(text)/2)
	for at := 2; at+1 < len(text); at += 2 {
		units = append(units, uint16(text[at])|uint16(text[at+1])<<8)
	}
	return string(utf16.Decode(units))
}

// worst is what a failed installer's log says around where it failed, and its end.
func worst(said string) string {
	lines := strings.Split(said, "\n")
	at := len(lines)
	for i, line := range lines {
		if strings.Contains(line, "eturn value 3") { // "Return value 3": the action that failed
			at = i
			break
		}
	}
	return strings.Join(lines[max(0, at-60):min(len(lines), at+20)], "\n")
}

// administrators gives what an administrator wrote to the group. Where User Account Control is on it is the group's from
// the first; on CI's machines it is off, and the agent would not believe it.
func administrators(t *testing.T, home string) {
	t.Helper()
	run(t, "icacls", home, "/setowner", "*S-1-5-32-544", "/T")
}

func install(t *testing.T, version string) {
	t.Helper()
	if version == first {
		msi(t, "/i", version, "PAIRING_CODE="+code)
		return
	}
	msi(t, "/i", version)
}

func remove(t *testing.T) { t.Helper(); msi(t, "/x", next) }

func look(t *testing.T, given config.Config) {
	t.Helper()
	manager, err := mgr.Connect()
	if err != nil {
		t.Fatal(err)
	}
	defer manager.Disconnect() //nolint:errcheck // only read
	it, err := manager.OpenService(service)
	if err != nil {
		t.Fatal(err)
	}
	defer it.Close() //nolint:errcheck // only read
	is, err := it.Query()
	if err != nil || is.State != svc.Running {
		t.Errorf("%+v, %v", is, err)
	}
	made, err := it.Config()
	if err != nil || made.ServiceStartName != account || made.StartType != mgr.StartAutomatic || !made.DelayedAutoStart {
		t.Errorf("%+v, %v", made, err)
	}
	again, err := it.RecoveryActions()
	if err != nil || len(again) == 0 || again[0].Type != mgr.ServiceRestart || again[0].Delay != 30*time.Second {
		t.Errorf("%+v, %v", again, err)
	}
	if after, err := it.RecoveryActionsOnNonCrashFailures(); err != nil || !after {
		t.Errorf("one that ends with an error is not started again: %v", err)
	}

	sid, _, _, err := windows.LookupSID("", account)
	if err != nil {
		t.Fatal(err)
	}
	for _, dir := range []string{given.DataDir, given.LogDir, filepath.Dir(config.DefaultPath())} {
		has, err := windows.GetNamedSecurityInfo(dir, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
		if err != nil {
			t.Fatal(err)
		}
		list := has.String()
		if !strings.HasPrefix(list, "D:P") || !strings.Contains(list, sid.String()) {
			t.Errorf("%s: %s", dir, list)
		}
		for _, others := range []string{";;;WD)", ";;;AU)", ";;;BU)", ";;;IU)"} { // everyone, signed-in people, users
			if strings.Contains(list, others) {
				t.Errorf("%s: %s", dir, list)
			}
		}
	}
	for _, name := range []string{programs(t, "dcs-bridge.exe"), programs(t, "NOTICES.txt"), shortcut(t), page()} {
		if _, err := os.Stat(name); err != nil {
			t.Error(err)
		}
	}
	// signed, and by whom Windows trusts: scripts/ci/bridge_installers.sh has it trust the certificate made for the test
	if said := power(t, "(Get-AuthenticodeSignature '"+programs(t, "dcs-bridge.exe")+"').Status"); said != "Valid" {
		t.Error(said)
	}
}

func known(t *testing.T, id *windows.KNOWNFOLDERID) string {
	t.Helper()
	dir, err := windows.KnownFolderPath(id, 0)
	if err != nil {
		t.Fatal(err)
	}
	return dir
}

func programs(t *testing.T, name string) string {
	t.Helper()
	return filepath.Join(known(t, windows.FOLDERID_ProgramFiles), "DCS Bridge", name)
}

func shortcut(t *testing.T) string {
	t.Helper()
	return filepath.Join(known(t, windows.FOLDERID_CommonPrograms), "DCS Bridge.lnk")
}

func page() string { return filepath.Join(filepath.Dir(config.DefaultPath()), "DCS Bridge.url") }

func power(t *testing.T, script string) string {
	t.Helper()
	return strings.TrimSpace(run(t, "pwsh", "-NoProfile", "-NonInteractive", "-Command", "$ErrorActionPreference = 'Stop'; "+script))
}

func listens(t *testing.T, given config.Config) {
	t.Helper()
	const of = "$ids = (Get-Process -Name 'dcs-bridge*').Id; "
	tcp := power(t, of+"Get-NetTCPConnection -State Listen | Where-Object OwningProcess -In $ids | "+
		"ForEach-Object { \"$($_.LocalAddress):$($_.LocalPort)\" }")
	if tcp != given.Page {
		t.Errorf("it listens at %q", tcp)
	}
	if udp := power(t, of+"Get-NetUDPEndpoint | Where-Object OwningProcess -In $ids | ForEach-Object LocalAddress"); udp != "" {
		t.Errorf("it listens at %q (UDP)", udp)
	}
}

// driven is an Access file, which every Windows reads with a 32-bit driver of its own.
func driven(t *testing.T) map[string]string {
	t.Helper()
	shop, err := os.ReadFile(filepath.Join("..", "database", "testdata", "shop.mdb"))
	if err != nil {
		t.Fatal(err)
	}
	dir, err := os.MkdirTemp(known(t, windows.FOLDERID_ProgramData), "dcs-test-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(dir) })
	file := filepath.Join(dir, "shop.mdb")
	if err := os.WriteFile(file, shop, 0o644); err != nil { //nolint:gosec // every account of the computer reads it
		t.Fatal(err)
	}
	return map[string]string{"source": "file", "file": file}
}

func gone(t *testing.T, _ config.Config) {
	t.Helper()
	manager, err := mgr.Connect()
	if err != nil {
		t.Fatal(err)
	}
	defer manager.Disconnect() //nolint:errcheck // only read
	if it, err := manager.OpenService(service); err == nil {
		t.Error("the service is still there")
		_ = it.Close()
	}
	for _, name := range []string{programs(t, ""), shortcut(t)} {
		if _, err := os.Stat(name); err == nil {
			t.Errorf("it left %s", name)
		}
	}
	if way := power(t, "[Environment]::GetEnvironmentVariable('Path', 'Machine')"); strings.Contains(way, "DCS Bridge") {
		t.Errorf("it is still on the path: %s", way)
	}
}

func about(t *testing.T) {
	t.Helper()
	out, _ := exec.CommandContext(context.WithoutCancel(t.Context()), "pwsh", "-NoProfile", "-Command", // the test is over
		"Get-Service DCSBridge | Format-List *; Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='Service Control Manager'} "+
			"-MaxEvents 15 | Format-List TimeCreated, Message; Get-ChildItem -Recurse 'C:\\ProgramData\\DCS Bridge*' | Select-Object FullName, Length",
	).CombinedOutput()
	t.Logf("%s", out)
}
