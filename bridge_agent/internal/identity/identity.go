// Package identity is who this machine is to DCS: a P-256 key made here, which never leaves the machine, and the
// certificate the relay signed for it (ADR-0159 §2).
package identity

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"strings"
	"time"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const file = "identity"

// ErrNotOurs is a certificate that does not fit the key it was asked for, or names no agent.
var ErrNotOurs = errors.New("the certificate is not this machine's")

// Identity is a paired machine's.
type Identity struct {
	AgentID        string
	OrganisationID string // as the certificate says
	Organisation   string // its name, for the local page
	key            *ecdsa.PrivateKey
	chain          [][]byte
	leaf           *x509.Certificate
}

// Request is a new key that waits for its certificate.
type Request struct {
	CSR []byte
	key *ecdsa.PrivateKey
}

// NewRequest makes a key. The relay writes the certificate's names, so the request has none.
func NewRequest() (*Request, error) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, err
	}
	csr, err := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{}, key)
	if err != nil {
		return nil, err
	}
	return &Request{CSR: csr, key: key}, nil
}

// Signed is the request's identity.
func (r *Request) Signed(certificate *bridgev1.Certificate, organisation string) (*Identity, error) {
	return assemble(r.key, certificate.GetChainDer(), organisation)
}

func assemble(key *ecdsa.PrivateKey, chain [][]byte, organisation string) (*Identity, error) {
	if len(chain) == 0 {
		return nil, ErrNotOurs
	}
	leaf, err := x509.ParseCertificate(chain[0])
	if err != nil || !key.PublicKey.Equal(leaf.PublicKey) || len(leaf.URIs) != 1 {
		return nil, ErrNotOurs
	}
	// spiffe://<trust domain>/org/<id>/agent/<id>
	parts := strings.Split(leaf.URIs[0].Path, "/")
	if len(parts) != 5 || parts[1] != "org" || parts[3] != "agent" {
		return nil, ErrNotOurs
	}
	return &Identity{
		AgentID: parts[4], OrganisationID: parts[2], Organisation: organisation, key: key, chain: chain, leaf: leaf,
	}, nil
}

// Certificate is what the machine shows the relay.
func (i *Identity) Certificate() tls.Certificate {
	return tls.Certificate{Certificate: i.chain, PrivateKey: i.key, Leaf: i.leaf}
}

// Ends is when the certificate does. The machine must be paired again if it was off until then.
func (i *Identity) Ends() time.Time { return i.leaf.NotAfter }

// RenewAt leaves the last third of the certificate's life to try in.
func (i *Identity) RenewAt() time.Time {
	return i.leaf.NotAfter.Add(-i.leaf.NotAfter.Sub(i.leaf.NotBefore) / 3)
}

// Files is the vault, for the identity.
type Files interface {
	Read(name string) ([]byte, error)
	Write(name string, data []byte) error
	Remove(name string) error
}

type kept struct {
	Organisation string   `json:"organisation"`
	Key          []byte   `json:"key"` // PKCS#8; the vault seals the file
	Chain        [][]byte `json:"chain"`
}

// Load is the machine's identity, or nil when it is not paired.
func Load(files Files) (*Identity, error) {
	text, err := files.Read(file)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil //nolint:nilnil // not paired
	} else if err != nil {
		return nil, err
	}
	var from kept
	if err := json.Unmarshal(text, &from); err != nil {
		return nil, fmt.Errorf("the identity cannot be read: %w", err)
	}
	key, err := x509.ParsePKCS8PrivateKey(from.Key)
	if err != nil {
		return nil, fmt.Errorf("the identity's key cannot be read: %w", err)
	}
	signer, ok := key.(*ecdsa.PrivateKey)
	if !ok {
		return nil, ErrNotOurs
	}
	return assemble(signer, from.Chain, from.Organisation)
}

// Keep makes i the machine's identity, instead of the last one.
func (i *Identity) Keep(files Files) error {
	key, err := x509.MarshalPKCS8PrivateKey(i.key)
	if err != nil {
		return err
	}
	text, err := json.Marshal(kept{Organisation: i.Organisation, Key: key, Chain: i.chain})
	if err != nil {
		return err
	}
	return files.Write(file, text)
}

// Forget deletes the machine's identity: it is paired with nobody.
func Forget(files Files) error { return files.Remove(file) }
