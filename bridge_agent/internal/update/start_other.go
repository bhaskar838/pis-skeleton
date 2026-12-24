//go:build !windows

package update

import "syscall"

const programFile = "dcs-bridge"

// Contain does nothing here: systemd ends every process of the service with it.
func Contain() error { return nil }

func attributes() *syscall.SysProcAttr { return nil }
