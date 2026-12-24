package protocol_test

import (
	"encoding/hex"
	"encoding/json"
	"os"
	"strings"
	"testing"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// control-api answers alike (control_api/tests/test_bridge_releases_unit.py reads the same file).
type releaseExamples struct {
	Ascending []string    `json:"ascending"`
	Same      [][2]string `json:"same"`
	Release   struct {
		Version      string      `json:"version"`
		ReplacesFrom string      `json:"replaces_from"`
		Files        [][2]string `json:"files"`
	} `json:"release"`
	Suits []struct {
		About        string `json:"about"`
		Version      string `json:"version"`
		OS           string `json:"os"`
		Architecture string `json:"architecture"`
		Suits        bool   `json:"suits"`
	} `json:"suits"`
	Places []struct {
		Version string `json:"version"`
		Agent   string `json:"agent"`
		Place   uint32 `json:"place"`
	} `json:"places"`
}

var (
	systems = map[string]bridgev1.OperatingSystem{
		"windows": bridgev1.OperatingSystem_OPERATING_SYSTEM_WINDOWS, "linux": bridgev1.OperatingSystem_OPERATING_SYSTEM_LINUX,
	}
	architectures = map[string]bridgev1.Architecture{
		"amd64": bridgev1.Architecture_ARCHITECTURE_AMD64, "arm64": bridgev1.Architecture_ARCHITECTURE_ARM64,
	}
)

func releases(t *testing.T) releaseExamples {
	t.Helper()
	text, err := os.ReadFile("../../../contracts/examples/bridge/releases.json")
	if err != nil {
		t.Fatal(err)
	}
	var all releaseExamples
	if err := json.Unmarshal(text, &all); err != nil {
		t.Fatal(err)
	}
	return all
}

func TestVersionsAreOrdered(t *testing.T) {
	all := releases(t)
	for i, a := range all.Ascending {
		for j, b := range all.Ascending {
			want := max(-1, min(1, i-j))
			if got := protocol.CompareVersions(a, b); got != want {
				t.Errorf("%s and %s: %d, want %d", a, b, got, want)
			}
		}
	}
	for _, pair := range all.Same {
		if protocol.CompareVersions(pair[0], pair[1]) != 0 {
			t.Errorf("%s is not %s", pair[0], pair[1])
		}
	}
}

func TestWhichMachineAReleaseIsFor(t *testing.T) {
	all := releases(t)
	release := &bridgev1.ReleaseManifest{Version: all.Release.Version, ReplacesFrom: all.Release.ReplacesFrom}
	for _, file := range all.Release.Files {
		release.Files = append(release.Files, &bridgev1.ReleaseFile{Os: systems[file[0]], Architecture: architectures[file[1]]})
	}
	for _, one := range all.Suits {
		if one.OS == "" {
			one.OS = "windows"
		}
		if one.Architecture == "" {
			one.Architecture = "amd64"
		}
		file := protocol.ReleaseFor(release, one.Version, systems[one.OS], architectures[one.Architecture])
		if (file != nil) != one.Suits {
			t.Errorf("%s: %v", one.About, file)
		} else if file != nil && (file.GetOs() != systems[one.OS] || file.GetArchitecture() != architectures[one.Architecture]) {
			t.Errorf("%s: another machine's file", one.About)
		}
	}
}

func TestAnAgentsPlaceInARollout(t *testing.T) {
	for _, one := range releases(t).Places {
		id, err := hex.DecodeString(strings.ReplaceAll(one.Agent, "-", ""))
		if err != nil {
			t.Fatal(err)
		}
		if got := protocol.RolloutPlace(one.Version, [16]byte(id)); got != one.Place {
			t.Errorf("%s in %s: %d, want %d", one.Agent, one.Version, got, one.Place)
		}
	}
	// a rollout reaches about as many as it says
	reached := 0
	for i := range 10000 {
		if protocol.RolloutPlace("1.2.0", [16]byte{byte(i), byte(i >> 8)}) < 20 {
			reached++
		}
	}
	if reached < 1850 || reached > 2150 {
		t.Errorf("20%% reached %d of 10000", reached)
	}
}
