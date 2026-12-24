package ca

import (
	"context"
	"crypto"
	"crypto/ecdsa"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"time"

	"github.com/aws/aws-sdk-go-v2/service/kms"
	"github.com/aws/aws-sdk-go-v2/service/kms/types"
)

const kmsTimeout = 10 * time.Second

// KMS is what the signer asks of AWS KMS.
type KMS interface {
	GetPublicKey(context.Context, *kms.GetPublicKeyInput, ...func(*kms.Options)) (*kms.GetPublicKeyOutput, error)
	Sign(context.Context, *kms.SignInput, ...func(*kms.Options)) (*kms.SignOutput, error)
}

type kmsSigner struct {
	client KMS
	keyID  string
	public *ecdsa.PublicKey
}

// NewKMSSigner is a crypto.Signer over an ECC_NIST_P256 SIGN_VERIFY key. Its private half never leaves KMS; the relay's
// role needs kms:GetPublicKey and kms:Sign on that key alone.
func NewKMSSigner(ctx context.Context, client KMS, keyID string) (crypto.Signer, error) {
	ctx, cancel := context.WithTimeout(ctx, kmsTimeout)
	defer cancel()
	out, err := client.GetPublicKey(ctx, &kms.GetPublicKeyInput{KeyId: &keyID})
	if err != nil {
		return nil, fmt.Errorf("the agent CA's KMS key: %w", err)
	}
	parsed, err := x509.ParsePKIXPublicKey(out.PublicKey)
	if err != nil {
		return nil, fmt.Errorf("the agent CA's KMS key: %w", err)
	}
	public, ok := parsed.(*ecdsa.PublicKey)
	if !ok || out.KeyUsage != types.KeyUsageTypeSignVerify {
		return nil, errors.New("the agent CA's KMS key is not an ECDSA signing key")
	}
	return &kmsSigner{client: client, keyID: keyID, public: public}, nil
}

func (s *kmsSigner) Public() crypto.PublicKey { return s.public }

// Sign has no context of its own (crypto.Signer has none), so it brings a timeout.
func (s *kmsSigner) Sign(_ io.Reader, digest []byte, opts crypto.SignerOpts) ([]byte, error) {
	if opts.HashFunc() != crypto.SHA256 {
		return nil, errors.New("the agent CA signs SHA-256 only")
	}
	ctx, cancel := context.WithTimeout(context.Background(), kmsTimeout)
	defer cancel()
	out, err := s.client.Sign(ctx, &kms.SignInput{
		KeyId:            &s.keyID,
		Message:          digest,
		MessageType:      types.MessageTypeDigest,
		SigningAlgorithm: types.SigningAlgorithmSpecEcdsaSha256,
	})
	if err != nil {
		return nil, err
	}
	return out.Signature, nil
}
