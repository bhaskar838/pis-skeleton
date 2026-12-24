// Package settings reads the panel's Bridge values (ADR-0011). Their defaults are the catalog's own: defaults.json is
// written from control_api.config.catalog (scripts/bridge_settings.py, make codegen), and a test keeps it current.
package settings

import (
	"context"
	_ "embed"
	"encoding/json"
	"fmt"
	"log/slog"
	"maps"
	"slices"
	"sync"
	"time"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

//go:embed defaults.json
var defaultsJSON []byte

const (
	pairingTries    = "wheels.bridge_pairing_tries"
	certificateDays = "wheels.bridge_certificate_days"
	cpuPercent      = "wheels.bridge_cpu_percent"
	spoolMaxMiB     = "wheels.bridge_spool_max_mib"
	businessDays    = "wheels.bridge_business_days"
	businessStart   = "wheels.bridge_business_start_hour"
	businessEnd     = "wheels.bridge_business_end_hour"
	updateStart     = "wheels.bridge_update_start_hour"
	updateEnd       = "wheels.bridge_update_end_hour"
	updateTrial     = "wheels.bridge_update_trial_minutes"
	updatePatience  = "wheels.bridge_update_patience_days"
)

// Fresh is how long a value read from the panel is used before it is read again.
const Fresh = time.Minute

// Values is every panel value the relay reads.
type Values struct {
	PairingTries    int // codes an address may try in an hour
	CertificateLife time.Duration
	CPUPercent      uint32
	SpoolMaxBytes   uint64
	BusinessDays    []bridgev1.Weekday // none: no business hours
	BusinessStart   uint32             // minutes after midnight, in the organisation's time zone
	BusinessEnd     uint32
	UpdateStart     uint32 // the maintenance window, every day; the same as its end: any time
	UpdateEnd       uint32
	UpdateTrial     time.Duration // how long a new release has to connect
	UpdatePatience  time.Duration // how long it waits for the window
}

var weekdays = map[string]bridgev1.Weekday{
	"monday": bridgev1.Weekday_WEEKDAY_MONDAY, "tuesday": bridgev1.Weekday_WEEKDAY_TUESDAY,
	"wednesday": bridgev1.Weekday_WEEKDAY_WEDNESDAY, "thursday": bridgev1.Weekday_WEEKDAY_THURSDAY,
	"friday": bridgev1.Weekday_WEEKDAY_FRIDAY, "saturday": bridgev1.Weekday_WEEKDAY_SATURDAY,
	"sunday": bridgev1.Weekday_WEEKDAY_SUNDAY,
}

// Reader answers the keys an operator has changed, and leaves the others out.
type Reader interface {
	Settings(ctx context.Context, keys []string) (map[string]json.RawMessage, error)
}

// Panel answers from the panel's values, read again when they are older than Fresh.
type Panel struct {
	reader   Reader
	log      *slog.Logger
	now      func() time.Time
	defaults map[string]json.RawMessage

	mu     sync.Mutex
	values Values
	readAt time.Time
}

// New checks the defaults, so that a build with a broken file never starts.
func New(reader Reader, log *slog.Logger) (*Panel, error) {
	p := &Panel{reader: reader, log: log, now: time.Now}
	if err := json.Unmarshal(defaultsJSON, &p.defaults); err != nil {
		return nil, fmt.Errorf("defaults.json: %w", err)
	}
	values, err := parse(p.defaults)
	if err != nil {
		return nil, fmt.Errorf("defaults.json: %w", err)
	}
	p.values = values
	return p, nil
}

// Now gives the values. While the database is away it goes on with the last ones it read.
func (p *Panel) Now(ctx context.Context) Values {
	p.mu.Lock()
	defer p.mu.Unlock()
	if !p.readAt.IsZero() && p.now().Sub(p.readAt) < Fresh {
		return p.values
	}
	changed, err := p.reader.Settings(ctx, slices.Sorted(maps.Keys(p.defaults)))
	if err != nil {
		p.log.WarnContext(ctx, "the panel's values could not be read: the last ones stay", slog.Any("error", err))
		return p.values
	}
	p.readAt = p.now()
	all := maps.Clone(p.defaults)
	maps.Copy(all, changed)
	values, err := parse(all)
	if err != nil { // the panel checks what it stores: this is a release older than the value
		p.log.ErrorContext(ctx, "a panel value does not fit this release: the last ones stay", slog.Any("error", err))
		return p.values
	}
	p.values = values
	return values
}

func parse(all map[string]json.RawMessage) (Values, error) {
	var failed error
	number := func(key string, least, most int64) int64 {
		var value int64
		if err := json.Unmarshal(all[key], &value); err != nil || value < least || value > most {
			failed = fmt.Errorf("%s is not a whole number from %d to %d", key, least, most)
		}
		return value
	}
	values := Values{
		PairingTries:    int(number(pairingTries, 1, 1000)),
		CertificateLife: time.Duration(number(certificateDays, 1, 397)) * 24 * time.Hour,
		CPUPercent:      uint32(number(cpuPercent, 1, 100)),           //nolint:gosec // within its bounds
		SpoolMaxBytes:   uint64(number(spoolMaxMiB, 64, 1<<30)) << 20, //nolint:gosec // within its bounds
		BusinessStart:   uint32(number(businessStart, 0, 23)) * 60,    //nolint:gosec // within its bounds
		BusinessEnd:     uint32(number(businessEnd, 1, 24)) * 60,      //nolint:gosec // within its bounds
		UpdateStart:     uint32(number(updateStart, 0, 23)) * 60,      //nolint:gosec // within its bounds
		UpdateEnd:       uint32(number(updateEnd, 1, 24)) * 60,        //nolint:gosec // within its bounds
		UpdateTrial:     time.Duration(number(updateTrial, 1, 24*60)) * time.Minute,
		UpdatePatience:  time.Duration(number(updatePatience, 0, 30)) * 24 * time.Hour,
	}
	var days []string
	if err := json.Unmarshal(all[businessDays], &days); err != nil {
		failed = fmt.Errorf("%s is not a list of days", businessDays)
	}
	for _, day := range days {
		weekday, ok := weekdays[day]
		if !ok || slices.Contains(values.BusinessDays, weekday) {
			failed = fmt.Errorf("%s holds an unknown day, or one twice", businessDays)
			continue
		}
		values.BusinessDays = append(values.BusinessDays, weekday)
	}
	return values, failed
}
