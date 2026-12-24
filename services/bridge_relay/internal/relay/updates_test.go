package relay_test

import (
	"crypto/sha256"
	"errors"
	"slices"
	"testing"

	"github.com/google/uuid"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/timestamppb"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/relay/internal/store"
)

// release is one for this version's agents (hello's machine is Windows on amd64).
func release(t *testing.T, version, from string, percent uint32, on bridgev1.OperatingSystem) store.Release {
	t.Helper()
	sum := sha256.Sum256([]byte(version))
	manifest, err := proto.Marshal(&bridgev1.ReleaseManifest{
		Version: version, ReplacesFrom: from, ReleasedAt: timestamppb.Now(),
		Files: []*bridgev1.ReleaseFile{{
			Os: on, Architecture: bridgev1.Architecture_ARCHITECTURE_AMD64, Sha256: sum[:], SizeBytes: 9,
		}},
	})
	if err != nil {
		t.Fatal(err)
	}
	return store.Release{Manifest: manifest, Signature: []byte("signed"), KeyID: "test-1", Percent: percent}
}

const (
	onWindows = bridgev1.OperatingSystem_OPERATING_SYSTEM_WINDOWS
	onLinux   = bridgev1.OperatingSystem_OPERATING_SYSTEM_LINUX
)

func (b *bench) rollOut(all ...store.Release) {
	b.memory.mu.Lock()
	defer b.memory.mu.Unlock()
	b.memory.releases = all
}

// offers reads the relay's next offer.
func (b *bench) offers(stream agentStream, version string) {
	b.t.Helper()
	msg := b.receive(stream)
	manifest := &bridgev1.ReleaseManifest{}
	if err := proto.Unmarshal(msg.GetUpdateOffer().GetManifest(), manifest); err != nil || manifest.GetVersion() != version {
		b.t.Fatalf("%v, not an offer of %s", msg, version)
	}
}

func TestTheNewestReleaseThatIsForAnAgent(t *testing.T) { // which runs 1.0.1
	b := start(t, quick)
	who := b.paired()
	b.rollOut(
		release(t, "1.1.0", "1.0.0", 100, onWindows),
		release(t, "1.3.0", "1.0.0", 100, onWindows),
		release(t, "1.2.0", "1.0.0", 100, onWindows),
		release(t, "1.4.0", "1.0.0", 100, onLinux),   // another system's
		release(t, "2.0.0", "1.3.0", 100, onWindows), // a step in between is needed
		release(t, "1.0.1", "1.0.0", 100, onWindows), // what runs
		store.Release{Manifest: []byte("not one"), Signature: []byte("s"), KeyID: "test-1", Percent: 100},
		store.Release{Manifest: release(t, "9.0.0", "1.0.0", 100, onWindows).Manifest, KeyID: "test-1", Percent: 100},
	)
	stream, _ := b.connected(who)
	b.offers(stream, "1.3.0")

	b.rollOut(release(t, "1.1.0", "1.0.0", 100, onWindows)) // 1.3.0 is paused
	b.offers(stream, "1.1.0")
	b.rollOut()
	if msg := b.receive(stream); msg.GetWithdrawUpdate() == nil {
		t.Errorf("%v", msg)
	}
	b.rollOut(release(t, "1.1.0", "1.0.0", 100, onWindows))
	b.offers(stream, "1.1.0")

	b.memory.mu.Lock()
	b.memory.away = errors.New("away") // the last ones stay
	b.memory.mu.Unlock()
	b.eventually("the Control DB missed", func() bool {
		b.send(stream, heartbeat(0))
		b.memory.mu.Lock()
		defer b.memory.mu.Unlock()
		return b.memory.missed > 3
	})
	b.memory.mu.Lock()
	b.memory.away = nil
	b.memory.mu.Unlock()
	b.rollOut(release(t, "1.2.0", "1.0.0", 100, onWindows))
	b.offers(stream, "1.2.0")
}

func TestARolloutReachesItsShare(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	place := protocol.RolloutPlace("1.1.0", uuid.MustParse(who.id))
	b.rollOut(release(t, "1.1.0", "1.0.0", place, onWindows)) // up to it, not with it
	stream, _ := b.connected(who)
	b.send(stream, heartbeat(0))
	b.eventually("a heartbeat", func() bool { return len(b.memory.agent(who.id).beats) == 1 })
	b.rollOut(release(t, "1.1.0", "1.0.0", place+1, onWindows))
	b.offers(stream, "1.1.0")
}

func TestHowAnAgentStandsWithARelease(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	stream, _ := b.connected(who)
	for _, phase := range []bridgev1.UpdatePhase{
		bridgev1.UpdatePhase_UPDATE_PHASE_WAITING, bridgev1.UpdatePhase_UPDATE_PHASE_ROLLED_BACK,
	} {
		b.send(stream, &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_UpdateStatus{
			UpdateStatus: &bridgev1.UpdateStatus{Version: "1.1.0", Phase: phase},
		}})
	}
	b.eventually("both kept", func() bool {
		return slices.Equal(b.memory.agent(who.id).updates, []string{"1.1.0 waiting", "1.1.0 " + store.RolledBack})
	})
	for range 40 {
		b.send(stream, &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_UpdateStatus{
			UpdateStatus: &bridgev1.UpdateStatus{Version: "1.1.0", Phase: bridgev1.UpdatePhase_UPDATE_PHASE_WAITING},
		}})
	}
	if end := b.goodbye(stream); end.GetReason() != bridgev1.DisconnectReason_DISCONNECT_REASON_PROTOCOL_ERROR {
		t.Errorf("an agent that never stops: %v", end)
	}
}
