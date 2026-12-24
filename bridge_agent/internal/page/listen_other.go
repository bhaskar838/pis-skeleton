//go:build !windows

package page

import "syscall"

// alone has the port to itself: nothing to ask for here.
func alone(_, _ string, _ syscall.RawConn) error { return nil }
