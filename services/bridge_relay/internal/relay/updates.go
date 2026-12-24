package relay

import (
	"context"
	"log/slog"
	"strings"
	"sync"
	"time"

	"google.golang.org/protobuf/proto"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/relay/internal/store"
)

// releases are those that are being rolled out (M-06), as this replica last read them. The relay reads a release only to
// know which agents it is for: the agents alone judge its signature.
type releases struct {
	mu     sync.Mutex
	all    []release
	readAt time.Time
}

type release struct {
	manifest *bridgev1.ReleaseManifest
	percent  uint32
	offer    *bridgev1.UpdateOffer
}

// releasesNow reads them again when they are older than the panel's values may be. While the Control DB is away it goes
// on with the last ones.
func (r *Relay) releasesNow(ctx context.Context) []release {
	r.releases.mu.Lock()
	defer r.releases.mu.Unlock()
	if !r.releases.readAt.IsZero() && time.Since(r.releases.readAt) < r.timings.Policy {
		return r.releases.all
	}
	r.releases.readAt = time.Now()
	ctx, cancel := context.WithTimeout(ctx, r.timings.Store)
	defer cancel()
	found, err := r.store.Releases(ctx)
	if err != nil {
		r.log.WarnContext(ctx, "the releases could not be read: the last ones stay", slog.Any("error", err))
		return r.releases.all
	}
	r.releases.all = nil
	for _, one := range found {
		offer := &bridgev1.UpdateOffer{Manifest: one.Manifest, Signature: one.Signature, KeyId: one.KeyID}
		manifest := &bridgev1.ReleaseManifest{}
		err := protocol.Check(offer)
		if err == nil {
			err = proto.Unmarshal(one.Manifest, manifest)
		}
		if err == nil {
			err = protocol.Check(manifest)
		}
		if err != nil { // control-api checks what it takes: this relay is older than the release
			r.log.ErrorContext(ctx, "a release is not offered", slog.Any("error", err))
			continue
		}
		r.releases.all = append(r.releases.all, release{manifest: manifest, percent: one.Percent, offer: offer})
	}
	return r.releases.all
}

// releaseFor is the newest release that this agent's version may be replaced by and whose rollout has reached the agent.
func (s *session) releaseFor(ctx context.Context) *release {
	var best *release
	for _, one := range s.relay.releasesNow(ctx) {
		version := one.manifest.GetVersion()
		if protocol.ReleaseFor(one.manifest, s.version, s.host.GetOs(), s.host.GetArchitecture()) == nil ||
			protocol.RolloutPlace(version, s.who.ID) >= one.percent ||
			best != nil && protocol.CompareVersions(version, best.manifest.GetVersion()) <= 0 {
			continue
		}
		best = &one
	}
	return best
}

// offerUpdate has the agent hold the offer DCS would make it now: another one, or none when a rollout was stopped.
func (s *session) offerUpdate(ctx context.Context) error {
	next := s.releaseFor(ctx)
	switch {
	case next == nil && s.offered == nil:
		return nil
	case next == nil:
		s.offered = nil
		return s.send(ctx, &bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_WithdrawUpdate{
			WithdrawUpdate: &bridgev1.WithdrawUpdate{},
		}})
	case proto.Equal(next.offer, s.offered):
		return nil
	}
	s.offered = next.offer
	s.log.InfoContext(ctx, "a release is offered", slog.String("version", next.manifest.GetVersion()))
	return s.send(ctx, &bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_UpdateOffer{UpdateOffer: next.offer}})
}

// updating keeps how the agent stands with a release.
func (s *session) updating(ctx context.Context, status *bridgev1.UpdateStatus) error {
	phase := strings.ToLower(strings.TrimPrefix(status.GetPhase().String(), "UPDATE_PHASE_"))
	s.log.InfoContext(ctx, "the agent and a release", slog.String("version", status.GetVersion()), slog.String("phase", phase))
	return s.stand(s.use(ctx, func(ctx context.Context) (store.Standing, error) {
		return s.relay.store.Updating(ctx, s.who, s.id, status.GetVersion(), phase, s.address)
	}))
}
