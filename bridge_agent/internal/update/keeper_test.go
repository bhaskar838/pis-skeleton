package update

import (
	"context"
	"errors"
	"slices"
	"testing"
	"testing/synctest"
	"time"
)

// play is a program that does what a test says. It ends with do's answer.
type play struct {
	lines   chan string
	ended   chan error
	stopped chan struct{}
	over    chan struct{}
}

func (p *play) Lines() <-chan string { return p.lines }
func (p *play) Ended() <-chan error  { return p.ended }

func (p *play) Stop() {
	close(p.stopped)
	go func() {
		for range p.lines {
		}
	}()
	<-p.over
}

// stage starts the programs of a test: whichever is asked for next does the next scene.
type stage struct {
	t      *testing.T
	folder *Folder
	keeper *Keeper
	began  []string // versions, "" for the installed program
	scenes []func(p *play) error
}

// runs until the keeper stops it.
func runs(p *play) error { <-p.stopped; return nil }

func connects(p *play) error { p.lines <- wordConnected; return runs(p) }

func asksFor(version string) func(p *play) error {
	return func(p *play) error {
		p.lines <- wordConnected
		p.lines <- asks(version, trial)
		return nil
	}
}

func crashes(*play) error { return errors.New("exit status 2") }

func newStage(t *testing.T, folder *Folder, scenes ...func(p *play) error) *stage {
	t.Helper()
	s := &stage{t: t, folder: folder, scenes: scenes}
	s.keeper = &Keeper{Folder: folder, Version: "1.0.0", Installed: "installed", Log: quietLog(), Start: s.start}
	return s
}

var errNoProgram = errors.New("this disk runs no programs")

func (s *stage) start(program string) (process, error) {
	version := ""
	if program != "installed" {
		state := s.folder.State()
		if want, err := s.folder.Program(state.Runs); err != nil || want != program {
			s.t.Errorf("%s was started, %+v, %v", program, state, err)
		}
		version = state.Runs
	}
	s.began = append(s.began, version)
	if len(s.scenes) == 0 {
		s.t.Fatal("one program more than the test has")
	}
	do := s.scenes[0]
	s.scenes = s.scenes[1:]
	if do == nil {
		return nil, errNoProgram
	}
	p := &play{lines: make(chan string), ended: make(chan error, 1), stopped: make(chan struct{}), over: make(chan struct{})}
	go func() {
		err := do(p)
		close(p.lines)
		p.ended <- err
		close(p.over)
	}()
	return p, nil
}

// played runs the keeper for this long, and answers its error.
func (s *stage) played(long time.Duration) error {
	s.t.Helper()
	ctx, cancel := context.WithTimeout(s.t.Context(), long)
	defer cancel()
	err := s.keeper.Run(ctx)
	if len(s.scenes) > 0 {
		s.t.Errorf("%d programs were never started", len(s.scenes))
	}
	return err
}

func (s *stage) started(want ...string) {
	s.t.Helper()
	if !slices.Equal(s.began, want) {
		s.t.Errorf("%q ran, not %q", s.began, want)
	}
}

func (s *stage) stands(runs, before string, refused ...string) {
	s.t.Helper()
	state := s.folder.State()
	if state.Runs != runs || state.Before != before || !slices.Equal(state.Refused, refused) {
		s.t.Errorf("%+v, not %q after %q without %q", state, runs, before, refused)
	}
}

const trial = 15 * time.Minute

func TestAReleaseTakesThePlaceOfTheOneBefore(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		dcs := newSigner(t)
		folder := dcs.folder()
		dcs.save(folder, "1.1.0", "one")
		s := newStage(t, folder, asksFor("1.1.0"), func(p *play) error {
			dcs.save(folder, "1.2.0", "two")
			return asksFor("1.2.0")(p)
		}, connects)
		if err := s.played(24 * time.Hour); err != nil {
			t.Error(err)
		}
		s.started("", "1.1.0", "1.2.0")
		s.stands("1.2.0", "1.1.0")
		if folder.State().Trial != nil {
			t.Error("it connected, and is still on trial")
		}

		// switched off and on: the same release, without a trial
		s = newStage(t, folder, runs)
		if err := s.played(24 * time.Hour); err != nil {
			t.Error(err)
		}
		s.started("1.2.0")
	})
}

func TestAReleaseThatDoesNotConnectGoesBack(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		dcs := newSigner(t)
		folder := dcs.folder()
		dcs.save(folder, "1.1.0", "one")
		began := time.Now()
		var took time.Duration
		s := newStage(t, folder, asksFor("1.1.0"), runs, func(p *play) error {
			took = time.Since(began)
			if state := folder.State(); !state.Tried("1.1.0") {
				t.Errorf("%+v", state)
			}
			return connects(p)
		})
		if err := s.played(24 * time.Hour); err != nil {
			t.Error(err)
		}
		s.started("", "1.1.0", "")
		s.stands("", "", "1.1.0") // the one before connected at once: the release is at fault
		if took != trial {
			t.Errorf("it went back after %s", took)
		}
	})
}

func TestTheOfficesInternetIsNotTheReleasesFault(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		dcs := newSigner(t)
		folder := dcs.folder()
		dcs.save(folder, "1.1.0", "one")
		s := newStage(t, folder, asksFor("1.1.0"), runs, func(p *play) error {
			time.Sleep(trial + time.Minute) // the internet is still away
			return connects(p)
		})
		if err := s.played(24 * time.Hour); err != nil {
			t.Error(err)
		}
		s.stands("", "")
		if state := folder.State(); state.Tried("1.1.0") {
			t.Errorf("%+v", state)
		}
	})
}

func TestAReleaseThatCrashesGoesBackSoon(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		dcs := newSigner(t)
		folder := dcs.folder()
		dcs.save(folder, "1.1.0", "one")
		began := time.Now()
		s := newStage(t, folder, asksFor("1.1.0"), crashes, crashes, crashes, func(p *play) error {
			if took := time.Since(began); took > time.Minute {
				t.Errorf("it went back after %s", took)
			}
			return connects(p)
		})
		if err := s.played(time.Hour); err != nil {
			t.Error(err)
		}
		s.started("", "1.1.0", "1.1.0", "1.1.0", "")
		s.stands("", "", "1.1.0")
	})
}

func TestTheTrialGoesOnWhereTheMachineLeftIt(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		dcs := newSigner(t)
		folder := dcs.folder()
		dcs.save(folder, "1.1.0", "one")
		s := newStage(t, folder, asksFor("1.1.0"), runs)
		if err := s.played(time.Minute); err != nil { // switched off
			t.Error(err)
		}
		time.Sleep(10 * time.Hour)
		s = newStage(t, folder, func(p *play) error { time.Sleep(trial / 2); return connects(p) })
		if err := s.played(time.Hour); err != nil {
			t.Error(err)
		}
		s.stands("1.1.0", "")

		// one that never gets that far is started three times, whoever stops it
		dcs.save(folder, "1.2.0", "two")
		s = newStage(t, folder, asksFor("1.2.0"), runs)
		_ = s.played(time.Minute)
		s = newStage(t, folder, runs)
		_ = s.played(time.Minute)
		s = newStage(t, folder, crashes, connects)
		_ = s.played(time.Minute)
		s.started("1.2.0", "1.1.0")
		s.stands("1.1.0", "", "1.2.0")
	})
}

func TestADiskThatRunsNoPrograms(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		dcs := newSigner(t)
		folder := dcs.folder()
		dcs.save(folder, "1.1.0", "one")
		s := newStage(t, folder, asksFor("1.1.0"), nil, runs)
		if err := s.played(time.Hour); err != nil {
			t.Error(err)
		}
		s.stands("", "", "1.1.0")

		s = newStage(t, folder, nil) // the installed one cannot be started: whoever runs services hears it
		if err := s.played(time.Hour); !errors.Is(err, errNoProgram) {
			t.Error(err)
		}
	})
}

func TestADamagedReleaseIsNotStarted(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		dcs := newSigner(t)
		folder := dcs.folder()
		dcs.save(folder, "1.1.0", "one")
		if err := folder.keep(State{Runs: "1.2.0", Before: "1.1.0"}); err != nil { // a virus scanner took 1.2.0 away
			t.Fatal(err)
		}
		s := newStage(t, folder, runs)
		if err := s.played(time.Hour); err != nil {
			t.Error(err)
		}
		s.started("1.1.0")
		s.stands("1.1.0", "") // and 1.2.0 may be downloaded again
		if err := folder.keep(State{Runs: "1.3.0", Before: "1.2.0"}); err != nil {
			t.Fatal(err)
		}
		s = newStage(t, folder, runs)
		_ = s.played(time.Hour)
		s.started("")
	})
}

func TestAnInstallerBringsANewerOne(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		dcs := newSigner(t)
		folder := dcs.folder()
		dcs.save(folder, "1.1.0", "one")
		if err := folder.keep(State{Runs: "1.1.0", Refused: []string{"1.3.0"}}); err != nil {
			t.Fatal(err)
		}
		s := newStage(t, folder, runs)
		s.keeper.Version = "1.2.0"
		if err := s.played(time.Hour); err != nil {
			t.Error(err)
		}
		s.started("")
		s.stands("", "", "1.3.0")
	})
}

func TestTheKeeperBelievesOnlyWhatItChecks(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		dcs := newSigner(t)
		folder := dcs.folder()
		dcs.save(folder, "1.1.0", "one")
		if err := folder.keep(State{Runs: "1.1.0"}); err != nil {
			t.Fatal(err)
		}
		dcs.save(folder, "1.0.5", "older than what runs")
		s := newStage(t, folder, asksFor("1.0.5"), asksFor("7.0.0"), runs)
		if err := s.played(time.Hour); err != nil {
			t.Error(err)
		}
		s.started("1.1.0", "1.1.0", "1.1.0")
		s.stands("1.1.0", "", "1.0.5", "7.0.0")
	})
}

func TestWhatAnAgentSaysToItsKeeper(t *testing.T) {
	if got, ok := parseAsked(asks("1.2.0-rc.1", trial)); !ok || got != (Trial{Version: "1.2.0-rc.1", Within: trial}) {
		t.Errorf("%+v, %t", got, ok)
	}
	if got, ok := parseAsked("update 1.2.0 99999999"); !ok || got.Within != longestTime {
		t.Errorf("%+v, %t", got, ok)
	}
	for _, not := range []string{
		"", "connected", "update", "update 1.2.0", "update 1.2.0 0", "update 1.2.0 -1", "update ../x 900", "update 1.2.0 900 more",
		"updated 1.2.0 900",
	} {
		if got, ok := parseAsked(not); ok {
			t.Errorf("%q: %+v", not, got)
		}
	}
}

func TestAnAgentThatFailsEndsTheService(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		dcs := newSigner(t)
		s := newStage(t, dcs.folder(), func(p *play) error {
			p.lines <- "a word of a later version"
			return crashes(p)
		})
		if err := s.played(time.Hour); err == nil {
			t.Error("whoever runs services would think all is well")
		}
	})
}
