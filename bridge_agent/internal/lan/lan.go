// Package lan keeps the agent in its office: the software it reads runs on this computer, or in the office's own network.
// What is said on the way there may not be encrypted (P5-Q8).
package lan

import (
	"errors"
	"net"
	"net/netip"
	"regexp"
	"syscall"
	"time"
)

var (
	// ErrFar is an address outside the office.
	ErrFar = errors.New("not on this computer nor in the office's own network")
	// ErrName is neither a computer's name nor an address.
	ErrName = errors.New("not a computer's name or IP address")
)

// carrier is 100.64.0.0/10, which office VPNs use.
var carrier = netip.MustParsePrefix("100.64.0.0/10")

// Near says whether ip is this machine or in the office's own network.
func Near(ip netip.Addr) bool {
	ip = ip.Unmap()
	return ip.IsLoopback() || ip.IsPrivate() || ip.IsLinkLocalUnicast() || carrier.Contains(ip)
}

var hostName = regexp.MustCompile(`^[A-Za-z0-9_]([A-Za-z0-9._-]{0,251}[A-Za-z0-9_])?$`)

// Check says what is wrong with a computer its owner typed: ErrFar or ErrName. Where a name leads is seen when it is used.
func Check(computer string) error {
	if ip, err := netip.ParseAddr(computer); err == nil {
		if !Near(ip) {
			return ErrFar
		}
		return nil
	}
	if !hostName.MatchString(computer) {
		return ErrName
	}
	return nil
}

// Dialer connects to addresses that are near alone, whatever a name was found to be. It gives up after timeout.
func Dialer(timeout time.Duration) *net.Dialer {
	return &net.Dialer{Timeout: timeout, Control: func(_, address string, _ syscall.RawConn) error {
		at, err := netip.ParseAddrPort(address)
		if err != nil {
			return err
		}
		if !Near(at.Addr()) {
			return ErrFar
		}
		return nil
	}}
}
