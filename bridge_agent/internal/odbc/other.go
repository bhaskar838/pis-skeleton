//go:build !windows

package odbc

import "io"

// Serve is the helper. This system has no driver manager that the agent speaks with.
func Serve(input io.Reader, output io.Writer) error {
	return Converse(input, output, func(*Open) (Source, error) {
		return nil, &Trouble{State: "IM002", During: "load"}
	})
}

// Installed are the data sources of this computer: none that the agent can read.
func Installed() ([]Installation, error) { return nil, nil }
