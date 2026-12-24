//go:build !windows

package machine

import "testing"

func TestTheDistributionsName(t *testing.T) {
	for release, want := range map[string]string{
		"NAME=\"Ubuntu\"\nPRETTY_NAME=\"Ubuntu 24.04.1 LTS\"\n": "Ubuntu 24.04.1 LTS",
		"PRETTY_NAME=Alpine\n":     "Alpine",
		"PRETTY_NAME='Void Linux'": "Void Linux",
		"NAME=x\n":                 "",
	} {
		if got := prettyName(release); got != want {
			t.Errorf("%q: %q", release, got)
		}
	}
}
