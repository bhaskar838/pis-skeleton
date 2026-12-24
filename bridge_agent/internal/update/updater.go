package update

import (
	"context"
	"encoding/hex"
	"errors"
	"io"
	"log/slog"
	"math/rand/v2"
	"sync"
	"time"

	"google.golang.org/protobuf/proto"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	lookEvery  = time.Minute // for a good moment
	fetchAgain = time.Hour   // after a download that failed
)

// Moment is what decides when the agent may change over.
type Moment struct {
	Quiet    bool          // no job runs
	Open     bool          // the maintenance window, or there is none
	Patience time.Duration // how long to wait for the window
	Within   time.Duration // how long the new release has to connect
}

// Updater follows what DCS offers this agent.
type Updater struct {
	Folder  *Folder
	Version string // this program's
	Host    *bridgev1.Host
	// Fetch opens the file with this hash at the downloads' address.
	Fetch  func(ctx context.Context, sha256 string) (io.ReadCloser, error)
	Moment func() Moment
	// Tell says a line to the keeper, and End ends this agent, so that the keeper can change over.
	Tell func(line string)
	End  func()
	Log  *slog.Logger

	mu      sync.Mutex
	offer   *bridgev1.UpdateOffer
	offered chan struct{} // closed when offer changes
	status  *bridgev1.UpdateStatus
	changed chan struct{} // closed when status changes
}

// Offer is what DCS offers now: nil for nothing, and when the connection has ended.
func (u *Updater) Offer(offer *bridgev1.UpdateOffer) {
	u.mu.Lock()
	defer u.mu.Unlock()
	if proto.Equal(offer, u.offer) && (offer == nil) == (u.offer == nil) {
		return
	}
	u.offer = proto.CloneOf(offer)
	if u.offered != nil {
		close(u.offered)
	}
	u.offered = make(chan struct{})
	if offer == nil && u.status.GetPhase() != bridgev1.UpdatePhase_UPDATE_PHASE_INSTALLED { // it said how that offer stood
		u.stands(nil)
	}
}

func (u *Updater) current() (*bridgev1.UpdateOffer, <-chan struct{}) {
	u.mu.Lock()
	defer u.mu.Unlock()
	if u.offered == nil {
		u.offered = make(chan struct{})
	}
	return u.offer, u.offered
}

// Status is how this agent stands with a release, nil for nothing to say, and a channel that closes when that changes.
func (u *Updater) Status() (*bridgev1.UpdateStatus, <-chan struct{}) {
	u.mu.Lock()
	defer u.mu.Unlock()
	if u.changed == nil {
		u.changed = make(chan struct{})
	}
	return u.status, u.changed
}

// stands is called with u.mu held.
func (u *Updater) stands(status *bridgev1.UpdateStatus) {
	if proto.Equal(status, u.status) && (status == nil) == (u.status == nil) {
		return
	}
	u.status = status
	if u.changed != nil {
		close(u.changed)
	}
	u.changed = make(chan struct{})
}

// Steady is a connection that works: the keeper hears it, and this release has proved itself.
func (u *Updater) Steady() {
	u.Tell(wordConnected)
	if u.Folder.State().Runs != u.Version {
		return
	}
	u.mu.Lock()
	defer u.mu.Unlock()
	if u.status == nil {
		u.stands(&bridgev1.UpdateStatus{Version: u.Version, Phase: bridgev1.UpdatePhase_UPDATE_PHASE_INSTALLED})
	}
}

// Run follows the offers until ctx ends.
func (u *Updater) Run(ctx context.Context) {
	for ctx.Err() == nil {
		offer, changed := u.current()
		if offer == nil {
			wait(ctx, changed, 0)
			continue
		}
		u.follow(ctx, offer, changed)
	}
}

// wait returns when what is waited for has changed, after a time (0: never), or when ctx ends. It says which: true for
// the time.
func wait(ctx context.Context, changed <-chan struct{}, after time.Duration) bool {
	var late <-chan time.Time
	if after > 0 {
		timer := time.NewTimer(after)
		defer timer.Stop()
		late = timer.C
	}
	select {
	case <-late:
		return true
	case <-changed:
	case <-ctx.Done():
	}
	return false
}

// follow is one offer, from its signature to the change-over, until another takes its place.
func (u *Updater) follow(ctx context.Context, offer *bridgev1.UpdateOffer, changed <-chan struct{}) {
	version, file, phase := u.look(ctx, offer)
	say := func(phase bridgev1.UpdatePhase) {
		if version == "" {
			return // not even its version can be read
		}
		u.mu.Lock()
		defer u.mu.Unlock()
		if u.offer == offer { // no other has taken its place
			u.stands(&bridgev1.UpdateStatus{Version: version, Phase: phase})
		}
	}
	if phase != bridgev1.UpdatePhase_UPDATE_PHASE_UNSPECIFIED {
		say(phase)
		wait(ctx, changed, 0)
		return
	}
	for {
		_, err := u.Folder.Program(version)
		if err != nil {
			err = u.fetch(ctx, changed, offer, version, file)
		}
		if err == nil {
			break
		} else if ctx.Err() != nil {
			return
		}
		u.Log.ErrorContext(ctx, "a release was not downloaded", slog.String("version", version), slog.Any("error", err))
		if errors.Is(err, ErrHash) {
			say(bridgev1.UpdatePhase_UPDATE_PHASE_REFUSED_HASH)
		} else {
			say(bridgev1.UpdatePhase_UPDATE_PHASE_DOWNLOAD_FAILED)
		}
		// apart from the others that were offered it in the same minute
		if !wait(ctx, changed, fetchAgain/2+rand.N(fetchAgain)) { //nolint:gosec // not a secret
			return
		}
	}
	say(bridgev1.UpdatePhase_UPDATE_PHASE_WAITING)
	since := u.Folder.since(version)
	for {
		now := u.Moment()
		if now.Quiet && (now.Open || time.Since(since) >= now.Patience) {
			u.Log.InfoContext(ctx, "this agent ends, for a new release to take its place", slog.String("version", version))
			u.Tell(asks(version, now.Within))
			u.End()
			<-ctx.Done()
			return
		}
		if !wait(ctx, changed, lookEvery) {
			return
		}
	}
}

// look reads the offer. It answers the release's version and this machine's file, or why the release is not taken.
func (u *Updater) look(ctx context.Context, offer *bridgev1.UpdateOffer) (
	string, *bridgev1.ReleaseFile, bridgev1.UpdatePhase,
) {
	manifest, err := u.Folder.trust.Open(offer)
	if err != nil {
		u.Log.ErrorContext(ctx, "a release is refused", slog.String("key_id", offer.GetKeyId()), slog.Any("error", err))
		claimed, _ := read(offer) // only to say which one was refused
		return claimed.GetVersion(), nil, bridgev1.UpdatePhase_UPDATE_PHASE_REFUSED_SIGNATURE
	}
	version := manifest.GetVersion()
	file := protocol.ReleaseFor(manifest, u.Version, u.Host.GetOs(), u.Host.GetArchitecture())
	state := u.Folder.State()
	switch {
	case file == nil:
		u.Log.WarnContext(ctx, "a release is not for this agent", slog.String("version", version))
		return version, nil, bridgev1.UpdatePhase_UPDATE_PHASE_REFUSED_DOWNGRADE
	case state.Tried(version):
		u.Log.WarnContext(ctx, "a release did not work on this machine before", slog.String("version", version))
		return version, nil, bridgev1.UpdatePhase_UPDATE_PHASE_ROLLED_BACK
	}
	return version, file, bridgev1.UpdatePhase_UPDATE_PHASE_UNSPECIFIED
}

// fetch downloads a release, unless it is taken back meanwhile.
func (u *Updater) fetch(
	ctx context.Context, changed <-chan struct{}, offer *bridgev1.UpdateOffer, version string, file *bridgev1.ReleaseFile,
) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	go func() {
		select {
		case <-changed:
			cancel()
		case <-ctx.Done():
		}
	}()
	body, err := u.Fetch(ctx, hex.EncodeToString(file.GetSha256()))
	if err != nil {
		return err
	}
	defer body.Close() //nolint:errcheck // read only
	if err := u.Folder.Save(offer, version, file, body); err != nil {
		return err
	}
	u.Log.InfoContext(ctx, "a release was downloaded", slog.String("version", version))
	return nil
}
