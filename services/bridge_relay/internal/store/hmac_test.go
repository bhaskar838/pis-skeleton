package store

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"net/netip"
	"os"
	"testing"
)

func TestACodesHMACIsControlAPIs(t *testing.T) {
	text, err := os.ReadFile("../../../../contracts/examples/bridge/pairing.json")
	if err != nil {
		t.Fatal(err)
	}
	var examples struct {
		Prefix, Key string
		Codes       []struct {
			Code string
			HMAC string `json:"hmac_sha256"`
		}
	}
	if err := json.Unmarshal(text, &examples); err != nil {
		t.Fatal(err)
	}
	if examples.Prefix != codePrefix || len(examples.Codes) == 0 {
		t.Fatalf("prefix %q, %d codes", examples.Prefix, len(examples.Codes))
	}
	for _, e := range examples.Codes {
		if got := hex.EncodeToString(CodeHMAC([]byte(examples.Key), e.Code)); got != e.HMAC {
			t.Errorf("%s: %s", e.Code, got)
		}
	}
}

func TestOneCustomerIsOneAddress(t *testing.T) {
	same := func(a, b string) bool {
		key := []byte("k")
		return bytes.Equal(AddressHMAC(key, netip.MustParseAddr(a)), AddressHMAC(key, netip.MustParseAddr(b)))
	}
	if !same("203.0.113.7", "::ffff:203.0.113.7") || same("203.0.113.7", "203.0.113.8") {
		t.Error("IPv4 is told apart address by address, however it is written")
	}
	if !same("2001:db8:1:2::1", "2001:db8:1:2:ffff::9") || same("2001:db8:1:2::1", "2001:db8:1:3::1") {
		t.Error("IPv6 is told apart by its /64")
	}
}

func TestTextIsCleaned(t *testing.T) {
	if got := (Machine{Hostname: "PC\x00-1\r\n", OSVersion: "\x07"}).clean(); got.Hostname != "PC-1" || got.OSVersion != "" {
		t.Errorf("%+v", got)
	}
	if got := cleanResources([]Resource{{Label: "\t"}}); got[0].Label != "unnamed" {
		t.Errorf("%+v", got)
	}
	if text, _ := json.Marshal(cleanResources(nil)); string(text) != "[]" {
		t.Errorf("no resources are written %s", text)
	}
}
