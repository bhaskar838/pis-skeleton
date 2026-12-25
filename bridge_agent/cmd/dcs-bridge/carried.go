//go:build odbc32

package main

import _ "embed"

// helper32 is the program for 32-bit ODBC drivers: `scripts/go.sh agent` builds it here first.
//
//go:embed dcs-bridge-odbc32.exe
var helper32 []byte
