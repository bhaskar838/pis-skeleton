package policy

import (
	"context"
	"errors"
	"io/fs"
	"log/slog"
	"testing"
	"testing/synctest"
	"time"

	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/durationpb"
	"google.golang.org/protobuf/types/known/timestamppb"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

var quiet = slog.New(slog.DiscardHandler)

type files map[string][]byte

func (f files) Read(name string) ([]byte, error) {
	if data, ok := f[name]; ok {
		return data, nil
	}
	return nil, fs.ErrNotExist
}

func (f files) Write(name string, data []byte) error { f[name] = data; return nil }

func office(zone string, hours ...*bridgev1.Hours) *bridgev1.Policy {
	return &bridgev1.Policy{
		HeartbeatEvery: durationpb.New(20 * time.Second), CpuPercent: 20, SpoolMaxBytes: 1 << 30, UnacknowledgedChunks: 8,
		TimeZone: zone, BusinessHours: hours,
	}
}

func hours(from, to uint32, days ...bridgev1.Weekday) *bridgev1.Hours {
	return &bridgev1.Hours{Days: days, StartMinute: from, EndMinute: to}
}

const (
	monday   = bridgev1.Weekday_WEEKDAY_MONDAY
	saturday = bridgev1.Weekday_WEEKDAY_SATURDAY
	sunday   = bridgev1.Weekday_WEEKDAY_SUNDAY
)

func TestHours(t *testing.T) {
	for _, c := range []struct {
		hours *bridgev1.Hours
		at    string // 2026-12-20 is a Sunday
		want  bool
	}{
		{hours(540, 1080, monday), "2026-12-21T09:00", true},
		{hours(540, 1080, monday), "2026-12-21T17:59", true},
		{hours(540, 1080, monday), "2026-12-21T18:00", false},
		{hours(540, 1080, monday), "2026-12-21T08:59", false},
		{hours(540, 1080, monday), "2026-12-22T12:00", false},
		{hours(0, 1440, sunday), "2026-12-20T23:59", true},
		{hours(1320, 360, saturday, sunday), "2026-12-20T22:00", true}, // a hotel's night
		{hours(1320, 360, sunday), "2026-12-21T05:59", true},
		{hours(1320, 360, sunday), "2026-12-21T06:00", false},
		{hours(1320, 360, sunday), "2026-12-20T05:00", false},
	} {
		at, err := time.Parse("2006-01-02T15:04", c.at)
		if err != nil {
			t.Fatal(err)
		}
		if got := within([]*bridgev1.Hours{c.hours}, at); got != c.want {
			t.Errorf("%v at %s: %v", c.hours, c.at, got)
		}
	}
	if within(nil, time.Now()) {
		t.Error("an office without hours")
	}
}

func TestAHeavyJobWaitsUntilTheOfficeCloses(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		// The fake clock begins on Saturday 2000-01-01 00:00 UTC, which is 05:30 in Kolkata.
		p, err := Open(files{}, time.Now, quiet)
		if err != nil {
			t.Fatal(err)
		}
		p.Set(office("Asia/Kolkata", hours(300, 600, saturday)))
		heavy := &bridgev1.Job{Spec: &bridgev1.Job_ExportTally{ExportTally: &bridgev1.ExportTally{}}}
		began := time.Now()
		if err := p.Gate(t.Context(), heavy); err != nil {
			t.Fatal(err)
		}
		if waited := time.Since(began); waited < 270*time.Minute || waited > 271*time.Minute {
			t.Errorf("waited %s for 10:00", waited)
		}
	})
}

func TestWhatDoesNotWait(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		p, err := Open(files{}, time.Now, quiet)
		if err != nil {
			t.Fatal(err)
		}
		p.Set(office("UTC", hours(0, 1440, saturday)))
		began := time.Now()
		for _, job := range []*bridgev1.Job{
			{RunNow: true, Spec: &bridgev1.Job_ExportTally{ExportTally: &bridgev1.ExportTally{}}},
			{Spec: &bridgev1.Job_ListTallyCompanies{ListTallyCompanies: &bridgev1.ListTallyCompanies{}}},
			{Spec: &bridgev1.Job_DiscoverTables{DiscoverTables: &bridgev1.DiscoverTables{}}},
		} {
			if err := p.Gate(t.Context(), job); err != nil || time.Since(began) != 0 {
				t.Errorf("%v: %v after %s", job, err, time.Since(began))
			}
		}
		heavy := &bridgev1.Job{Spec: &bridgev1.Job_CollectFiles{CollectFiles: &bridgev1.CollectFiles{}}}
		late := errors.New("too late")
		ctx, cancel := context.WithTimeoutCause(t.Context(), time.Hour, late)
		defer cancel()
		if err := p.Gate(ctx, heavy); !errors.Is(err, late) {
			t.Errorf("%v", err)
		}
		night := &bridgev1.Job{HoldUntil: timestamppb.New(time.Now().Add(2 * time.Hour)), Spec: heavy.GetSpec()}
		began = time.Now()
		for range 2 { // and it is held back no more, once it goes on
			if err := p.Gate(t.Context(), night); err != nil || time.Since(began) != 2*time.Hour {
				t.Errorf("%v after %s", err, time.Since(began))
			}
		}
		time.AfterFunc(10*time.Second, func() { p.Set(office("UTC")) }) // the owner changed the hours
		began = time.Now()
		if err := p.Gate(t.Context(), heavy); err != nil || time.Since(began) != 10*time.Second {
			t.Errorf("%v after %s", err, time.Since(began))
		}
	})
}

func TestWhenAReleaseMayTakeOver(t *testing.T) {
	synctest.Test(t, func(t *testing.T) { // Saturday 00:00 UTC, 05:30 in Kolkata
		p, err := Open(files{}, time.Now, quiet)
		if err != nil {
			t.Fatal(err)
		}
		if now, patience, trial := p.Updates(); !now || patience != 72*time.Hour || trial != 15*time.Minute {
			t.Errorf("before DCS has said: %t, %s, %s", now, patience, trial)
		}
		said := office("Asia/Kolkata", hours(300, 600, saturday))
		said.MaintenanceWindow = hours(300, 480, saturday, sunday)
		said.UpdatePatience, said.UpdateTrial = durationpb.New(0), durationpb.New(time.Hour)
		if err := protocol.Check(said); err != nil {
			t.Fatal(err)
		}
		p.Set(said)
		if now, patience, trial := p.Updates(); !now || patience != 0 || trial != time.Hour {
			t.Errorf("in the window: %t, %s, %s", now, patience, trial)
		}
		time.Sleep(151 * time.Minute)
		if now, _, _ := p.Updates(); now {
			t.Error("at 08:01 the window is over")
		}
	})
}

func TestTheLastPolicyIsKept(t *testing.T) {
	kept := files{}
	first, err := Open(kept, time.Now, quiet)
	if err != nil {
		t.Fatal(err)
	}
	if now, _ := first.Now(); now != nil {
		t.Errorf("%v", now)
	}
	said := office("Asia/Kolkata", hours(540, 1080, monday))
	if err := protocol.Check(said); err != nil {
		t.Fatal(err)
	}
	_, changed := first.Now()
	first.Set(said)
	select {
	case <-changed:
	default:
		t.Error("nobody was told")
	}
	next, err := Open(kept, time.Now, quiet)
	if err != nil {
		t.Fatal(err)
	}
	if now, _ := next.Now(); !proto.Equal(now, said) || next.zone.String() != "Asia/Kolkata" {
		t.Errorf("%v in %s", now, next.zone)
	}
	next.Set(office("Mars/Olympus"))
	if next.zone != time.UTC {
		t.Errorf("%s", next.zone)
	}
	kept[file] = []byte("not a policy")
	if next, err = Open(kept, time.Now, quiet); err != nil {
		t.Fatal(err)
	}
	if now, _ := next.Now(); now != nil {
		t.Errorf("%v", now)
	}
}
