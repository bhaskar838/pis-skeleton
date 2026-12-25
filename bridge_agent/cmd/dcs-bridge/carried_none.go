//go:build !(windows && odbc32) && !(linux && odbcunix && (amd64 || arm64))

package main

// helper: this build has none, and reads no source whose driver it cannot load itself.
var helper []byte

const helperBits = 0
