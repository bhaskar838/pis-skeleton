package page

import (
	"errors"
	"syscall"

	"golang.org/x/sys/windows"
)

// alone has the port to itself: on Windows another program could otherwise take a port that is in use.
func alone(_, _ string, socket syscall.RawConn) error {
	var set error
	err := socket.Control(func(fd uintptr) {
		set = windows.SetsockoptInt(windows.Handle(fd), windows.SOL_SOCKET, ^windows.SO_REUSEADDR, 1) // SO_EXCLUSIVEADDRUSE
	})
	return errors.Join(err, set)
}
