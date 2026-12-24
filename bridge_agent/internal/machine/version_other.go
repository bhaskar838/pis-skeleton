//go:build !windows

package machine

import (
	"os"
	"strconv"
	"strings"
)

// version is what the distribution calls itself: "Ubuntu 24.04.1 LTS".
func version() string {
	for _, path := range []string{"/etc/os-release", "/usr/lib/os-release"} {
		if text, err := os.ReadFile(path); err == nil { //nolint:gosec // two fixed paths
			return prettyName(string(text))
		}
	}
	return ""
}

func prettyName(release string) string {
	for line := range strings.Lines(release) {
		if value, ok := strings.CutPrefix(strings.TrimSpace(line), "PRETTY_NAME="); ok {
			if plain, err := strconv.Unquote(value); err == nil {
				return plain
			}
			return strings.Trim(value, `'"`)
		}
	}
	return ""
}
