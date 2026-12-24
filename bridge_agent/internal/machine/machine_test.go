package machine

import (
	"strings"
	"testing"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

func TestThisMachineFitsTheProtocol(t *testing.T) {
	host := Host()
	if err := protocol.Check(&bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_Hello{Hello: &bridgev1.Hello{
		AgentVersion: "1.0.0", Host: host, Inventory: &bridgev1.Inventory{},
	}}}); err != nil {
		t.Errorf("%v: %v", host, err)
	}
	if host.GetOsVersion() == "" {
		t.Error("no version")
	}
}

func TestNamesAreCleaned(t *testing.T) {
	for given, want := range map[string]string{
		" ACCOUNTS-PC\r\n": "ACCOUNTS-PC",
		"लेखा-पीसी":        "लेखा-पीसी",
		"a\xffb\x00c":      "abc",
		"\x1b[31mred":      "[31mred",
		"":                 "",
	} {
		if got := clean(given, 20); got != want {
			t.Errorf("%q: %q", given, got)
		}
	}
	if got := clean(strings.Repeat("ж", 300), maxHostname); len([]rune(got)) != maxHostname {
		t.Errorf("%d characters", len([]rune(got)))
	}
}
