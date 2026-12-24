package update

import (
	"context"
	"encoding/hex"
	"errors"
	"io"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"google.golang.org/protobuf/types/known/timestamppb"

	"dcs-pis.app/bridge/agent/internal/machine"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	nothing    = bridgev1.UpdatePhase_UPDATE_PHASE_UNSPECIFIED
	waiting    = bridgev1.UpdatePhase_UPDATE_PHASE_WAITING
	installed  = bridgev1.UpdatePhase_UPDATE_PHASE_INSTALLED
	rolledBack = bridgev1.UpdatePhase_UPDATE_PHASE_ROLLED_BACK
	noDownload = bridgev1.UpdatePhase_UPDATE_PHASE_DOWNLOAD_FAILED
	badHash    = bridgev1.UpdatePhase_UPDATE_PHASE_REFUSED_HASH
	unsigned   = bridgev1.UpdatePhase_UPDATE_PHASE_REFUSED_SIGNATURE
	notForThis = bridgev1.UpdatePhase_UPDATE_PHASE_REFUSED_DOWNGRADE
)

// desk is an agent at 1.1.0 whose updater a test watches.
type desk struct {
	t       *testing.T
	dcs     *signer
	updater *Updater

	mu      sync.Mutex
	files   map[string]string // at the downloads, by hash
	away    error
	fetched int
	moment  Moment
	said    []string
	ended   bool
}

func newDesk(t *testing.T) *desk {
	t.Helper()
	d := &desk{t: t, dcs: newSigner(t), files: map[string]string{}, moment: Moment{Quiet: true, Open: true, Patience: 72 * time.Hour, Within: trial}}
	ctx, end := context.WithCancel(t.Context())
	d.updater = &Updater{
		Folder: d.dcs.folder(), Version: "1.1.0", Host: machine.Host(), Log: quietLog(),
		Fetch: func(_ context.Context, sha256 string) (io.ReadCloser, error) {
			d.mu.Lock()
			defer d.mu.Unlock()
			d.fetched++
			if d.away != nil {
				return nil, d.away
			}
			return io.NopCloser(strings.NewReader(d.files[sha256])), nil
		},
		Moment: func() Moment { d.mu.Lock(); defer d.mu.Unlock(); return d.moment },
		Tell:   func(line string) { d.mu.Lock(); defer d.mu.Unlock(); d.said = append(d.said, line) },
		End:    func() { d.mu.Lock(); defer d.mu.Unlock(); d.ended = true; end() },
	}
	ran := make(chan struct{})
	go func() { defer close(ran); d.updater.Run(ctx) }()
	t.Cleanup(func() { end(); <-ran })
	return d
}

func (d *desk) change(do func()) { d.mu.Lock(); defer d.mu.Unlock(); do() }

func (d *desk) offer(version, program string) {
	offer, file := d.dcs.release(version, program)
	d.change(func() { d.files[hex.EncodeToString(file.GetSha256())] = program })
	d.updater.Offer(offer)
}

func (d *desk) stands(version string, phase bridgev1.UpdatePhase) {
	d.t.Helper()
	synctest.Wait()
	status, _ := d.updater.Status()
	if status.GetVersion() != version || status.GetPhase() != phase {
		d.t.Errorf("it says %v, not %s of %s", status, phase, version)
	}
}

func (d *desk) changesOver(want string) {
	d.t.Helper()
	synctest.Wait()
	d.mu.Lock()
	defer d.mu.Unlock()
	line := ""
	if len(d.said) > 0 {
		line = d.said[len(d.said)-1]
	}
	if d.ended != (want != "") || line != want {
		d.t.Errorf("ended: %t, it said %q, not %q", d.ended, line, want)
	}
}

func TestAReleaseIsTakenAtAQuietMoment(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		d := newDesk(t)
		d.stands("", nothing)
		d.change(func() { d.moment.Quiet, d.moment.Open = false, false })
		d.offer("1.2.0", "two")
		d.stands("1.2.0", waiting)
		d.change(func() { d.moment.Open = true }) // the window, but a job runs
		time.Sleep(time.Hour)
		d.changesOver("")
		d.change(func() { d.moment.Quiet, d.moment.Open = true, false }) // no job, but in office hours
		time.Sleep(time.Hour)
		d.changesOver("")
		d.change(func() { d.moment.Open = true })
		time.Sleep(lookEvery)
		d.changesOver("update 1.2.0 900")
		if _, err := d.updater.Folder.Program("1.2.0"); err != nil {
			t.Error(err)
		}
	})
}

func TestAMachineThatIsAlwaysOffInTheWindow(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		d := newDesk(t)
		d.change(func() { d.moment.Open, d.moment.Patience = false, 0 })
		d.offer("1.2.0", "two")
		d.changesOver("update 1.2.0 900") // it has waited long enough
	})
}

func TestAReleaseThatIsTakenBack(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		d := newDesk(t)
		d.change(func() { d.moment.Open = false })
		d.offer("1.2.0", "two")
		d.stands("1.2.0", waiting)
		d.updater.Offer(nil)
		d.stands("", nothing)
		d.change(func() { d.moment.Open = true })
		time.Sleep(time.Hour)
		d.changesOver("")

		// offered again, it is on the machine already, and a newer one takes its place
		d.change(func() { d.moment.Open = false })
		d.offer("1.2.0", "two")
		d.stands("1.2.0", waiting)
		d.offer("1.3.0", "three")
		d.stands("1.3.0", waiting)
		if d.fetched != 2 {
			t.Errorf("%d downloads", d.fetched)
		}
		d.change(func() { d.moment.Open = true })
		time.Sleep(lookEvery)
		d.changesOver("update 1.3.0 900")
	})
}

func TestADownloadThatFailsIsTriedAgain(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		d := newDesk(t)
		d.change(func() { d.away = errors.New("no route"); d.moment.Open = false })
		d.offer("1.2.0", "two")
		d.stands("1.2.0", noDownload)
		d.change(func() {
			d.away = nil
			for hash := range d.files {
				d.files[hash] = "<html>Sign in to the office's network</html>"
			}
		})
		time.Sleep(2 * fetchAgain)
		d.stands("1.2.0", badHash)
		d.change(func() {
			for hash := range d.files {
				d.files[hash] = "two"
			}
		})
		time.Sleep(2 * fetchAgain)
		d.stands("1.2.0", waiting)
	})
}

func TestWhatIsRefused(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		d := newDesk(t)
		other, _ := newSigner(t).release("1.2.0", "two")
		d.updater.Offer(other)
		d.stands("1.2.0", unsigned)
		d.updater.Offer(&bridgev1.UpdateOffer{Manifest: []byte("?"), Signature: []byte("?"), KeyId: "test-1"})
		d.stands("1.2.0", unsigned) // which one it was, nobody can say
		for _, version := range []string{"1.1.0", "1.0.9"} {
			d.offer(version, "old")
			d.stands(version, notForThis)
		}
		later := d.dcs.sign(&bridgev1.ReleaseManifest{
			Version: "3.0.0", ReplacesFrom: "2.0.0", ReleasedAt: timestamppb.Now(),
			Files: []*bridgev1.ReleaseFile{{
				Os: machine.Host().GetOs(), Architecture: machine.Host().GetArchitecture(), Sha256: make([]byte, 32), SizeBytes: 1,
			}},
		})
		d.updater.Offer(later)
		d.stands("3.0.0", notForThis)
		if err := d.updater.Folder.keep(State{Refused: []string{"1.2.0"}, Back: &Trial{Version: "1.3.0"}}); err != nil {
			t.Fatal(err)
		}
		d.offer("1.2.0", "two")
		d.stands("1.2.0", rolledBack)
		d.offer("1.3.0", "three")
		d.stands("1.3.0", rolledBack)
		if d.fetched != 0 {
			t.Errorf("%d downloads", d.fetched)
		}
		d.changesOver("")
	})
}

func TestAReleaseSaysThatItRuns(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		d := newDesk(t)
		d.updater.Steady()
		d.stands("", nothing) // the installer brought it
		if err := d.updater.Folder.keep(State{Runs: "1.1.0"}); err != nil {
			t.Fatal(err)
		}
		_, changed := d.updater.Status()
		d.updater.Steady()
		<-changed
		d.stands("1.1.0", installed)
		d.updater.Offer(nil) // the connection ends: it still runs
		d.stands("1.1.0", installed)
		if len(d.said) != 2 || d.said[0] != wordConnected {
			t.Errorf("%q", d.said)
		}
	})
}
