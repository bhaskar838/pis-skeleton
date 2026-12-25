//go:build !windows && !(linux && cgo)

package odbc

import "io"

// Native says that drivers can be loaded into this program: not into this one, which has nothing of C in it.
const Native = false

// Serve is the helper, in a program that cannot be one.
func Serve(input io.Reader, output io.Writer) error {
	return Converse(input, output, func(*Open) (Source, error) {
		return nil, &Trouble{State: "IM002", During: "load"}
	})
}
