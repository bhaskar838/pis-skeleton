package update

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"errors"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/timestamppb"

	"dcs-pis.app/bridge/agent/internal/machine"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/protocol/jsonlog"
)

// signer is DCS's release key.
type signer struct {
	t     *testing.T
	id    string
	key   *ecdsa.PrivateKey
	trust Trust
}

func newSigner(t *testing.T) *signer {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	return &signer{t: t, id: "test-1", key: key, trust: Trust{"test-1": &key.PublicKey}}
}

func (s *signer) sign(manifest *bridgev1.ReleaseManifest) *bridgev1.UpdateOffer {
	s.t.Helper()
	text, err := proto.Marshal(manifest)
	if err != nil {
		s.t.Fatal(err)
	}
	sum := sha256.Sum256(text)
	signature, err := ecdsa.SignASN1(rand.Reader, s.key, sum[:])
	if err != nil {
		s.t.Fatal(err)
	}
	return &bridgev1.UpdateOffer{Manifest: text, Signature: signature, KeyId: s.id}
}

// release is one for this machine, whose program is these bytes.
func (s *signer) release(version, program string) (*bridgev1.UpdateOffer, *bridgev1.ReleaseFile) {
	s.t.Helper()
	sum, host := sha256.Sum256([]byte(program)), machine.Host()
	file := &bridgev1.ReleaseFile{
		Os: host.GetOs(), Architecture: host.GetArchitecture(), Sha256: sum[:], SizeBytes: uint64(len(program)),
	}
	return s.sign(&bridgev1.ReleaseManifest{
		Version: version, ReplacesFrom: "1.0.0", ReleasedAt: timestamppb.Now(), Files: []*bridgev1.ReleaseFile{file},
	}), file
}

func (s *signer) folder() *Folder {
	s.t.Helper()
	folder, err := OpenFolder(s.t.TempDir(), s.trust, machine.Host())
	if err != nil {
		s.t.Fatal(err)
	}
	return folder
}

func (s *signer) save(folder *Folder, version, program string) {
	s.t.Helper()
	offer, file := s.release(version, program)
	if err := folder.Save(offer, version, file, strings.NewReader(program)); err != nil {
		s.t.Fatal(err)
	}
}

func quietLog() *slog.Logger { return jsonlog.New(io.Discard, "test", slog.LevelInfo) }

func TestTheKeysOfABuild(t *testing.T) {
	encode := func(curve elliptic.Curve) string {
		key, err := ecdsa.GenerateKey(curve, rand.Reader)
		if err != nil {
			t.Fatal(err)
		}
		der, err := x509.MarshalPKIXPublicKey(&key.PublicKey)
		if err != nil {
			t.Fatal(err)
		}
		return base64.StdEncoding.EncodeToString(der)
	}
	good := encode(elliptic.P256())
	trust, err := ParseKeys("2026-a=" + good + ",2027-a=" + encode(elliptic.P256()))
	if err != nil || len(trust) != 2 || trust["2026-a"] == nil {
		t.Errorf("%v, %v", trust, err)
	}
	if trust, err := ParseKeys(""); err != nil || len(trust) != 0 {
		t.Errorf("no keys: %v, %v", trust, err)
	}
	for _, wrong := range []string{"a", "a=%", "a=AAAA", good, "a=" + encode(elliptic.P384())} {
		if trust, err := ParseKeys(wrong); err == nil {
			t.Errorf("%s: %v", wrong, trust)
		}
	}
}

func TestOnlyWhatDCSSignedIsOpened(t *testing.T) {
	dcs, other := newSigner(t), newSigner(t)
	offer, _ := dcs.release("1.1.0", "program")
	if manifest, err := dcs.trust.Open(offer); err != nil || manifest.GetVersion() != "1.1.0" {
		t.Fatalf("%v, %v", manifest, err)
	}
	changed := proto.CloneOf(offer)
	changed.Manifest = bytes.Replace(changed.GetManifest(), []byte("1.1.0"), []byte("9.1.0"), 1)
	unknown := proto.CloneOf(offer)
	unknown.KeyId = "test-2"
	others, _ := other.release("1.1.0", "program")
	unsigned := proto.CloneOf(offer)
	unsigned.Signature = nil
	for name, wrong := range map[string]*bridgev1.UpdateOffer{
		"changed": changed, "an unknown key": unknown, "another's signature": others, "none": unsigned, "nothing": {},
	} {
		if _, err := dcs.trust.Open(wrong); !errors.Is(err, ErrSignature) {
			t.Errorf("%s: %v", name, err)
		}
	}
	if _, err := dcs.trust.Open(dcs.sign(&bridgev1.ReleaseManifest{Version: "1.1.0"})); err == nil {
		t.Error("a signed manifest that breaks the protocol is taken")
	}
}

func TestAReleaseIsCheckedWheneverItIsUsed(t *testing.T) {
	dcs := newSigner(t)
	folder := dcs.folder()
	dcs.save(folder, "1.1.0", "the program")
	path, err := folder.Program("1.1.0")
	if err != nil {
		t.Fatal(err)
	}
	if about, err := os.Stat(path); err != nil || about.Size() != int64(len("the program")) {
		t.Fatalf("%v, %v", about, err)
	}
	for what, spoil := range map[string]func(dir string) error{
		"a changed program": func(dir string) error {
			return os.WriteFile(filepath.Join(dir, programFile), []byte("the pr0gram"), 0o600)
		},
		"a longer program": func(dir string) error {
			return os.WriteFile(filepath.Join(dir, programFile), []byte("the program!"), 0o600)
		},
		"no program": func(dir string) error { return os.Remove(filepath.Join(dir, programFile)) },
		"no offer":   func(dir string) error { return os.Remove(filepath.Join(dir, offerFile)) },
		"another's offer": func(dir string) error {
			offer, _ := newSigner(t).release("1.1.0", "the program")
			text, err := proto.Marshal(offer)
			return errors.Join(err, os.WriteFile(filepath.Join(dir, offerFile), text, 0o600))
		},
		"another release's offer": func(dir string) error {
			offer, _ := dcs.release("1.2.0", "the program")
			text, err := proto.Marshal(offer)
			return errors.Join(err, os.WriteFile(filepath.Join(dir, offerFile), text, 0o600))
		},
	} {
		dcs.save(folder, "1.1.0", "the program")
		if err := spoil(filepath.Join(folder.dir, "1.1.0")); err != nil {
			t.Fatal(err)
		}
		if path, err := folder.Program("1.1.0"); err == nil {
			t.Errorf("%s: %s", what, path)
		}
	}
	for _, not := range []string{"", "..", "1.1", "../1.1.0", "1.1.0/..", "9.9.9"} {
		if path, err := folder.Program(not); err == nil {
			t.Errorf("%q: %s", not, path)
		}
	}
}

func TestADownloadThatIsNotTheReleaseIsNotKept(t *testing.T) {
	dcs := newSigner(t)
	folder := dcs.folder()
	offer, file := dcs.release("1.1.0", "the program")
	for _, wrong := range []string{"", "the pr0gram", "the program and more", "the"} {
		if err := folder.Save(offer, "1.1.0", file, strings.NewReader(wrong)); !errors.Is(err, ErrHash) {
			t.Errorf("%q: %v", wrong, err)
		}
	}
	left, err := os.ReadDir(folder.dir)
	if err != nil || len(left) != 0 {
		t.Errorf("%v, %v", left, err)
	}
}

func TestOldReleasesAreDeleted(t *testing.T) {
	dcs := newSigner(t)
	folder := dcs.folder()
	for _, version := range []string{"1.1.0", "1.2.0", "1.3.0"} {
		if err := folder.keep(State{Runs: "1.2.0", Before: "1.1.0"}); err != nil {
			t.Fatal(err)
		}
		dcs.save(folder, version, version)
	}
	if err := os.WriteFile(filepath.Join(folder.dir, ".download-7"), nil, 0o600); err != nil { // the machine was switched off
		t.Fatal(err)
	}
	if err := folder.keep(State{Runs: "1.3.0", Before: "1.2.0"}); err != nil {
		t.Fatal(err)
	}
	dcs.save(folder, "1.4.0", "1.4.0")
	found, err := os.ReadDir(folder.dir)
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for _, one := range found {
		names = append(names, one.Name())
	}
	if want := []string{"1.2.0", "1.3.0", "1.4.0", stateFile}; !slices.Equal(names, want) {
		t.Errorf("%v", names)
	}
}

func TestAStateThatCannotBeRead(t *testing.T) {
	folder := newSigner(t).folder()
	if err := os.WriteFile(filepath.Join(folder.dir, stateFile), []byte(`{"runs": "1.1`), 0o600); err != nil {
		t.Fatal(err)
	}
	if state := folder.State(); state.Runs != "" {
		t.Errorf("%+v", state)
	}
	var state State
	for i := range 3 * mostKept {
		state.refuse(strings.Repeat("1", 1+i%4) + ".0." + string(rune('0'+i%10)))
	}
	if len(state.Refused) != mostKept {
		t.Errorf("%d refused releases are remembered", len(state.Refused))
	}
}
