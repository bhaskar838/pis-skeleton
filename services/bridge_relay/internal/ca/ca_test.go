package ca_test

import (
	"context"
	"crypto"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/rsa"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"errors"
	"math/big"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/service/kms"
	"github.com/aws/aws-sdk-go-v2/service/kms/types"
	"github.com/google/uuid"

	"dcs-pis.app/bridge/relay/internal/ca"
	"dcs-pis.app/bridge/relay/internal/identity"
)

const day = 24 * time.Hour

func key(t *testing.T, curve elliptic.Curve) *ecdsa.PrivateKey {
	t.Helper()
	made, err := ecdsa.GenerateKey(curve, rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	return made
}

func request(t *testing.T, signer crypto.Signer) []byte {
	t.Helper()
	der, err := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{
		Subject: pkix.Name{CommonName: "administrator"}, DNSNames: []string{"relay.example"},
	}, signer)
	if err != nil {
		t.Fatal(err)
	}
	return der
}

func dev(t *testing.T) *ca.Authority {
	t.Helper()
	authority, err := ca.Dev(t.TempDir(), []string{"localhost", "127.0.0.1"})
	if err != nil {
		t.Fatal(err)
	}
	return authority
}

func TestWhatACertificateSays(t *testing.T) {
	authority, agentKey := dev(t), key(t, elliptic.P256())
	who := identity.Agent{Org: uuid.New(), ID: uuid.New()}
	issued, err := authority.Issue(request(t, agentKey), who, 30*day)
	if err != nil {
		t.Fatal(err)
	}
	cert, err := x509.ParseCertificate(issued.ChainDER[0])
	if err != nil {
		t.Fatal(err)
	}
	if _, err := cert.Verify(x509.VerifyOptions{
		Roots: authority.Pool(), KeyUsages: []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth},
	}); err != nil {
		t.Errorf("not an agent's: %v", err)
	}
	if _, err := cert.Verify(x509.VerifyOptions{
		Roots: authority.Pool(), KeyUsages: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}); err == nil {
		t.Error("an agent could pose as a server")
	}
	if got, err := identity.FromCertificate(cert); err != nil || got != who {
		t.Errorf("names %+v, %v", got, err)
	}
	// nothing the request asked for is in it
	if cert.Subject.CommonName != who.ID.String() || len(cert.DNSNames) != 0 || cert.IsCA {
		t.Errorf("subject %s, names %v, CA %v", cert.Subject, cert.DNSNames, cert.IsCA)
	}
	if !agentKey.PublicKey.Equal(cert.PublicKey) || len(issued.ChainDER) != 2 || len(issued.Fingerprint) != 32 {
		t.Error("another key, or an incomplete chain")
	}
	if left := time.Until(cert.NotAfter); left > 30*day || left < 30*day-time.Minute || !cert.NotAfter.Equal(issued.NotAfter) {
		t.Errorf("lasts %s", left)
	}
}

func TestACertificateNeverOutlivesTheCA(t *testing.T) {
	issued, err := dev(t).Issue(request(t, key(t, elliptic.P256())), identity.Agent{Org: uuid.New(), ID: uuid.New()}, 100*365*day)
	if err != nil {
		t.Fatal(err)
	}
	if time.Until(issued.NotAfter) > 10*365*day {
		t.Errorf("lasts until %s", issued.NotAfter)
	}
}

func TestRequestsThatAreRefused(t *testing.T) {
	weak, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	good := request(t, key(t, elliptic.P256()))
	forged := append([]byte(nil), good...)
	forged[len(forged)-1] ^= 1 // the signature: nobody showed they hold the key
	for name, der := range map[string][]byte{
		"RSA": request(t, weak), "P-384": request(t, key(t, elliptic.P384())), "forged": forged, "not one": []byte("x"),
		"more after it": append(append([]byte(nil), good...), 0),
	} {
		if _, err := dev(t).Issue(der, identity.Agent{}, day); !errors.Is(err, ca.ErrRequest) {
			t.Errorf("%s: %v", name, err)
		}
	}
	if _, err := ca.CheckRequest(good); err != nil {
		t.Error(err)
	}
}

func TestADevelopmentCAIsMadeOnce(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "new")
	for range 2 {
		if _, err := ca.Dev(dir, []string{"localhost", "127.0.0.1"}); err != nil {
			t.Fatal(err)
		}
	}
	first, err := os.ReadFile(filepath.Join(dir, ca.DevCAFile))
	if err != nil {
		t.Fatal(err)
	}
	if _, err = ca.Dev(dir, nil); err != nil {
		t.Fatal(err)
	}
	if again, _ := os.ReadFile(filepath.Join(dir, ca.DevCAFile)); string(again) != string(first) {
		t.Error("made again: every paired agent of the stack would be refused")
	}
	info, err := os.Stat(filepath.Join(dir, ca.DevServerKey))
	if err != nil || info.Mode().Perm() != 0o600 {
		t.Errorf("%v, %v", info.Mode(), err)
	}
}

func TestChainsAreReadStrictly(t *testing.T) {
	dir := t.TempDir()
	if _, err := ca.Dev(dir, nil); err != nil {
		t.Fatal(err)
	}
	if _, err := ca.ReadChain(filepath.Join(dir, ca.DevServerKey)); err == nil {
		t.Error("a key was read as a chain")
	}
	empty := filepath.Join(dir, "empty.pem")
	if err := os.WriteFile(empty, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{empty, filepath.Join(dir, "missing.pem")} {
		if _, err := ca.ReadChain(path); err == nil {
			t.Errorf("%s was read", path)
		}
	}
}

func TestAnAuthorityNeedsItsOwnKeyAndTheRightToSign(t *testing.T) {
	dir := t.TempDir()
	if _, err := ca.Dev(dir, nil); err != nil {
		t.Fatal(err)
	}
	chain, err := ca.ReadChain(filepath.Join(dir, ca.DevCAFile))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := ca.New(key(t, elliptic.P256()), chain); err == nil {
		t.Error("another key was taken")
	}
	leafKey := key(t, elliptic.P256())
	leaf := &x509.Certificate{SerialNumber: big.NewInt(9), NotAfter: time.Now().Add(time.Hour)}
	der, err := x509.CreateCertificate(rand.Reader, leaf, leaf, leafKey.Public(), leafKey)
	if err != nil {
		t.Fatal(err)
	}
	cert, err := x509.ParseCertificate(der)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := ca.New(leafKey, []*x509.Certificate{cert}); err == nil {
		t.Error("a certificate that may not sign was taken")
	}
	if _, err := ca.New(leafKey, nil); err == nil {
		t.Error("no certificate was taken")
	}
}

// fakeKMS signs as AWS KMS does: a digest, by key ID, DER back.
type fakeKMS struct {
	key   crypto.Signer
	usage types.KeyUsageType
	fail  error
}

func (f *fakeKMS) GetPublicKey(_ context.Context, in *kms.GetPublicKeyInput, _ ...func(*kms.Options)) (
	*kms.GetPublicKeyOutput, error,
) {
	if *in.KeyId != "alias/bridge" {
		return nil, errors.New("NotFoundException")
	}
	der, err := x509.MarshalPKIXPublicKey(f.key.Public())
	return &kms.GetPublicKeyOutput{PublicKey: der, KeyUsage: f.usage}, err
}

func (f *fakeKMS) Sign(_ context.Context, in *kms.SignInput, _ ...func(*kms.Options)) (*kms.SignOutput, error) {
	if f.fail != nil {
		return nil, f.fail
	}
	if in.MessageType != types.MessageTypeDigest || in.SigningAlgorithm != types.SigningAlgorithmSpecEcdsaSha256 {
		return nil, errors.New("ValidationException")
	}
	signature, err := f.key.Sign(rand.Reader, in.Message, crypto.SHA256)
	return &kms.SignOutput{Signature: signature}, err
}

func TestTheProductionCAsKeyStaysInKMS(t *testing.T) {
	dir := t.TempDir()
	if _, err := ca.Dev(dir, nil); err != nil {
		t.Fatal(err)
	}
	chain, err := ca.ReadChain(filepath.Join(dir, ca.DevCAFile))
	if err != nil {
		t.Fatal(err)
	}
	text, err := os.ReadFile(filepath.Join(dir, "bridge-ca.key"))
	if err != nil {
		t.Fatal(err)
	}
	block, _ := pem.Decode(text)
	parsed, err := x509.ParsePKCS8PrivateKey(block.Bytes)
	if err != nil {
		t.Fatal(err)
	}
	client := &fakeKMS{key: parsed.(crypto.Signer), usage: types.KeyUsageTypeSignVerify}
	signer, err := ca.NewKMSSigner(t.Context(), client, "alias/bridge")
	if err != nil {
		t.Fatal(err)
	}
	authority, err := ca.New(signer, chain)
	if err != nil {
		t.Fatal(err)
	}
	who := identity.Agent{Org: uuid.New(), ID: uuid.New()}
	issued, err := authority.Issue(request(t, key(t, elliptic.P256())), who, day)
	if err != nil {
		t.Fatal(err)
	}
	cert, err := x509.ParseCertificate(issued.ChainDER[0])
	if err != nil {
		t.Fatal(err)
	}
	if err := cert.CheckSignatureFrom(chain[0]); err != nil {
		t.Error(err)
	}
	if _, err := signer.Sign(rand.Reader, make([]byte, 48), crypto.SHA384); err == nil {
		t.Error("signed another kind of digest")
	}
	client.fail = errors.New("ThrottlingException")
	if _, err := authority.Issue(request(t, key(t, elliptic.P256())), who, day); err == nil {
		t.Error("issued without a signature")
	}
	if _, err := ca.NewKMSSigner(t.Context(), client, "alias/other"); err == nil {
		t.Error("an unknown key was taken")
	}
	client.usage = types.KeyUsageTypeKeyAgreement
	if _, err := ca.NewKMSSigner(t.Context(), client, "alias/bridge"); err == nil {
		t.Error("a key that does not sign was taken")
	}
}
