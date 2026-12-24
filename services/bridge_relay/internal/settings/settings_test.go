package settings

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"reflect"
	"testing"
	"time"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

type fakePanel struct {
	values map[string]json.RawMessage
	err    error
	reads  int
}

func (f *fakePanel) Settings(_ context.Context, keys []string) (map[string]json.RawMessage, error) {
	f.reads++
	if len(keys) < 11 {
		return nil, errors.New("the relay asks for every value it reads")
	}
	return f.values, f.err
}

func panel(t *testing.T, reader *fakePanel) (*Panel, *time.Time) {
	t.Helper()
	p, err := New(reader, slog.New(slog.DiscardHandler))
	if err != nil {
		t.Fatal(err)
	}
	now := time.Date(2026, 12, 24, 0, 0, 0, 0, time.UTC)
	p.now = func() time.Time { return now }
	return p, &now
}

func TestDefaultsAreThePlans(t *testing.T) {
	p, _ := panel(t, &fakePanel{})
	want := Values{
		PairingTries: 10, CertificateLife: 30 * 24 * time.Hour, CPUPercent: 20, SpoolMaxBytes: 2 << 30,
		BusinessDays: []bridgev1.Weekday{
			bridgev1.Weekday_WEEKDAY_MONDAY, bridgev1.Weekday_WEEKDAY_TUESDAY, bridgev1.Weekday_WEEKDAY_WEDNESDAY,
			bridgev1.Weekday_WEEKDAY_THURSDAY, bridgev1.Weekday_WEEKDAY_FRIDAY, bridgev1.Weekday_WEEKDAY_SATURDAY,
		},
		BusinessStart: 9 * 60, BusinessEnd: 19 * 60,
		UpdateStart: 5 * 60, UpdateEnd: 8 * 60, UpdateTrial: 15 * time.Minute, UpdatePatience: 3 * 24 * time.Hour,
	}
	if got := p.Now(t.Context()); !reflect.DeepEqual(got, want) {
		t.Errorf("%+v", got)
	}
}

func TestAChangeIsReadWithinAMinute(t *testing.T) {
	reader := &fakePanel{}
	p, now := panel(t, reader)
	p.Now(t.Context())
	reader.values = map[string]json.RawMessage{cpuPercent: []byte("35"), businessDays: []byte("[]")}
	if p.Now(t.Context()).CPUPercent != 20 || reader.reads != 1 {
		t.Error("the panel was asked again at once")
	}
	*now = now.Add(Fresh)
	if got := p.Now(t.Context()); got.CPUPercent != 35 || len(got.BusinessDays) != 0 || got.PairingTries != 10 {
		t.Errorf("%+v", got)
	}
}

func TestTheLastValuesStayWhenThePanelCannotAnswer(t *testing.T) {
	reader := &fakePanel{values: map[string]json.RawMessage{cpuPercent: []byte("35")}}
	p, now := panel(t, reader)
	p.Now(t.Context())
	*now = now.Add(Fresh)
	reader.err = errors.New("away")
	if p.Now(t.Context()).CPUPercent != 35 {
		t.Error("forgot the last value")
	}
	reader.err = nil
	for key, value := range map[string]string{
		cpuPercent: `"many"`, pairingTries: "0", businessDays: `["monday","monday"]`, businessEnd: `[7]`,
		updateStart: "24", updateTrial: "0", updatePatience: "31",
	} {
		*now = now.Add(Fresh)
		reader.values = map[string]json.RawMessage{key: []byte(value)}
		if got := p.Now(t.Context()); got.CPUPercent != 35 || got.PairingTries != 10 {
			t.Errorf("%s: %+v", key, got)
		}
	}
}
