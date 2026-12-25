//go:build !windows && !linux

package odbc

// Installed are the data sources of this computer: none that the agent can read.
func Installed() ([]Installation, error) { return nil, nil }
