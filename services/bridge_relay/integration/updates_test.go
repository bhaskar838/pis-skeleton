//go:build integration

package integration

import (
	"bytes"
	"crypto/sha256"
	"testing"

	"github.com/google/uuid"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/timestamppb"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/relay/internal/store"
)

// manifestOf is a release's, whole: control-api's list, which later tests ask for, reads every one that was kept.
func manifestOf(t *testing.T, version string) []byte {
	t.Helper()
	sum := sha256.Sum256([]byte(version))
	manifest, err := proto.Marshal(&bridgev1.ReleaseManifest{
		Version: version, ReplacesFrom: "79.0.0", ReleasedAt: timestamppb.Now(),
		Files: []*bridgev1.ReleaseFile{{
			Os:           bridgev1.OperatingSystem_OPERATING_SYSTEM_LINUX,
			Architecture: bridgev1.Architecture_ARCHITECTURE_AMD64,
			Sha256:       sum[:], SizeBytes: 9,
		}},
	})
	if err != nil {
		t.Fatal(err)
	}
	return manifest
}

func TestARolloutAndHowAMachineStandsWithIt(t *testing.T) {
	db := open(t)
	const add = `INSERT INTO bridge_release (version, manifest, signature, key_id, status, rollout_percent, imported_by)
		VALUES ($1, $2, 'signature', '2027-01', $3, $4, 'staff')`
	offered := manifestOf(t, "80.0.0")
	for _, one := range []struct {
		version, status string
		percent         int
	}{{"80.0.0", "active", 25}, {"80.0.1", "active", 0}, {"80.0.2", "paused", 50}, {"80.0.3", "withdrawn", 100}} {
		manifest := offered
		if one.version != "80.0.0" {
			manifest = manifestOf(t, one.version)
		}
		asControlAPI(t, add, one.version, manifest, one.status, one.percent)
	}
	found, err := db.Releases(t.Context())
	if err != nil || len(found) != 1 {
		t.Fatal(found, err)
	}
	if one := found[0]; !bytes.Equal(one.Manifest, offered) || string(one.Signature) != "signature" ||
		one.KeyID != "2027-01" || one.Percent != 25 {
		t.Errorf("%+v", one)
	}
	// nobody is offered it in the other tests
	asControlAPI(t, `UPDATE bridge_release SET status = 'withdrawn' WHERE version = '80.0.0'`)

	paired, err := pair(t, db, authority(t, t.TempDir()), code())
	if err != nil {
		t.Fatal(err)
	}
	who, connection, print := paired.Agent, uuid.New(), paired.Certificate.Fingerprint
	if _, standing, err := db.Attach(t.Context(), who, connection, print, address, pc, nil); err != nil || standing != store.Current {
		t.Fatal(standing, err)
	}
	for _, phase := range []string{"waiting", "waiting", store.RolledBack, store.RolledBack} { // the second time says nothing new
		if standing, err := db.Updating(t.Context(), who, connection, "80.0.0", phase, address); err != nil || standing != store.Current {
			t.Error(phase, standing, err)
		}
	}
	if standing, err := db.Updating(t.Context(), who, uuid.New(), "80.0.0", "installed", address); err != nil || standing != store.Replaced {
		t.Error("another connection:", standing, err)
	}
	if _, err := db.Updating(t.Context(), who, connection, "80.0.0", "no phase", address); err == nil {
		t.Error("a phase nobody knows was kept")
	}

	// the same machine, on a newer version
	newer := pc
	newer.Version = "80.0.0"
	if _, standing, err := db.Attach(t.Context(), who, uuid.New(), print, address, newer, nil); err != nil || standing != store.Current {
		t.Fatal(standing, err)
	}
}
