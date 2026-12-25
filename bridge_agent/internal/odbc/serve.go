//go:build windows || (linux && cgo)

package odbc

import (
	"io"
	"runtime"
)

// Serve is the helper: it answers the agent's questions until the agent hangs up.
func Serve(input io.Reader, output io.Writer) error {
	runtime.LockOSThread() // some drivers keep what they know by thread
	defer runtime.UnlockOSThread()
	return Converse(input, output, func(asked *Open) (Source, error) {
		m, err := load()
		if err != nil {
			return nil, &Trouble{State: "IM002", During: "load"}
		}
		return opened(m.connect(asked.Connection, asked.Within))
	})
}

// opened keeps a failed connection from being a source that is there.
func opened(c *connection, err error) (Source, error) {
	if err != nil {
		return nil, err
	}
	return c, nil
}
