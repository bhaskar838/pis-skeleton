// Command dcs-bridge-odbc is the process an ODBC driver runs in where the agent cannot load it: one of 32 bits on Windows
// (ADR-0179), any on Linux, where this is the only program of the Bridge with anything of C in it (ADR-0189). It is
// carried inside the agent and started by it alone: it speaks with the agent over its input and output, and with nobody
// else.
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
