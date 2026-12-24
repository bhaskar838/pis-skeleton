package store

import (
	"context"
	"net/netip"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"

	"dcs-pis.app/bridge/relay/internal/identity"
)

// RolledBack is the phase whose beginning the organisation's audit log says (bridge_agent.update_phase).
const RolledBack = "rolled_back"

// Release is one that is being rolled out: what DCS signed, and to how many agents in a hundred it is offered.
type Release struct {
	Manifest, Signature []byte
	KeyID               string
	Percent             uint32
}

// Releases answers those whose rollout goes on.
func (s *Store) Releases(ctx context.Context) ([]Release, error) {
	var found []Release
	err := s.platform(ctx, func(tx pgx.Tx) error {
		rows, err := tx.Query(ctx, `
			SELECT manifest, signature, key_id, rollout_percent FROM bridge_release
			WHERE status = 'active' AND rollout_percent > 0`)
		if err != nil {
			return err
		}
		found, err = pgx.CollectRows(rows, pgx.RowToStructByPos[Release])
		return err
	})
	return found, err
}

// Updating keeps how the agent stands with a release, and since when. A release that did not work leaves the audit log's
// event.
func (s *Store) Updating(
	ctx context.Context, who identity.Agent, connection uuid.UUID, version, phase string, address netip.Addr,
) (Standing, error) {
	standing := Revoked
	err := s.org(ctx, who.Org, func(tx pgx.Tx) error {
		tag, err := tx.Exec(ctx, `
			UPDATE bridge_agent SET update_version = $3, update_phase = $4, update_at = now()
			WHERE id = $1 AND connection_id = $2 AND status = 'active'
				AND (update_version, update_phase) IS DISTINCT FROM ($3, $4)`, who.ID, connection, version, phase)
		if err != nil {
			return err
		}
		if tag.RowsAffected() == 1 && phase == RolledBack {
			if err = event(ctx, tx, who, "update_rolled_back", address, map[string]string{"version": version}); err != nil {
				return err
			}
		}
		standing, err = readStanding(ctx, tx, who, connection)
		return err
	})
	return standing, err
}
