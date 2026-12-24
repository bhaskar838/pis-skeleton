// Package machine says which machine this is, for DCS to show its owner.
package machine

import (
	"os"
	"runtime"
	"strings"
	"unicode"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	maxHostname = 253
	maxVersion  = 100
)

var (
	systems = map[string]bridgev1.OperatingSystem{
		"windows": bridgev1.OperatingSystem_OPERATING_SYSTEM_WINDOWS,
		"linux":   bridgev1.OperatingSystem_OPERATING_SYSTEM_LINUX,
	}
	architectures = map[string]bridgev1.Architecture{
		"amd64": bridgev1.Architecture_ARCHITECTURE_AMD64,
		"arm64": bridgev1.Architecture_ARCHITECTURE_ARM64,
	}
)

// Host is this machine, in the protocol's words.
func Host() *bridgev1.Host {
	hostname, err := os.Hostname()
	if err != nil {
		hostname = ""
	}
	if hostname = clean(hostname, maxHostname); hostname == "" {
		hostname = "unknown"
	}
	return &bridgev1.Host{
		Hostname: hostname, Os: systems[runtime.GOOS], Architecture: architectures[runtime.GOARCH],
		OsVersion: clean(version(), maxVersion),
	}
}

// clean keeps a name a person can read, and no longer than the protocol takes.
func clean(text string, most int) string {
	kept := []rune(strings.TrimSpace(strings.Map(func(r rune) rune {
		if r == unicode.ReplacementChar || !unicode.IsPrint(r) {
			return -1
		}
		return r
	}, strings.ToValidUTF8(text, ""))))
	return string(kept[:min(len(kept), most)])
}
