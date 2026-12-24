package update

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strconv"
	"strings"
	"time"

	protocol "dcs-pis.app/bridge/protocol"
)

// What the agent says to its keeper, a line each. A keeper may be much older than the agent it started: these words
// never change, and it ignores any other. The keeper says only one thing: it closes the agent's input to stop it.
const (
	wordConnected = "connected" // this connection works
	wordUpdate    = "update"    // <version> <seconds>: change over to this release, which has so long to connect
)

const (
	tries       = 3               // starts of a release that ends before it has connected
	startAgain  = 5 * time.Second // as systemd and Windows are told to
	longestTime = 24 * time.Hour
)

// process is the agent that runs.
type process interface {
	Lines() <-chan string // closed once it has said its last
	Ended() <-chan error  // one value, after its last line
	Stop()                // asks it to stop, and waits
}

// Keeper keeps an agent running, and knows which.
type Keeper struct {
	Folder    *Folder
	Version   string // the installed program's
	Installed string // its path
	Log       *slog.Logger
	Start     func(program string) (process, error)

	state    State
	deadline time.Time // the trial's
	wentBack time.Time
}

// Run returns when ctx ends, or with the error of an agent that failed: whoever runs services starts it again.
func (k *Keeper) Run(ctx context.Context) error {
	k.state = k.Folder.State()
	if k.state.Runs != "" && protocol.CompareVersions(k.Version, k.state.Runs) >= 0 {
		k.Log.InfoContext(ctx, "an installer brought a release that is as new", slog.String("version", k.Version))
		k.keep(ctx, State{Refused: k.state.Refused})
	}
	for {
		again, err := k.once(ctx)
		if !again || ctx.Err() != nil {
			return err
		}
	}
}

func (k *Keeper) keep(ctx context.Context, state State) {
	k.state = state
	if err := k.Folder.keep(state); err != nil {
		k.Log.ErrorContext(ctx, "which release runs could not be written down", slog.Any("error", err))
	}
}

// choose is the program to start: the release the state names, the one before it where that is damaged or gone, or what
// the installer brought.
func (k *Keeper) choose(ctx context.Context) string {
	for k.state.Runs != "" {
		program, err := k.Folder.Program(k.state.Runs)
		if err == nil {
			return program
		}
		k.Log.ErrorContext(ctx, "a release is not used", slog.String("version", k.state.Runs), slog.Any("error", err))
		k.deadline = time.Time{}
		k.keep(ctx, State{Runs: k.state.Before, Refused: k.state.Refused})
	}
	return k.Installed
}

// once runs one program to its end, and says whether to go on.
func (k *Keeper) once(ctx context.Context) (again bool, err error) {
	program := k.choose(ctx)
	version := k.state.Runs
	var late <-chan time.Time
	if k.state.Trial != nil {
		k.state.Trial.Starts++
		k.keep(ctx, k.state)
		if k.deadline.IsZero() {
			k.deadline = time.Now().Add(k.state.Trial.Within)
		}
		timer := time.NewTimer(time.Until(k.deadline))
		defer timer.Stop()
		late = timer.C
	}
	running, err := k.Start(program)
	if err != nil {
		if version == "" {
			return false, err
		}
		k.back(ctx, true, err) // a disk that runs no programs, or a rule of the office against it
		return true, nil
	}
	asked := Trial{}
	lines := running.Lines()
	for {
		select {
		case <-ctx.Done():
			running.Stop()
			return false, nil
		case <-late:
			running.Stop()
			k.back(ctx, false, errors.New("it did not connect in time"))
			return true, nil
		case line, more := <-lines:
			if !more {
				lines = nil
			} else if line == wordConnected {
				late = nil
				k.connected(ctx)
			} else if next, ok := parseAsked(line); ok {
				asked = next
			}
		case err := <-running.Ended():
			switch {
			case asked.Version != "":
				k.adopt(ctx, asked)
				return true, nil
			case ctx.Err() != nil:
				return false, nil
			case k.state.Trial == nil:
				return false, err
			}
			if err == nil {
				err = errors.New("it stopped")
			}
			if k.state.Trial.Starts >= tries {
				k.back(ctx, true, err)
				return true, nil
			}
			k.Log.WarnContext(ctx, "the new release ended before it had connected", slog.String("version", version),
				slog.Any("error", err))
			sleep(ctx, startAgain)
			return true, nil
		}
	}
}

func parseAsked(line string) (Trial, bool) {
	words := strings.Fields(line)
	if len(words) != 3 || words[0] != wordUpdate || !versions.MatchString(words[1]) {
		return Trial{}, false
	}
	seconds, err := strconv.ParseUint(words[2], 10, 32)
	if err != nil || seconds == 0 {
		return Trial{}, false
	}
	return Trial{Version: words[1], Within: min(time.Duration(seconds)*time.Second, longestTime)}, true
}

func asks(version string, within time.Duration) string {
	return fmt.Sprintf("%s %s %d", wordUpdate, version, int64(within.Seconds()))
}

// adopt changes over to a release the agent has downloaded. The keeper believes only what it checks itself: the
// signature, the hash, and that the release is newer than what runs.
func (k *Keeper) adopt(ctx context.Context, next Trial) {
	now := k.state.Runs
	if now == "" {
		now = k.Version
	}
	_, err := k.Folder.Program(next.Version)
	if err == nil && protocol.CompareVersions(next.Version, now) <= 0 {
		err = errors.New("it is not newer than what runs")
	}
	if err != nil {
		k.Log.ErrorContext(ctx, "a release is refused", slog.String("version", next.Version), slog.Any("error", err))
		state := k.state
		state.refuse(next.Version)
		k.keep(ctx, state)
		return
	}
	k.Log.InfoContext(ctx, "changing over to a new release", slog.String("version", next.Version), slog.String("from", now),
		slog.Duration("within", next.Within))
	k.deadline = time.Time{}
	k.keep(ctx, State{Runs: next.Version, Before: k.state.Runs, Trial: &next, Refused: k.state.Refused})
}

// back returns to what ran before. sure: the release itself is at fault. One that did not connect in time may be the
// victim of the office's internet: the one before it will tell.
func (k *Keeper) back(ctx context.Context, sure bool, why error) {
	k.Log.ErrorContext(ctx, "back to the release before", slog.String("version", k.state.Runs),
		slog.String("to", k.state.Before), slog.Any("error", why))
	next := State{Runs: k.state.Before, Refused: k.state.Refused}
	if sure || k.state.Trial == nil {
		next.refuse(k.state.Runs)
	} else {
		next.Back = &Trial{Version: k.state.Runs, Within: k.state.Trial.Within}
	}
	k.deadline, k.wentBack = time.Time{}, time.Now()
	k.keep(ctx, next)
}

func (k *Keeper) connected(ctx context.Context) {
	k.deadline = time.Time{}
	state := k.state
	switch {
	case state.Trial != nil:
		state.Trial = nil
		k.Log.InfoContext(ctx, "the new release has connected", slog.String("version", state.Runs))
	case state.Back != nil:
		// It connects where the new one could not: the new one is at fault. After a longer silence, or a restart of the
		// machine in between, nobody knows, and the release may be tried again.
		if !k.wentBack.IsZero() && time.Since(k.wentBack) <= state.Back.Within {
			state.refuse(state.Back.Version)
		}
		state.Back = nil
	default:
		return
	}
	k.keep(ctx, state)
}

func sleep(ctx context.Context, wait time.Duration) {
	timer := time.NewTimer(wait)
	defer timer.Stop()
	select {
	case <-timer.C:
	case <-ctx.Done():
	}
}
