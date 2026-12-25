//go:build !windows

package config

import "os"

func home() string { return "/etc/dcs-bridge" }

func dataDir() string { return "/var/lib/dcs-bridge" }

func logDir() string { return "/var/log/dcs-bridge" }

// trusted: only root writes to /etc.
func trusted(*os.File) error { return nil }
