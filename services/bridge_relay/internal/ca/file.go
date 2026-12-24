package ca

import (
	"crypto"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"errors"
	"fmt"
	"math/big"
	"net"
	"os"
	"path/filepath"
	"time"
)

// The files of a development CA's folder. The relay makes them once; the agents of that machine trust DevCAFile.
const (
	DevCAFile     = "bridge-ca.pem"
	devCAKeyFile  = "bridge-ca.key"
	DevServerFile = "relay.pem"
	DevServerKey  = "relay.key"

	devCALife     = 10 * 365 * 24 * time.Hour
	devServerLife = 825 * 24 * time.Hour
)

// ReadChain reads PEM certificates: the signing CA first, then up to the root.
func ReadChain(path string) ([]*x509.Certificate, error) {
	text, err := os.ReadFile(path) //nolint:gosec // a deployment's own setting
	if err != nil {
		return nil, err
	}
	var chain []*x509.Certificate
	for {
		var block *pem.Block
		block, text = pem.Decode(text)
		if block == nil {
			break
		}
		if block.Type != "CERTIFICATE" {
			return nil, fmt.Errorf("%s holds a %s, not only certificates", filepath.Base(path), block.Type)
		}
		cert, err := x509.ParseCertificate(block.Bytes)
		if err != nil {
			return nil, fmt.Errorf("%s: %w", filepath.Base(path), err)
		}
		chain = append(chain, cert)
	}
	if len(chain) == 0 {
		return nil, fmt.Errorf("%s holds no certificate", filepath.Base(path))
	}
	return chain, nil
}

func readKey(path string) (crypto.Signer, error) {
	text, err := os.ReadFile(path) //nolint:gosec // a deployment's own setting
	if err != nil {
		return nil, err
	}
	block, _ := pem.Decode(text)
	if block == nil {
		return nil, fmt.Errorf("%s holds no key", filepath.Base(path))
	}
	key, err := x509.ParsePKCS8PrivateKey(block.Bytes)
	if err != nil {
		return nil, fmt.Errorf("%s: %w", filepath.Base(path), err)
	}
	signer, ok := key.(*ecdsa.PrivateKey)
	if !ok {
		return nil, fmt.Errorf("%s is not an ECDSA key", filepath.Base(path))
	}
	return signer, nil
}

// Dev opens the CA in dir, for development and CI only. The first time it makes one, and a server certificate for
// names from it.
func Dev(dir string, names []string) (*Authority, error) {
	if _, err := os.Stat(filepath.Join(dir, DevCAFile)); errors.Is(err, os.ErrNotExist) {
		if err := makeDev(dir, names); err != nil {
			return nil, err
		}
	}
	chain, err := ReadChain(filepath.Join(dir, DevCAFile))
	if err != nil {
		return nil, err
	}
	signer, err := readKey(filepath.Join(dir, devCAKeyFile))
	if err != nil {
		return nil, err
	}
	return New(signer, chain)
}

func makeDev(dir string, names []string) error {
	if err := os.MkdirAll(dir, 0o750); err != nil {
		return err
	}
	now := time.Now().UTC().Truncate(time.Second)
	caKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return err
	}
	authority := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: "DCS Bridge development CA"},
		NotBefore:             now.Add(-backdate),
		NotAfter:              now.Add(devCALife),
		KeyUsage:              x509.KeyUsageCertSign | x509.KeyUsageCRLSign,
		BasicConstraintsValid: true,
		IsCA:                  true,
		MaxPathLenZero:        true,
	}
	caDER, err := x509.CreateCertificate(rand.Reader, authority, authority, caKey.Public(), caKey)
	if err != nil {
		return err
	}
	serverKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return err
	}
	server := &x509.Certificate{
		SerialNumber: big.NewInt(2),
		Subject:      pkix.Name{CommonName: "DCS Bridge Relay (development)"},
		NotBefore:    now.Add(-backdate),
		NotAfter:     now.Add(devServerLife),
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	for _, name := range names {
		if ip := net.ParseIP(name); ip != nil {
			server.IPAddresses = append(server.IPAddresses, ip)
		} else {
			server.DNSNames = append(server.DNSNames, name)
		}
	}
	serverDER, err := x509.CreateCertificate(rand.Reader, server, authority, serverKey.Public(), caKey)
	if err != nil {
		return err
	}
	// The CA's certificate last: its presence says the folder is whole.
	if err := writeKey(filepath.Join(dir, devCAKeyFile), caKey); err != nil {
		return err
	}
	if err := writeKey(filepath.Join(dir, DevServerKey), serverKey); err != nil {
		return err
	}
	if err := writePEM(filepath.Join(dir, DevServerFile), "CERTIFICATE", serverDER, 0o644); err != nil {
		return err
	}
	return writePEM(filepath.Join(dir, DevCAFile), "CERTIFICATE", caDER, 0o644)
}

func writeKey(path string, key *ecdsa.PrivateKey) error {
	der, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		return err
	}
	return writePEM(path, "PRIVATE KEY", der, 0o600)
}

func writePEM(path, kind string, der []byte, mode os.FileMode) error {
	return os.WriteFile(path, pem.EncodeToMemory(&pem.Block{Type: kind, Bytes: der}), mode)
}
