//go:build odbcunix

package main

import _ "embed"

// helper is the program every ODBC driver runs in: `scripts/go.sh odbc` builds it, and `agent` puts it here.
//
//go:embed dcs-bridge-odbc_linux_amd64
var helper []byte

const helperBits = 64
