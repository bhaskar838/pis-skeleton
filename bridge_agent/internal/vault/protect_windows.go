package vault

import (
	"errors"
	"fmt"
	"unsafe"

	"golang.org/x/sys/windows"

	"dcs-pis.app/bridge/agent/internal/access"
)

// entropy is not a secret: it keeps another program of the same account from opening the key by accident.
var entropy = []byte("DCS Bridge vault v1")

func blob(data []byte) *windows.DataBlob {
	if len(data) == 0 {
		return &windows.DataBlob{}
	}
	return &windows.DataBlob{Size: uint32(len(data)), Data: &data[0]} //nolint:gosec // a key's length
}

func taken(from *windows.DataBlob) []byte {
	data := make([]byte, from.Size)
	copy(data, unsafe.Slice(from.Data, from.Size))                      //nolint:gosec // DPAPI's own answer and its size
	_, _ = windows.LocalFree(windows.Handle(unsafe.Pointer(from.Data))) //nolint:gosec // allocated by DPAPI for us
	return data
}

// protect seals the key for this account on this machine (DPAPI, never with a window).
func protect(key []byte) ([]byte, error) {
	var out windows.DataBlob
	if err := windows.CryptProtectData(blob(key), nil, blob(entropy), 0, nil, windows.CRYPTPROTECT_UI_FORBIDDEN, &out); err != nil {
		return nil, err
	}
	return taken(&out), nil
}

func unprotect(kept []byte) ([]byte, error) {
	var out windows.DataBlob
	err := windows.CryptUnprotectData(blob(kept), nil, blob(entropy), 0, nil, windows.CRYPTPROTECT_UI_FORBIDDEN, &out)
	switch {
	case err == nil:
		return taken(&out), nil
	case errors.Is(err, windows.ERROR_INVALID_DATA), errors.Is(err, windows.Errno(windows.NTE_BAD_KEY_STATE)),
		errors.Is(err, windows.Errno(windows.NTE_BAD_DATA)),
		errors.Is(err, windows.ERROR_INVALID_PARAMETER): // what is kept is no sealed key at all: empty, or cut short
		return nil, ErrNotOurs
	default: // DPAPI may not be ready yet when the machine starts: not a reason to begin anew
		return nil, fmt.Errorf("the vault's key cannot be opened now: %w", err)
	}
}

// lockFolder leaves the folder to this account, the system and the machine's administrators, whatever the folder it is in
// gives to everyone. A folder that belongs to someone else is refused: whoever made it first could open it again.
func lockFolder(dir string) error {
	owner, err := access.Owner(dir)
	if err != nil {
		return err
	}
	if ok, err := access.Trusted(owner); err != nil {
		return err
	} else if !ok {
		return fmt.Errorf("%s belongs to another account, %s: delete it, and start the agent again", dir, access.Name(owner))
	}
	return access.Restrict(dir) // protected from what it would inherit; for what is in it too
}

// private: the folder's access list says who reads it, and DPAPI ties the key to the account.
func private(string) error { return nil }

// syncFolder: NTFS writes a rename through its own journal.
func syncFolder(string) error { return nil }
