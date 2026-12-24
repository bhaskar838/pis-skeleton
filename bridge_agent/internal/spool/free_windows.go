package spool

import "golang.org/x/sys/windows"

func diskFree(dir string) (uint64, error) {
	path, err := windows.UTF16PtrFromString(dir)
	if err != nil {
		return 0, err
	}
	var ours uint64 // what this account may still use: a quota counts
	err = windows.GetDiskFreeSpaceEx(path, &ours, nil, nil)
	return ours, err
}
