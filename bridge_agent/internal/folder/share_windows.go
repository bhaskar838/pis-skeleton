package folder

import (
	"errors"
	"path/filepath"
	"strings"
	"syscall"
	"unsafe"

	"golang.org/x/sys/windows"

	"dcs-pis.app/bridge/agent/internal/work"
)

const (
	example     = `D:\Exports, or \\server\share\folder for one on another computer`
	folderTitle = "Folder"
	// A drive letter somebody gave a share is theirs alone: a service does not see it.
	notThere = `There is no such folder on this computer. For a network drive such as Z: give its full name, ` +
		`\\server\share\folder.`
)

var signIn = []work.Field{
	{Name: "user", Title: `Only for a shared folder that asks for it: user name, such as SERVER\name`},
	{Name: "password", Title: "Its password", Secret: true},
}

// shareOf is the share a folder is on, \\server\share: "" for a folder of this computer's own.
func shareOf(dir string) string {
	volume := filepath.VolumeName(dir)
	if !strings.HasPrefix(volume, `\\`) || strings.HasPrefix(volume, `\\?\`) || strings.HasPrefix(volume, `\\.\`) {
		return ""
	}
	return volume
}

// NETRESOURCEW
type netResource struct {
	scope, kind, displayType, usage          uint32
	localName, remoteName, comment, provider *uint16
}

const (
	disk      = 1 // RESOURCETYPE_DISK
	temporary = 4 // CONNECT_TEMPORARY: not remembered for this account
)

var addConnection = windows.NewLazySystemDLL("mpr.dll").NewProc("WNetAddConnection2W")

// connect signs this service in to a share. One it is signed in to already stays as it is.
func connect(share, user, password string) error {
	remote, err := windows.UTF16PtrFromString(share)
	if err != nil {
		return err
	}
	name, err := windows.UTF16PtrFromString(user)
	if err != nil {
		return err
	}
	secret, err := windows.UTF16PtrFromString(password)
	if err != nil {
		return err
	}
	if err := addConnection.Find(); err != nil {
		return err
	}
	to := netResource{kind: disk, remoteName: remote}
	code, _, _ := addConnection.Call(uintptr(unsafe.Pointer(&to)), uintptr(unsafe.Pointer(secret)), //nolint:gosec // the
		uintptr(unsafe.Pointer(name)), temporary) //nolint:gosec // call's own struct and strings
	switch status := syscall.Errno(code); {
	case status == windows.ERROR_SUCCESS, errors.Is(status, windows.ERROR_SESSION_CREDENTIAL_CONFLICT):
		return nil
	default:
		return status
	}
}

// refused says whether a share did not take the sign-in, or this service's own account.
func refused(err error) bool {
	for _, status := range []error{
		windows.ERROR_LOGON_FAILURE, windows.ERROR_INVALID_PASSWORD, windows.ERROR_ACCOUNT_RESTRICTION,
		windows.ERROR_INVALID_LOGON_HOURS, windows.ERROR_PASSWORD_EXPIRED, windows.ERROR_ACCOUNT_DISABLED,
		windows.ERROR_ACCOUNT_LOCKED_OUT, windows.ERROR_ACCOUNT_EXPIRED, windows.ERROR_PASSWORD_MUST_CHANGE,
		windows.ERROR_LOGON_TYPE_NOT_GRANTED, windows.ERROR_BAD_USERNAME, windows.ERROR_NETWORK_ACCESS_DENIED,
	} {
		if errors.Is(err, status) {
			return true
		}
	}
	return false
}

// inUse says whether another program keeps the file to itself: it is read once that program lets go of it.
func inUse(err error) bool {
	return errors.Is(err, windows.ERROR_SHARING_VIOLATION) || errors.Is(err, windows.ERROR_LOCK_VIOLATION)
}
