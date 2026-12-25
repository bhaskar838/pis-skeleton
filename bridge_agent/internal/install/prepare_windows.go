package install

import (
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"

	"dcs-pis.app/bridge/agent/internal/access"
	"dcs-pis.app/bridge/agent/internal/config"
	"dcs-pis.app/bridge/agent/internal/page"
	"dcs-pis.app/bridge/agent/internal/vault"
)

// Service is the account the service runs as: Windows makes it with the service, and it is nobody's password.
const Service = `NT SERVICE\DCSBridge`

var code = regexp.MustCompile(`^[0-9A-Za-z]{4}[- ]?[0-9A-Za-z]{4}$`)

// Prepare makes the agent's folders for its service's account, after an installer has registered the service and before
// it starts. Without this the first who makes a folder of that name in ProgramData, any user of the computer, would own
// what the agent believes.
//
// reader is the account that runs the installer, as a SID: it gets a link to the agent's page, which only administrators
// can open otherwise. pairing is the code of a silent install. Either may be empty. out is the installer's log.
func Prepare(path, service, reader, pairing string, now time.Time, out io.Writer) error {
	account, _, _, err := windows.LookupSID("", service)
	if err != nil {
		return fmt.Errorf("%s: %w (is the service registered?)", service, err)
	}
	if pairing != "" && !code.MatchString(pairing) {
		return errors.New("the pairing code is not one: it has eight letters and digits")
	}
	if reader != "" {
		// written out: Windows would take two letters for one of its own groups
		if _, err := windows.StringToSid(reader); err != nil || !strings.HasPrefix(reader, "S-1-") {
			return fmt.Errorf("%q is not an account's SID", reader)
		}
		reader = "(A;;FR;;;" + reader + ")"
	}
	home := filepath.Dir(path)
	if err := own(home, account, now, out); err != nil {
		return err
	}
	given, err := config.Read(path)
	if err != nil {
		return err
	}
	for _, dir := range []string{given.DataDir, given.LogDir} {
		if err := vault.Folder(dir); err != nil { // refuses one that is another account's
			return err
		}
		if err := access.Restrict(dir, "(A;OICI;FA;;;"+account.String()+")"); err != nil {
			return err
		}
	}
	if pairing != "" {
		if err := vault.Replace(filepath.Join(given.DataDir, CodeFile), []byte(pairing)); err != nil {
			return err
		}
	}
	key, err := page.Key(given.DataDir)
	if err != nil {
		return err
	}
	return link(filepath.Join(home, LinkFile), page.Link(given.Page, key), reader)
}

// own makes the folder agent.json is in, for the administrators to write and the service to read. One that another
// account made is moved aside, not deleted: whoever made it could write there again. The log says so: it may have been an
// administrator, for with User Account Control off what one of them writes is their own and not the group's.
func own(home string, service *windows.SID, now time.Time, out io.Writer) error {
	owner, err := access.Owner(home)
	if err == nil {
		ours, err := access.Trusted(owner)
		if err != nil {
			return err
		}
		if !ours {
			aside := home + ".not-ours-" + now.UTC().Format("20060102-150405")
			if err := os.Rename(home, aside); err != nil {
				return fmt.Errorf("%s belongs to %s, and cannot be moved: %w", home, access.Name(owner), err)
			}
			if _, err := fmt.Fprintf(out, "%[1]s belongs to %[2]s and not to the group Administrators: nothing in it is used. "+
				"It is %[3]s now. An agent.json of yours in it counts once it is in %[1]s again and is the group's: "+
				"icacls \"%[1]s\" /setowner *S-1-5-32-544 /T\n", home, access.Name(owner), aside); err != nil {
				return err
			}
		}
	} else if !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	read := "(A;OICI;FRFX;;;" + service.String() + ")"
	list, err := access.List(read)
	if err != nil {
		return err
	}
	name, err := windows.UTF16PtrFromString(home)
	if err != nil {
		return err
	}
	// with its list from the first moment: nobody can put a file in it in between
	with := windows.SecurityAttributes{SecurityDescriptor: list}
	with.Length = uint32(unsafe.Sizeof(with))
	if err := windows.CreateDirectory(name, &with); errors.Is(err, windows.ERROR_ALREADY_EXISTS) {
		return access.Restrict(home, read)
	} else if err != nil {
		return fmt.Errorf("%s: %w", home, err)
	}
	return nil
}

// link writes the shortcut to the page. The page's key is in it, so only the readers can open it beside the
// administrators.
func link(path, to, readers string) error {
	if err := vault.Replace(path, []byte("[InternetShortcut]\r\nURL="+to+"\r\n")); err != nil {
		return err
	}
	return access.Restrict(path, readers)
}
