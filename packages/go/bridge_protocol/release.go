package protocol

import (
	"cmp"
	"crypto/sha256"
	"encoding/binary"
	"strings"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// CompareVersions orders two versions as semver does: negative when a comes before b. Both are as the contract's
// pattern has them. control-api orders them alike (contracts/examples/bridge/releases.json).
func CompareVersions(a, b string) int {
	aNumbers, aPre, _ := strings.Cut(a, "-")
	bNumbers, bPre, _ := strings.Cut(b, "-")
	if order := comparePart(strings.Split(aNumbers, "."), strings.Split(bNumbers, ".")); order != 0 {
		return order
	}
	switch {
	case aPre == bPre:
		return 0
	case aPre == "": // 1.2.0 comes after 1.2.0-rc.1
		return 1
	case bPre == "":
		return -1
	}
	return comparePart(strings.Split(aPre, "."), strings.Split(bPre, "."))
}

func comparePart(a, b []string) int {
	for i := range min(len(a), len(b)) {
		aNumber, bNumber := number(a[i]), number(b[i])
		order := strings.Compare(a[i], b[i])
		switch {
		case aNumber != "" && bNumber != "":
			order = cmp.Or(cmp.Compare(len(aNumber), len(bNumber)), strings.Compare(aNumber, bNumber))
		case aNumber != "": // a number comes before a word
			order = -1
		case bNumber != "":
			order = 1
		}
		if order != 0 {
			return order
		}
	}
	return cmp.Compare(len(a), len(b))
}

// number is a part that is one, without the zeros before it; "" for any other part.
func number(part string) string {
	if part == "" || strings.Trim(part, "0123456789") != "" {
		return ""
	}
	return cmp.Or(strings.TrimLeft(part, "0"), "0")
}

// ReleaseFor is the release's file for a machine whose agent is at version: nil when it is not newer, may not replace
// that version, or has none for the machine.
func ReleaseFor(
	release *bridgev1.ReleaseManifest, version string, os bridgev1.OperatingSystem, architecture bridgev1.Architecture,
) *bridgev1.ReleaseFile {
	if CompareVersions(release.GetVersion(), version) <= 0 || CompareVersions(version, release.GetReplacesFrom()) < 0 {
		return nil
	}
	for _, file := range release.GetFiles() {
		if file.GetOs() == os && file.GetArchitecture() == architecture {
			return file
		}
	}
	return nil
}

// RolloutPlace is where an agent stands in a release's rollout, from 0 to 99: at 5%, the agents below 5 are offered it.
// Raising the percentage only adds agents, and each release begins with others.
func RolloutPlace(version string, agent [16]byte) uint32 {
	sum := sha256.Sum256(append([]byte(version+"|"), agent[:]...))
	return binary.BigEndian.Uint32(sum[:4]) % 100
}
