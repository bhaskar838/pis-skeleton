// Package store is the relay's part of the Control DB: the Bridge's tables and the panel's values, on the login
// dcs_control_bridge (ADR-0158). Row-level security holds every transaction to one organisation, the one in the agent's
// certificate; only looking up a pairing code and counting tries need the platform's scope.
package store

import (
	"context"
	"encoding/json"
	"errors"
	"math"
	"net/netip"
	"strings"
	"time"
	"unicode"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"dcs-pis.app/bridge/relay/internal/ca"
	"dcs-pis.app/bridge/relay/internal/identity"
)

const (
	maxConns = 20
	// A statement that takes longer than this is not the relay's: every one reads a row or two.
	statementTimeout = "15s"
)

// ErrCodeNotValid is a pairing code that is unknown, used or expired, or whose organisation is not active. One error
// for all four: a guess learns nothing.
var ErrCodeNotValid = errors.New("the pairing code is not valid")

// Standing is what the Control DB says about a connection.
type Standing int

// An agent's connection is served while it is Current.
const (
	Current   Standing = iota
	Replaced           // the agent has connected again since
	Revoked            // by a person, or its certificate is no longer the agent's
	Suspended          // the organisation is not active
)

// Machine is what an agent says about where it runs.
type Machine struct{ Hostname, OS, Architecture, OSVersion, Version string }

// Resource is one thing the owner lets DCS read there, as bridge_agent.resources keeps it (BridgeResourceOut).
type Resource struct {
	ID      string  `json:"id"`
	Adapter string  `json:"adapter"`
	Label   string  `json:"label"`
	State   string  `json:"state"`
	Engine  *string `json:"engine"`
}

// Organisation is what the relay knows of one (the view bridge_org).
type Organisation struct {
	TenantID, Name, TimeZone string
}

// Paired is a new agent.
type Paired struct {
	Agent        identity.Agent
	Organisation Organisation
	Certificate  ca.Issued
}

// Beat is a heartbeat.
type Beat struct {
	Paused      bool
	RunningJobs uint32
	SpoolBytes  uint64
}

// Store holds the connection pool.
type Store struct {
	pool       *pgxpool.Pool
	pairingKey []byte
}

// Open connects. requireTLS (staging and production) refuses an address that would not verify the server.
func Open(ctx context.Context, url string, pairingKey []byte, requireTLS bool) (*Store, error) {
	config, err := pgxpool.ParseConfig(url)
	if err != nil {
		return nil, errors.New("DCS_CONTROL_DB_URL is not a Postgres address") // pgx's own error may quote it
	}
	if requireTLS {
		tls := config.ConnConfig.TLSConfig
		if tls == nil || tls.InsecureSkipVerify || len(config.ConnConfig.Fallbacks) > 0 {
			return nil, errors.New("DCS_CONTROL_DB_URL needs sslmode=verify-full")
		}
	}
	config.MaxConns = maxConns
	config.ConnConfig.RuntimeParams["application_name"] = "bridge-relay"
	config.ConnConfig.RuntimeParams["statement_timeout"] = statementTimeout
	config.ConnConfig.RuntimeParams["idle_in_transaction_session_timeout"] = "60s" // a signature by KMS is waited for
	pool, err := pgxpool.NewWithConfig(ctx, config)
	if err != nil {
		return nil, err
	}
	return &Store{pool: pool, pairingKey: pairingKey}, nil
}

// Close ends every connection.
func (s *Store) Close() { s.pool.Close() }

// Ping says whether the Control DB answers.
func (s *Store) Ping(ctx context.Context) error { return s.pool.Ping(ctx) }

func (s *Store) platform(ctx context.Context, do func(pgx.Tx) error) error {
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, `SELECT set_config('app.scope', 'platform', true)`); err != nil {
			return err
		}
		return do(tx)
	})
}

func (s *Store) org(ctx context.Context, org uuid.UUID, do func(pgx.Tx) error) error {
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if err := into(ctx, tx, org); err != nil {
			return err
		}
		return do(tx)
	})
}

// into puts the transaction in org's scope, and out of the platform's.
func into(ctx context.Context, tx pgx.Tx, org uuid.UUID) error {
	_, err := tx.Exec(ctx, `SELECT set_config('app.scope', '', true), set_config('app.org_id', $1, true)`, org.String())
	return err
}

// Settings answers the panel's values among keys.
func (s *Store) Settings(ctx context.Context, keys []string) (map[string]json.RawMessage, error) {
	rows, err := s.pool.Query(ctx, `SELECT key, value::text FROM platform_setting WHERE key = ANY($1)`, keys)
	if err != nil {
		return nil, err
	}
	values := map[string]json.RawMessage{}
	var key, value string
	_, err = pgx.ForEachRow(rows, []any{&key, &value}, func() error {
		values[key] = json.RawMessage(value)
		return nil
	})
	return values, err
}

// --------------------------------------------------------------------------------------------------------- pairing

// CountTry counts a pairing try of address before it is made, over every replica. When the hour's tries are spent it
// answers how long until the next.
func (s *Store) CountTry(ctx context.Context, address netip.Addr, most int) (time.Duration, error) {
	var wait time.Duration
	err := s.platform(ctx, func(tx pgx.Tx) error {
		tag, err := tx.Exec(ctx, `
			INSERT INTO bridge_pairing_try AS t (address_hmac, hour, tries) VALUES ($1, date_trunc('hour', now(), 'UTC'), 1)
			ON CONFLICT (address_hmac, hour) DO UPDATE SET tries = t.tries + 1 WHERE t.tries < $2`,
			AddressHMAC(s.pairingKey, address), most)
		if err != nil || tag.RowsAffected() == 1 {
			return err
		}
		var seconds float64
		err = tx.QueryRow(ctx, `SELECT extract(epoch FROM date_trunc('hour', now(), 'UTC') + interval '1 hour' - now())`).
			Scan(&seconds)
		wait = max(time.Second, time.Duration(math.Ceil(seconds))*time.Second)
		return err
	})
	return wait, err
}

// Pair uses up a code: in one transaction the agent exists with the certificate issue signs, the code is spent, the
// audit log's event waits and the try is not counted.
func (s *Store) Pair(
	ctx context.Context, code string, address netip.Addr, machine Machine, issue func(identity.Agent) (ca.Issued, error),
) (Paired, error) {
	var paired Paired
	err := s.platform(ctx, func(tx pgx.Tx) error {
		var pairing, org, by uuid.UUID
		err := tx.QueryRow(ctx, `
			SELECT id, org_id, created_by FROM bridge_pairing
			WHERE code_hmac = $1 AND used_at IS NULL AND expires_at > now() FOR UPDATE`,
			CodeHMAC(s.pairingKey, code)).Scan(&pairing, &org, &by)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrCodeNotValid
		} else if err != nil {
			return err
		}
		if _, err = tx.Exec(ctx, `
			UPDATE bridge_pairing_try SET tries = tries - 1
			WHERE address_hmac = $1 AND hour = date_trunc('hour', now(), 'UTC') AND tries > 0`,
			AddressHMAC(s.pairingKey, address)); err != nil {
			return err
		}
		if err = into(ctx, tx, org); err != nil { // from here on, that organisation's rows only
			return err
		}
		organisation, active, err := readOrganisation(ctx, tx, org)
		if err != nil {
			return err
		} else if !active {
			return ErrCodeNotValid
		}
		id, err := uuid.NewV7()
		if err != nil {
			return err
		}
		agent := identity.Agent{Org: org, ID: id}
		issued, err := issue(agent)
		if err != nil {
			return err
		}
		machine = machine.clean()
		if _, err = tx.Exec(ctx, `
			INSERT INTO bridge_agent (id, org_id, hostname, os, architecture, os_version, version, cert_fingerprint,
				cert_not_after, paired_by)
			VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)`,
			id, org, machine.Hostname, machine.OS, machine.Architecture, machine.OSVersion, machine.Version,
			issued.Fingerprint, issued.NotAfter, by); err != nil {
			return err
		}
		if _, err = tx.Exec(ctx, `UPDATE bridge_pairing SET used_at = now(), agent_id = $2 WHERE id = $1`, pairing, id); err != nil {
			return err
		}
		if err = event(ctx, tx, agent, "paired", address, map[string]string{
			"hostname": machine.Hostname, "os": machine.OS, "version": machine.Version, "pairing_id": pairing.String(),
		}); err != nil {
			return err
		}
		paired = Paired{Agent: agent, Organisation: organisation, Certificate: issued}
		return nil
	})
	return paired, err
}

func readOrganisation(ctx context.Context, tx pgx.Tx, org uuid.UUID) (Organisation, bool, error) {
	var tenant, zone *string
	var name, status string
	err := tx.QueryRow(ctx, `SELECT tenant_id, name, status, time_zone FROM bridge_org WHERE id = $1`, org).
		Scan(&tenant, &name, &status, &zone)
	if errors.Is(err, pgx.ErrNoRows) {
		return Organisation{}, false, nil
	} else if err != nil {
		return Organisation{}, false, err
	}
	found := Organisation{Name: name}
	if tenant != nil {
		found.TenantID = *tenant
	}
	if zone != nil {
		found.TimeZone = *zone
	}
	return found, status == "active" && tenant != nil, nil
}

func event(ctx context.Context, tx pgx.Tx, who identity.Agent, kind string, address netip.Addr, details any) error {
	_, err := tx.Exec(ctx, `INSERT INTO bridge_event (org_id, agent_id, kind, ip, details) VALUES ($1, $2, $3, $4, $5)`,
		who.Org, who.ID, kind, address, details)
	return err
}

// ------------------------------------------------------------------------------------------------------ connections

// Attach makes connection the agent's one connection, if the certificate it came on is the agent's: the one it signed
// in with before, or the renewed one, which then replaces it. An agent that comes back at another version leaves the
// audit log's event.
func (s *Store) Attach(
	ctx context.Context, who identity.Agent, connection uuid.UUID, fingerprint []byte, address netip.Addr, machine Machine,
	resources []Resource,
) (Organisation, Standing, error) {
	var organisation Organisation
	standing := Revoked
	err := s.org(ctx, who.Org, func(tx pgx.Tx) error {
		var active, current, renewed bool
		var before string
		err := tx.QueryRow(ctx, `
			SELECT status = 'active', cert_fingerprint = $2, coalesce(renewed_fingerprint = $2, false), version
			FROM bridge_agent WHERE id = $1 FOR UPDATE`, who.ID, fingerprint).Scan(&active, &current, &renewed, &before)
		if errors.Is(err, pgx.ErrNoRows) {
			return nil
		} else if err != nil || !active || (!current && !renewed) {
			return err
		}
		var open bool
		if organisation, open, err = readOrganisation(ctx, tx, who.Org); err != nil {
			return err
		} else if !open {
			standing = Suspended
			return nil
		}
		if renewed {
			if _, err = tx.Exec(ctx, `
				UPDATE bridge_agent SET cert_fingerprint = renewed_fingerprint, cert_not_after = renewed_not_after,
					renewed_fingerprint = NULL, renewed_not_after = NULL WHERE id = $1`, who.ID); err != nil {
				return err
			}
		}
		machine = machine.clean()
		if machine.Version != before {
			if err = event(ctx, tx, who, "updated", address, map[string]string{
				"from": before, "to": machine.Version,
			}); err != nil {
				return err
			}
		}
		_, err = tx.Exec(ctx, `
			UPDATE bridge_agent SET connection_id = $2, connected_at = now(), last_seen_at = now(), hostname = $3, os = $4,
				architecture = $5, os_version = $6, version = $7, resources = $8 WHERE id = $1`,
			who.ID, connection, machine.Hostname, machine.OS, machine.Architecture, machine.OSVersion, machine.Version,
			cleanResources(resources))
		standing = Current
		return err
	})
	return organisation, standing, err
}

// Standing says whether connection is still the agent's.
func (s *Store) Standing(ctx context.Context, who identity.Agent, connection uuid.UUID) (Standing, error) {
	standing := Revoked
	err := s.org(ctx, who.Org, func(tx pgx.Tx) error {
		var err error
		standing, err = readStanding(ctx, tx, who, connection)
		return err
	})
	return standing, err
}

func readStanding(ctx context.Context, tx pgx.Tx, who identity.Agent, connection uuid.UUID) (Standing, error) {
	var active, mine, open bool
	err := tx.QueryRow(ctx, `
		SELECT a.status = 'active', coalesce(a.connection_id = $2, false), o.status = 'active'
		FROM bridge_agent a JOIN bridge_org o ON o.id = a.org_id WHERE a.id = $1`, who.ID, connection).
		Scan(&active, &mine, &open)
	switch {
	case errors.Is(err, pgx.ErrNoRows):
		return Revoked, nil
	case err != nil:
		return Current, err
	case !active:
		return Revoked, nil
	case !mine:
		return Replaced, nil
	case !open:
		return Suspended, nil
	}
	return Current, nil
}

// change runs an UPDATE of the agent's row that its connection may make, then says how the connection stands.
func (s *Store) change(
	ctx context.Context, who identity.Agent, connection uuid.UUID, set string, args ...any,
) (Standing, error) {
	standing := Revoked
	err := s.org(ctx, who.Org, func(tx pgx.Tx) error {
		_, err := tx.Exec(ctx, `UPDATE bridge_agent SET `+set+
			` WHERE id = $1 AND connection_id = $2 AND status = 'active'`, append([]any{who.ID, connection}, args...)...)
		if err != nil {
			return err
		}
		standing, err = readStanding(ctx, tx, who, connection)
		return err
	})
	return standing, err
}

// Heard keeps a heartbeat.
func (s *Store) Heard(ctx context.Context, who identity.Agent, connection uuid.UUID, beat Beat) (Standing, error) {
	return s.change(ctx, who, connection, `last_seen_at = now(), paused = $3, running_jobs = $4, spool_bytes = $5`,
		beat.Paused, int64(min(beat.RunningJobs, math.MaxInt32)), int64(min(beat.SpoolBytes, math.MaxInt64))) //nolint:gosec // capped
}

// Offered keeps what the owner lets DCS read there now.
func (s *Store) Offered(
	ctx context.Context, who identity.Agent, connection uuid.UUID, resources []Resource,
) (Standing, error) {
	return s.change(ctx, who, connection, `last_seen_at = now(), resources = $3`, cleanResources(resources))
}

// Renewed remembers the agent's next certificate, and leaves the audit log's event. The current one goes on until the
// agent connects with the next.
func (s *Store) Renewed(
	ctx context.Context, who identity.Agent, connection uuid.UUID, issued ca.Issued, address netip.Addr,
) (Standing, error) {
	standing := Revoked
	err := s.org(ctx, who.Org, func(tx pgx.Tx) error {
		tag, err := tx.Exec(ctx, `
			UPDATE bridge_agent SET renewed_fingerprint = $3, renewed_not_after = $4
			WHERE id = $1 AND connection_id = $2 AND status = 'active'`, who.ID, connection, issued.Fingerprint, issued.NotAfter)
		if err != nil {
			return err
		}
		if tag.RowsAffected() == 1 {
			if err = event(ctx, tx, who, "certificate_renewed", address, map[string]string{
				"not_after": issued.NotAfter.UTC().Format(time.RFC3339),
			}); err != nil {
				return err
			}
		}
		standing, err = readStanding(ctx, tx, who, connection)
		return err
	})
	return standing, err
}

// Detach says the connection has ended. A newer one is left alone.
func (s *Store) Detach(ctx context.Context, who identity.Agent, connection uuid.UUID) error {
	return s.org(ctx, who.Org, func(tx pgx.Tx) error {
		_, err := tx.Exec(ctx, `UPDATE bridge_agent SET connection_id = NULL WHERE id = $1 AND connection_id = $2`,
			who.ID, connection)
		return err
	})
}

// ----------------------------------------------------------------------------------------------------------- changes

const (
	changesChannel = "dcs_bridge"
	firstBackoff   = time.Second
	lastBackoff    = 30 * time.Second
)

// Listen calls changed with the ID of each agent whose status or connection has changed, until ctx ends. It calls
// listening(true) each time it begins to hear, since what changed before is unknown, and listening(false) when it
// stops hearing.
func (s *Store) Listen(ctx context.Context, listening func(bool), changed func(uuid.UUID)) error {
	backoff := firstBackoff
	for ctx.Err() == nil {
		heard, err := s.listen(ctx, listening, changed)
		listening(false)
		if ctx.Err() != nil {
			break
		}
		if heard {
			backoff = firstBackoff
		}
		_ = err // whatever it was, the answer is to connect again
		select {
		case <-ctx.Done():
		case <-time.After(backoff):
		}
		backoff = min(2*backoff, lastBackoff)
	}
	return ctx.Err()
}

func (s *Store) listen(ctx context.Context, listening func(bool), changed func(uuid.UUID)) (bool, error) {
	// a connection of its own: one that waits for notifications serves nothing else
	conn, err := pgx.ConnectConfig(ctx, s.pool.Config().ConnConfig)
	if err != nil {
		return false, err
	}
	defer conn.Close(context.WithoutCancel(ctx)) //nolint:errcheck // it is given up either way
	if _, err = conn.Exec(ctx, "LISTEN "+changesChannel); err != nil {
		return false, err
	}
	listening(true)
	for {
		notification, err := conn.WaitForNotification(ctx)
		if err != nil {
			return true, err
		}
		if id, err := uuid.Parse(notification.Payload); err == nil {
			changed(id)
		}
	}
}

// ------------------------------------------------------------------------------------------------------------- text

// clean drops control characters: a name is shown to people, and Postgres refuses a NUL.
func clean(text string) string {
	return strings.TrimSpace(strings.Map(func(r rune) rune {
		if unicode.IsControl(r) {
			return -1
		}
		return r
	}, text))
}

func cleanOr(text, fallback string) string {
	if text = clean(text); text == "" {
		return fallback
	}
	return text
}

func (m Machine) clean() Machine {
	m.Hostname, m.OSVersion = cleanOr(m.Hostname, "unnamed"), clean(m.OSVersion)
	return m
}

func cleanResources(resources []Resource) []Resource {
	cleaned := make([]Resource, len(resources)) // never nil: an empty list is [] in the row
	for i, resource := range resources {
		resource.Label = cleanOr(resource.Label, "unnamed")
		cleaned[i] = resource
	}
	return cleaned
}
