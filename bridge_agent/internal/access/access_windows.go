package access

import (
	"os"
	"strings"

	"golang.org/x/sys/windows"
)

// Trusted says whether what this account owns can be relied on: it is the system's, the administrators' or our own.
// Whoever owns a file can write to it, whatever its access list says.
func Trusted(owner *windows.SID) (bool, error) {
	if owner.IsWellKnown(windows.WinLocalSystemSid) || owner.IsWellKnown(windows.WinBuiltinAdministratorsSid) {
		return true, nil
	}
	self, err := Self()
	return err == nil && owner.Equals(self), err
}

// Self is the account this program runs as.
func Self() (*windows.SID, error) {
	user, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		return nil, err
	}
	return user.User.Sid, nil
}

// Owner is who owns the file or folder at path. Of a link it is who made the link, not who owns what it leads to: any
// user of the computer may make a folder that leads to one of the system's own.
func Owner(path string) (*windows.SID, error) {
	name, err := windows.UTF16PtrFromString(path)
	if err != nil {
		return nil, err
	}
	file, err := windows.CreateFile(name, windows.READ_CONTROL,
		windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE|windows.FILE_SHARE_DELETE, nil, windows.OPEN_EXISTING,
		windows.FILE_FLAG_BACKUP_SEMANTICS|windows.FILE_FLAG_OPEN_REPARSE_POINT, 0)
	if err != nil {
		return nil, &os.PathError{Op: "open", Path: path, Err: err}
	}
	defer windows.CloseHandle(file) //nolint:errcheck // only read
	return OwnerOf(file)
}

// OwnerOf is who owns an open file.
func OwnerOf(file windows.Handle) (*windows.SID, error) {
	has, err := windows.GetSecurityInfo(file, windows.SE_FILE_OBJECT, windows.OWNER_SECURITY_INFORMATION)
	if err != nil {
		return nil, err
	}
	owner, _, err := has.Owner()
	return owner, err
}

// Name is the account as people know it, or its number.
func Name(account *windows.SID) string {
	name, domain, _, err := account.LookupAccount("")
	if err != nil {
		return account.String()
	}
	return strings.TrimPrefix(domain+`\`+name, `\`)
}

// List gives a folder, and what is in it, to the system, the machine's administrators and this account, and nothing to
// anybody else whatever the folder around it gives. more are further entries, in SDDL.
func List(more ...string) (*windows.SECURITY_DESCRIPTOR, error) {
	self, err := Self()
	if err != nil {
		return nil, err
	}
	return windows.SecurityDescriptorFromString("D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;" + self.String() + ")" +
		strings.Join(more, ""))
}

// Restrict puts such a list on the file or folder at path.
func Restrict(path string, more ...string) error {
	has, err := List(more...)
	if err != nil {
		return err
	}
	list, _, err := has.DACL()
	if err != nil {
		return err
	}
	return windows.SetNamedSecurityInfo(path, windows.SE_FILE_OBJECT,
		windows.DACL_SECURITY_INFORMATION|windows.PROTECTED_DACL_SECURITY_INFORMATION, nil, nil, list, nil)
}
