package lan

import (
	"errors"
	"net/netip"
	"testing"
	"time"
)

func TestTheOfficesOwnNetwork(t *testing.T) {
	for address, want := range map[string]bool{
		"127.0.0.1": true, "::1": true, "10.1.2.3": true, "172.20.0.1": true, "192.168.0.9": true, "fd00::1": true, "fe80::1": true,
		"169.254.9.9": true, "100.100.1.1": true, "::ffff:10.0.0.1": true,
		"8.8.8.8": false, "172.32.0.1": false, "100.128.0.1": false, "2606:4700::1111": false, "0.0.0.0": false, "::ffff:8.8.8.8": false,
	} {
		if Near(netip.MustParseAddr(address)) != want {
			t.Errorf("%s", address)
		}
	}
}

func TestWhatAnOwnerTypes(t *testing.T) {
	for computer, want := range map[string]error{
		"localhost": nil, "ACCOUNTS-PC": nil, "db_1.office.example": nil, "192.168.1.5": nil, "fe80::1": nil,
		"203.0.113.9": ErrFar, "2606:4700::1111": ErrFar,
		"": ErrName, "two words": ErrName, "http://pc": ErrName, "pc:5432": ErrName, `\\server\share`: ErrName, "-pc": ErrName,
	} {
		if err := Check(computer); !errors.Is(err, want) {
			t.Errorf("%q: %v", computer, err)
		}
	}
}

func TestFarAwayIsNotCalled(t *testing.T) {
	conn, err := Dialer(time.Second).DialContext(t.Context(), "tcp", "203.0.113.9:5432")
	if !errors.Is(err, ErrFar) {
		t.Errorf("%v", err)
	}
	if conn != nil {
		_ = conn.Close()
	}
}
