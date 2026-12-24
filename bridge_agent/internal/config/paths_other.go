//go:build !windows

package config

func home() string { return "/etc/dcs-bridge" }

func dataDir() string { return "/var/lib/dcs-bridge" }

func logDir() string { return "/var/log/dcs-bridge" }
