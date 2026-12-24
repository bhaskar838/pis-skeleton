// Package update replaces the agent with a release DCS signed, and goes back to the one before when the release does not
// connect (plan D7, ADR-0169).
//
// The program the installer put on the machine stays as it is: its administrator owns it, and the agent's own account
// cannot write there. It is the Keeper. It starts the agent (its own program again, or a release in the agent's folder),
// and it alone decides which: before every start it checks the release's signature with the keys built into it, and the
// program's hash. The agent that runs (Updater) follows what DCS offers: it checks the release, downloads it, waits for a
// good moment and asks the keeper to change over.
package update

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"errors"
	"fmt"
	"strings"

	"google.golang.org/protobuf/proto"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// Keys are the public keys releases are signed with: the one in use and the next, as "id=key,id=key", a key being
// base64 of its DER (SubjectPublicKeyInfo). A release's build sets them. Without them no update is taken.
var Keys string

// Trust are the keys by their IDs.
type Trust map[string]*ecdsa.PublicKey

// ParseKeys reads Keys.
func ParseKeys(text string) (Trust, error) {
	trust := Trust{}
	for _, one := range strings.FieldsFunc(text, func(r rune) bool { return r == ',' }) {
		id, encoded, _ := strings.Cut(one, "=")
		der, err := base64.StdEncoding.DecodeString(encoded)
		if err != nil {
			return nil, fmt.Errorf("the update key %q is not base64", id)
		}
		parsed, err := x509.ParsePKIXPublicKey(der)
		if err != nil {
			return nil, fmt.Errorf("the update key %q cannot be read", id)
		}
		key, ok := parsed.(*ecdsa.PublicKey)
		if !ok || key.Curve != elliptic.P256() {
			return nil, fmt.Errorf("the update key %q is not an ECDSA key on P-256", id)
		}
		trust[id] = key
	}
	return trust, nil
}

// ErrSignature is a release that no key built into this program signed.
var ErrSignature = errors.New("the release is not signed by a key this program knows")

// Open reads a release's manifest, once its signature is found good.
func (t Trust) Open(offer *bridgev1.UpdateOffer) (*bridgev1.ReleaseManifest, error) {
	key, sum := t[offer.GetKeyId()], sha256.Sum256(offer.GetManifest())
	if key == nil || !ecdsa.VerifyASN1(key, sum[:], offer.GetSignature()) {
		return nil, ErrSignature
	}
	return read(offer)
}

// read is the manifest as it says it is.
func read(offer *bridgev1.UpdateOffer) (*bridgev1.ReleaseManifest, error) {
	manifest := &bridgev1.ReleaseManifest{}
	if err := proto.Unmarshal(offer.GetManifest(), manifest); err != nil {
		return nil, errors.New("the release's manifest cannot be read")
	}
	if err := protocol.Check(manifest); err != nil {
		return nil, fmt.Errorf("the release's manifest breaks the protocol: %w", err)
	}
	return manifest, nil
}
