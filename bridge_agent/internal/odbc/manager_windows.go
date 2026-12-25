package odbc

import (
	"golang.org/x/sys/windows"
)

// proc is one of the driver manager's functions. Its Call keeps what its arguments point to where it is.
type proc = windows.LazyProc

// load finds Windows' own driver manager, which every Windows has: the 64-bit one in a 64-bit program, and the 32-bit
// one, with the drivers of old software, in a 32-bit program.
func load() (*manager, error) {
	dll := windows.NewLazySystemDLL("odbc32.dll")
	if err := dll.Load(); err != nil {
		return nil, err
	}
	return managerOf(dll.NewProc), nil
}
