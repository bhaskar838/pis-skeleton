// Package vault keeps what the agent must not lose or show on the client's machine (ADR-0161 §2): its private key, the
// passwords the owner typed and the key of the spool. Every file in it is sealed with one key, which the operating
// system protects: Windows by DPAPI for the service's own account, Linux by a file only the service's user can read.
package vault

import (
	"crypto/aes"
	"crypto/cipher"
	"crypto/hkdf"
	"crypto/rand"
	"crypto/sha256"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"time"
)

const (
	keyFile   = "vault.key"
	keySize   = 32
	header    = "DCSB1\n" // of a sealed file: its format, version 1
	extension = ".sealed"
)

// ErrNotOurs is a key this machine or this account cannot open: the folder was copied here, or the service's account
// was changed. What it sealed is lost.
var ErrNotOurs = errors.New("the vault's key was made on another machine or for another account")

// errDamaged is a sealed file that is not as it was written.
var errDamaged = errors.New("a sealed file is damaged")

// Vault is a folder of sealed files.
type Vault struct {
	dir string
	key []byte
}

// Folder makes dir, for this account and the machine's administrators alone.
func Folder(dir string) error {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	return lockFolder(dir)
}

// Open opens the vault in dir, and makes it the first time.
func Open(dir string) (*Vault, error) {
	if err := Folder(dir); err != nil {
		return nil, err
	}
	path := filepath.Join(dir, keyFile)
	kept, err := os.ReadFile(path) //nolint:gosec // the agent's own folder
	if errors.Is(err, fs.ErrNotExist) {
		key := make([]byte, keySize)
		if _, err := rand.Read(key); err != nil {
			return nil, err
		}
		if kept, err = protect(key); err != nil {
			return nil, fmt.Errorf("the vault's key cannot be protected: %w", err)
		}
		if err := Replace(path, kept); err != nil {
			return nil, err
		}
		return &Vault{dir: dir, key: key}, nil
	} else if err != nil {
		return nil, err
	}
	if err := private(path); err != nil {
		return nil, err
	}
	key, err := unprotect(kept)
	if err != nil {
		return nil, err
	}
	if len(key) != keySize {
		return nil, ErrNotOurs
	}
	return &Vault{dir: dir, key: key}, nil
}

// SetAside moves a vault that cannot be opened into a folder beside its files, so that a new one can be made. Nothing is
// deleted: it opens again where it was made.
func SetAside(dir string, now time.Time) (string, error) {
	aside := filepath.Join(dir, "unreadable-"+now.UTC().Format("20060102-150405"))
	if err := os.Mkdir(aside, 0o700); err != nil {
		return "", err
	}
	names, err := os.ReadDir(dir)
	if err != nil {
		return "", err
	}
	for _, name := range names {
		if name.Name() == keyFile || strings.HasSuffix(name.Name(), extension) {
			if err := os.Rename(filepath.Join(dir, name.Name()), filepath.Join(aside, name.Name())); err != nil {
				return "", err
			}
		}
	}
	return aside, nil
}

// Derive is a key for one purpose, always the same for this vault.
func (v *Vault) Derive(purpose string) ([]byte, error) {
	return hkdf.Key(sha256.New, v.key, nil, "dcs-bridge "+purpose, keySize)
}

func (v *Vault) aead(name string) (cipher.AEAD, error) {
	key, err := v.Derive("file " + name)
	if err != nil {
		return nil, err
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, err
	}
	return cipher.NewGCMWithRandomNonce(block)
}

func (v *Vault) path(name string) string { return filepath.Join(v.dir, name+extension) }

// Write seals data as name: the whole of it, or what was there stays.
func (v *Vault) Write(name string, data []byte) error {
	aead, err := v.aead(name)
	if err != nil {
		return err
	}
	sealed := aead.Seal([]byte(header), nil, data, []byte(name)) //nolint:gosec // G407: this AEAD makes its own nonce
	return Replace(v.path(name), sealed)
}

// Read opens name: fs.ErrNotExist when it was never written.
func (v *Vault) Read(name string) ([]byte, error) {
	sealed, err := os.ReadFile(v.path(name))
	if err != nil {
		return nil, err
	}
	aead, err := v.aead(name)
	if err != nil {
		return nil, err
	}
	rest, ok := strings.CutPrefix(string(sealed), header)
	if !ok {
		return nil, fmt.Errorf("%s: %w", name, errDamaged)
	}
	data, err := aead.Open(nil, nil, []byte(rest), []byte(name))
	if err != nil {
		return nil, fmt.Errorf("%s: %w", name, errDamaged)
	}
	return data, nil
}

// Names are the sealed files whose names begin with prefix.
func (v *Vault) Names(prefix string) ([]string, error) {
	files, err := os.ReadDir(v.dir)
	if err != nil {
		return nil, err
	}
	var names []string
	for _, file := range files {
		if name, sealed := strings.CutSuffix(file.Name(), extension); sealed && strings.HasPrefix(name, prefix) {
			names = append(names, name)
		}
	}
	return names, nil
}

// Remove deletes name, if it is there.
func (v *Vault) Remove(name string) error {
	if err := os.Remove(v.path(name)); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	return nil
}

// Replace writes a file so that a power cut leaves the old one or the new one, never half of either.
func Replace(path string, data []byte) error {
	next, err := os.CreateTemp(filepath.Dir(path), ".next-*") // 0600
	if err != nil {
		return err
	}
	defer os.Remove(next.Name()) //nolint:errcheck // gone once it is renamed
	_, err = next.Write(data)
	if err == nil {
		err = next.Sync()
	}
	if closed := next.Close(); err == nil {
		err = closed
	}
	if err != nil {
		return err
	}
	if err := os.Rename(next.Name(), path); err != nil {
		return err
	}
	return syncFolder(filepath.Dir(path))
}
