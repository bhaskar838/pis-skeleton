package odbc

import (
	"io"
	"runtime"
	"strings"

	"golang.org/x/sys/windows"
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

// fromSystem is text in the system's own code page.
func fromSystem(raw []byte) string {
	if len(raw) == 0 {
		return ""
	}
	size, err := windows.MultiByteToWideChar(windows.GetACP(), 0, &raw[0], int32(len(raw)), nil, 0) //nolint:gosec // a value's
	if err != nil {
		return strings.ToValidUTF8(string(raw), "\uFFFD")
	}
	wide := make([]uint16, size)
	if _, err := windows.MultiByteToWideChar(windows.GetACP(), 0, &raw[0], int32(len(raw)), &wide[0], size); err != nil { //nolint:gosec // as above
		return strings.ToValidUTF8(string(raw), "\uFFFD")
	}
	return windows.UTF16ToString(append(wide, 0))
}
