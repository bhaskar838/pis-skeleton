// Command dcs-bridge-odbc is the process a 32-bit ODBC driver runs in (ADR-0179). It is built for 32-bit Windows, carried
// inside the agent, and started by it alone: it speaks with the agent over its input and output, and with nobody else.
package main

import (
	"os"

	"dcs-pis.app/bridge/agent/internal/odbc"
)

func main() {
	if err := odbc.Serve(os.Stdin, os.Stdout); err != nil {
		os.Exit(1)
	}
}
