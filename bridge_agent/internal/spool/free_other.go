//go:build !windows

package spool

import "golang.org/x/sys/unix"

func diskFree(dir string) (uint64, error) {
	var disk unix.Statfs_t
	if err := unix.Statfs(dir, &disk); err != nil {
		return 0, err
	}
	return disk.Bavail * uint64(disk.Bsize), nil //nolint:gosec // a block's size is not negative
}
