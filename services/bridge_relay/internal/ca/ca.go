// Package ca issues the agents' certificates. The key is a crypto.Signer: an AWS KMS key in staging and production,
// which never leaves KMS, and a file on a developer's machine or in CI (plan D5).
package ca

import (
	"crypto"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"crypto/x509/pkix"
	"errors"
	"fmt"
	"math/big"
	"net/url"
	"time"

	"dcs-pis.app/bridge/relay/internal/identity"
)

// Backdate allows for clocks that differ a little between the replicas that check a certificate.
const backdate = 5 * time.Minute

// ErrRequest is a certificate request this authority does not sign.
var ErrRequest = errors.New("not a request for a P-256 key signed by that key")

// Authority signs with one CA certificate's key.
type Authority struct {
	signer crypto.Signer
	chain  []*x509.Certificate // the signing CA first, then up to the root
	now    func() time.Time
}

// Issued is a certificate as the agent gets it and as the Control DB remembers it.
type Issued struct {
	ChainDER    [][]byte
	Fingerprint []byte // SHA-256 of the agent's certificate
	NotAfter    time.Time
}

// New checks that the chain's first certificate is a CA whose key signer holds.
func New(signer crypto.Signer, chain []*x509.Certificate) (*Authority, error) {
	if len(chain) == 0 || len(chain) > 3 {
		return nil, errors.New("the agent CA needs its certificate, and at most two above it")
	}
	issuer := chain[0]
	if !issuer.IsCA || issuer.KeyUsage&x509.KeyUsageCertSign == 0 {
		return nil, errors.New("the agent CA's certificate may not sign certificates")
	}
	public, ok := signer.Public().(*ecdsa.PublicKey)
	if !ok || !public.Equal(issuer.PublicKey) {
		return nil, errors.New("the agent CA's key is not its certificate's")
	}
	return &Authority{signer: signer, chain: chain, now: time.Now}, nil
}

// Pool holds the CA that signs agents: only its certificates are an agent's.
func (a *Authority) Pool() *x509.CertPool {
	pool := x509.NewCertPool()
	pool.AddCert(a.chain[0])
	return pool
}

// CheckRequest reads a PKCS#10 request: a P-256 key, and a signature that shows the sender holds it. What the request
// says about its subject is ignored.
func CheckRequest(der []byte) (*ecdsa.PublicKey, error) {
	request, err := x509.ParseCertificateRequest(der)
	if err != nil {
		return nil, ErrRequest
	}
	public, ok := request.PublicKey.(*ecdsa.PublicKey)
	if !ok || public.Curve != elliptic.P256() || request.CheckSignature() != nil {
		return nil, ErrRequest
	}
	return public, nil
}

// Issue signs a certificate for who, for life or until the CA's own end.
func (a *Authority) Issue(requestDER []byte, who identity.Agent, life time.Duration) (Issued, error) {
	public, err := CheckRequest(requestDER)
	if err != nil {
		return Issued{}, err
	}
	serial, err := rand.Int(rand.Reader, new(big.Int).Lsh(big.NewInt(1), 127))
	if err != nil {
		return Issued{}, fmt.Errorf("no serial number: %w", err)
	}
	now := a.now().UTC().Truncate(time.Second)
	notAfter := now.Add(life)
	if limit := a.chain[0].NotAfter; notAfter.After(limit) {
		notAfter = limit
	}
	if !notAfter.After(now) {
		return Issued{}, errors.New("the agent CA's certificate has expired")
	}
	template := &x509.Certificate{
		SerialNumber:          serial.Add(serial, big.NewInt(1)),
		Subject:               pkix.Name{CommonName: who.ID.String()},
		URIs:                  []*url.URL{who.URI()},
		NotBefore:             now.Add(-backdate),
		NotAfter:              notAfter,
		KeyUsage:              x509.KeyUsageDigitalSignature,
		ExtKeyUsage:           []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth},
		BasicConstraintsValid: true,
	}
	der, err := x509.CreateCertificate(rand.Reader, template, a.chain[0], public, a.signer)
	if err != nil {
		return Issued{}, fmt.Errorf("the agent CA did not sign: %w", err)
	}
	issued := Issued{ChainDER: [][]byte{der}, Fingerprint: Fingerprint(der), NotAfter: notAfter}
	for _, above := range a.chain {
		issued.ChainDER = append(issued.ChainDER, above.Raw)
	}
	return issued, nil
}

// Fingerprint is how the Control DB remembers a certificate.
func Fingerprint(der []byte) []byte {
	sum := sha256.Sum256(der)
	return sum[:]
}
