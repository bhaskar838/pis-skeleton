package main

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"math/big"
	"testing"
)

// What an old SQL Server shows is read by this program (its go:debug line), which Go itself would refuse.
func TestACertificateWithANegativeNumberIsRead(t *testing.T) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	about := &x509.Certificate{SerialNumber: big.NewInt(0x5a5a5a5a)}
	made, err := x509.CreateCertificate(rand.Reader, about, about, key.Public(), key)
	if err != nil {
		t.Fatal(err)
	}
	made = bytes.Replace(made, []byte{0x5a, 0x5a, 0x5a, 0x5a}, []byte{0xda, 0x5a, 0x5a, 0x5a}, 1)
	if is, err := x509.ParseCertificate(made); err != nil || is.SerialNumber.Sign() >= 0 {
		t.Errorf("%v", err)
	}
	t.Setenv("GODEBUG", "x509negativeserial=0")
	if _, err := x509.ParseCertificate(made); err == nil {
		t.Error("its number is not negative")
	}
}
