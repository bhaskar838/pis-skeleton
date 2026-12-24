//go:build !windows

package vault

import (
	"errors"
	"fmt"
	"os"
	"slices"
)

func protect(key []byte) ([]byte, error) { return slices.Clone(key), nil }

func unprotect(kept []byte) ([]byte, error) { return kept, nil }

// private refuses a key that another user may have read.
func private(path string) error {
	info, err := os.Stat(path)
	if err != nil {
		return err
	}
	if mode := info.Mode().Perm(); mode&0o077 != 0 {
		return fmt.Errorf("%s may be read by others (mode %04o): make it 0600 and pair this machine again", path, mode)
	}
	return nil
}

func syncFolder(dir string) error {
	folder, err := os.Open(dir) //nolint:gosec // the agent's own folder
	if err != nil {
		return err
	}
	return errors.Join(folder.Sync(), folder.Close())
}
