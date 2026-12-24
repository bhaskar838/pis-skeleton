package store

import (
	"crypto/hmac"
	"crypto/sha256"
	"net/netip"
)

const (
	codePrefix    = "dcs:v1:bridge-pairing-code|" // control_api.bridge.CODE_INFO
	addressPrefix = "dcs:v1:bridge-pairing-address|"
)

func keyed(key []byte, prefix, value string) []byte {
	mac := hmac.New(sha256.New, key)
	mac.Write([]byte(prefix + value))
	return mac.Sum(nil)
}

// CodeHMAC is what the Control DB keeps of a pairing code (contracts/examples/bridge/pairing.json).
func CodeHMAC(key []byte, code string) []byte { return keyed(key, codePrefix, code) }

// AddressHMAC is what it keeps of an address that tries codes. An IPv6 network of 64 bits counts as one address: one
// customer has all of it.
func AddressHMAC(key []byte, address netip.Addr) []byte {
	address = address.Unmap().WithZone("")
	if address.Is6() {
		if network, err := address.Prefix(64); err == nil {
			address = network.Addr()
		}
	}
	return keyed(key, addressPrefix, address.String())
}
