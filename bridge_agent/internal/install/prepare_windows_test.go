package install

import (
	"bytes"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"golang.org/x/sys/windows"

	"dcs-pis.app/bridge/agent/internal/access"
	"dcs-pis.app/bridge/agent/internal/config"
)

// An account every Windows has, in the place of the service's: that one is there only once a service is registered.
const (
	service    = `NT AUTHORITY\LOCAL SERVICE`
	serviceSID = "S-1-5-19"
	reader     = "S-1-5-21-1111111111-2222222222-3333333333-1001"
)

var at = time.Date(2026, 12, 25, 10, 0, 0, 0, time.UTC)

func list(t *testing.T, path string) string {
	t.Helper()
	has, err := windows.GetNamedSecurityInfo(path, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		t.Fatal(err)
	}
	return has.String()
}

// place is a home as in ProgramData, whose agent.json keeps the agent inside the test's own folder.
func place(t *testing.T) (path, data, logs string) {
	t.Helper()
	home := filepath.Join(t.TempDir(), "DCS Bridge")
	data, logs = filepath.Join(home, "data"), filepath.Join(home, "logs")
	put(t, home, "agent.json")
	path = filepath.Join(home, "agent.json")
	text := `{"data_dir": "` + filepath.ToSlash(data) + `", "log_dir": "` + filepath.ToSlash(logs) + `"}`
	if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	return path, data, logs
}

func TestTheFoldersAreTheServicesAndTheAdministratorsAlone(t *testing.T) {
	path, data, logs := place(t)
	for range 2 { // a repair does it again
		var said bytes.Buffer
		if err := Prepare(path, service, reader, "ABCD-2345", at, &said); err != nil || said.Len() != 0 {
			t.Fatalf("%v, %s", err, &said)
		}
	}
	home := filepath.Dir(path)
	for dir, right := range map[string]string{home: "0x1200a9", data: "FA", logs: "FA"} {
		has := list(t, dir)
		if !strings.HasPrefix(has, "D:P") || !strings.Contains(has, "(A;OICI;"+right+";;;LS)") {
			t.Errorf("%s: %s", dir, has)
		}
		for _, everyone := range []string{";;;WD)", ";;;AU)", ";;;BU)", ";;;IU)", reader} {
			if strings.Contains(has, everyone) {
				t.Errorf("%s: %s", dir, has)
			}
		}
	}
	code, err := os.ReadFile(filepath.Join(data, CodeFile))
	if err != nil || string(code) != "ABCD-2345" {
		t.Errorf("%q, %v", code, err)
	}
	if has := list(t, filepath.Join(data, CodeFile)); !strings.Contains(has, ";FA;;;LS)") {
		t.Errorf("the service cannot take the code: %s", has)
	}

	link := filepath.Join(home, LinkFile)
	text, err := os.ReadFile(link)
	if err != nil {
		t.Fatal(err)
	}
	key, err := os.ReadFile(filepath.Join(data, "page.key"))
	if err != nil || string(text) != "[InternetShortcut]\r\nURL=http://"+config.Page+"/#"+string(key)+"\r\n" {
		t.Errorf("%q, %v", text, err)
	}
	if has := list(t, link); !strings.Contains(has, "(A;;FR;;;"+reader+")") || strings.Contains(has, "LS") {
		t.Errorf("%s", has)
	}
	if err := Wipe(home, data, logs); err != nil {
		t.Fatal(err)
	}
	if found := left(t, home); len(found) != 1 || found[0] != "agent.json" {
		t.Error(found)
	}
}

func TestASilentInstallHasNoReader(t *testing.T) {
	path, data, _ := place(t)
	if err := Prepare(path, service, "", "", at, io.Discard); err != nil {
		t.Fatal(err)
	}
	if has := list(t, filepath.Join(filepath.Dir(path), LinkFile)); strings.Count(has, "(A;") != 3 {
		t.Errorf("%s", has)
	}
	if _, err := os.Stat(filepath.Join(data, CodeFile)); err == nil {
		t.Error("a code from nowhere")
	}
}

func TestAnInstallThatCannotBeRightEndsThere(t *testing.T) {
	path, data, _ := place(t)
	for name, prepare := range map[string]func() error{
		"no such service": func() error { return Prepare(path, `NT SERVICE\NoSuchDCSBridge`, "", "", at, io.Discard) },
		"no code":         func() error { return Prepare(path, service, "", "ABCD-2345\r\nX", at, io.Discard) },
		"no account":      func() error { return Prepare(path, service, "me", "", at, io.Discard) }, // to Windows, a level of trust
		"more than one":   func() error { return Prepare(path, service, reader+")(A;;FA;;;WD", "", at, io.Discard) },
	} {
		if err := prepare(); err == nil {
			t.Error(name)
		}
	}
	if _, err := os.Stat(data); err == nil {
		t.Error("it went on")
	}
}

// A folder somebody else made cannot be made here without another account: who counts as somebody else is what is
// tested. CI's runner is an administrator, and gives one away.
func TestWhoIsTrusted(t *testing.T) {
	for _, one := range []struct {
		sid string
		is  bool
	}{
		{"S-1-5-18", true}, {"S-1-5-32-544", true}, {"S-1-5-32-545", false}, {serviceSID, false}, {reader, false},
	} {
		sid, err := windows.StringToSid(one.sid)
		if err != nil {
			t.Fatal(err)
		}
		if ok, err := access.Trusted(sid); err != nil || ok != one.is {
			t.Errorf("%s: %t, %v", access.Name(sid), ok, err)
		}
	}
	if self, err := access.Self(); err != nil {
		t.Fatal(err)
	} else if ok, err := access.Trusted(self); err != nil || !ok {
		t.Errorf("%t, %v", ok, err)
	}
}

func TestAFolderAnotherAccountMadeIsMovedAside(t *testing.T) {
	path, _, _ := place(t)
	home := filepath.Dir(path)
	give(t, path)
	give(t, home)
	if _, err := config.Read(path); err == nil || !strings.Contains(err.Error(), "not an administrator") {
		t.Errorf("a stranger's agent.json was read: %v", err)
	}
	account, err := windows.StringToSid(serviceSID)
	if err != nil {
		t.Fatal(err)
	}
	var said bytes.Buffer
	if err := own(home, account, at, &said); err != nil {
		t.Fatal(err)
	}
	if found := left(t, home); len(found) != 0 {
		t.Error(found)
	}
	aside := home + ".not-ours-20261225-100000"
	if found := left(t, aside); len(found) != 1 {
		t.Error(found)
	}
	if !strings.HasPrefix(said.String(), home+" belongs to ") || !strings.Contains(said.String(), aside) {
		t.Errorf("the installer's log does not say it: %s", &said)
	}
}

// Any user may make a link in ProgramData to a folder of the system's, whose owner everybody trusts. Here it is the other
// way round, which asks the same: the link is ours, and what it leads to is not.
func TestALinkIsWhoseWhoMadeIt(t *testing.T) {
	dir := t.TempDir()
	put(t, dir, "theirs/file")
	theirs, link := filepath.Join(dir, "theirs"), filepath.Join(dir, "link")
	give(t, theirs)
	if err := os.Symlink(theirs, link); err != nil {
		t.Fatal(err)
	}
	for path, trusted := range map[string]bool{theirs: false, link: true} {
		owner, err := access.Owner(path)
		if err != nil {
			t.Fatal(err)
		}
		if ok, err := access.Trusted(owner); err != nil || ok != trusted {
			t.Errorf("%s: %s, %t, %v", path, access.Name(owner), ok, err)
		}
	}
}

// give makes path the guests' own. Only an administrator may.
func give(t *testing.T, path string) {
	t.Helper()
	if !windows.GetCurrentProcessToken().IsElevated() {
		t.Skip("needs an administrator, as CI's runner is")
	}
	enable(t, "SeRestorePrivilege")
	guests, err := windows.StringToSid("S-1-5-32-546")
	if err != nil {
		t.Fatal(err)
	}
	if err := windows.SetNamedSecurityInfo(path, windows.SE_FILE_OBJECT, windows.OWNER_SECURITY_INFORMATION, guests, nil, nil, nil); err != nil {
		t.Fatal(err)
	}
}

func enable(t *testing.T, privilege string) {
	t.Helper()
	var token windows.Token
	if err := windows.OpenProcessToken(windows.CurrentProcess(), windows.TOKEN_ADJUST_PRIVILEGES|windows.TOKEN_QUERY, &token); err != nil {
		t.Fatal(err)
	}
	defer token.Close() //nolint:errcheck // the test's own
	name, err := windows.UTF16PtrFromString(privilege)
	if err != nil {
		t.Fatal(err)
	}
	want := windows.Tokenprivileges{PrivilegeCount: 1}
	want.Privileges[0].Attributes = windows.SE_PRIVILEGE_ENABLED
	if err := windows.LookupPrivilegeValue(nil, name, &want.Privileges[0].Luid); err != nil {
		t.Fatal(err)
	}
	if err := windows.AdjustTokenPrivileges(token, false, &want, 0, nil, nil); err != nil {
		t.Fatal(err)
	}
}
