//go:build !windows

package throttle

// Gently and Cap do nothing here: systemd holds the service to its unit's CPUQuota, Nice and IOSchedulingClass
// (packaging/systemd), which its administrator can change and the service itself cannot.

// Gently has everyone else on this machine served first.
func Gently() error { return nil }

// Cap is the most of the machine's processors this process may use, in per cent.
func Cap(uint32) error { return nil }
