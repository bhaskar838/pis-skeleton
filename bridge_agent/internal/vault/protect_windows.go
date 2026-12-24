package vault

import (
	"errors"
	"fmt"
	"unsafe"

	"golang.org/x/sys/windows"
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
		errors.Is(err, windows.Errno(windows.NTE_BAD_DATA)):
		return nil, ErrNotOurs
	default: // DPAPI may not be ready yet when the machine starts: not a reason to begin anew
		return nil, fmt.Errorf("the vault's key cannot be opened now: %w", err)
	}
}

// private: the folder's access list is the installer's, and DPAPI ties the key to the account.
func private(string) error { return nil }

// syncFolder: NTFS writes a rename through its own journal.
func syncFolder(string) error { return nil }
