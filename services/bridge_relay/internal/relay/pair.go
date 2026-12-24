package relay

import (
	"context"
	"errors"
	"log/slog"
	"net/netip"
	"time"
	"unicode/utf8"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/durationpb"
	"google.golang.org/protobuf/types/known/timestamppb"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/protocol/jsonlog"
	"dcs-pis.app/bridge/relay/internal/ca"
	"dcs-pis.app/bridge/relay/internal/identity"
	"dcs-pis.app/bridge/relay/internal/store"
)

const maxNameLength = 200 // PairResponse.organisation_name

var errAway = status.Error(codes.Unavailable, "try again in a moment")

func refusal(code codes.Code, reason bridgev1.PairRefusalReason, wait time.Duration) error {
	details := &bridgev1.PairRefusal{Reason: reason}
	if wait > 0 {
		details.RetryAfter = durationpb.New(wait)
	}
	refused, err := status.New(code, "not paired").WithDetails(details)
	if err != nil {
		return status.Error(codes.Internal, "internal error")
	}
	return refused.Err()
}

// Pair turns a code into an agent.
func (r *Relay) Pair(ctx context.Context, req *bridgev1.PairRequest) (*bridgev1.PairResponse, error) {
	address, _, err := caller(ctx)
	if err != nil {
		return nil, err
	}
	return r.pair(ctx, address, req)
}

// pair reads the request first, so that a broken one is told so without costing a try and without anything being said
// about its code.
func (r *Relay) pair(ctx context.Context, address netip.Addr, req *bridgev1.PairRequest) (*bridgev1.PairResponse, error) {
	if protocol.Check(req) != nil {
		return nil, refusal(codes.InvalidArgument, bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_REQUEST_NOT_VALID, 0)
	}
	if _, err := ca.CheckRequest(req.GetCsrDer()); err != nil {
		return nil, refusal(codes.InvalidArgument, bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_REQUEST_NOT_VALID, 0)
	}
	ctx, cancel := context.WithTimeout(ctx, r.timings.Store)
	defer cancel()
	values := r.panel.Now(ctx)
	wait, err := r.store.CountTry(ctx, address, values.PairingTries)
	if err != nil {
		r.log.ErrorContext(ctx, "a pairing try could not be counted", slog.Any("error", err))
		return nil, errAway
	} else if wait > 0 {
		r.log.WarnContext(ctx, "an address has spent its pairing tries")
		return nil, refusal(codes.ResourceExhausted, bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_TOO_MANY_TRIES, wait)
	}
	paired, err := r.store.Pair(ctx, req.GetPairingCode(), address, machine(req.GetHost(), req.GetAgentVersion()),
		func(who identity.Agent) (ca.Issued, error) {
			return r.ca.Issue(req.GetCsrDer(), who, values.CertificateLife)
		})
	if errors.Is(err, store.ErrCodeNotValid) {
		return nil, refusal(codes.PermissionDenied, bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_CODE_NOT_VALID, 0)
	} else if err != nil {
		r.log.ErrorContext(ctx, "a machine could not be paired", slog.Any("error", err))
		return nil, errAway
	}
	r.log.InfoContext(ctx, "paired", slog.String(jsonlog.TenantID, paired.Organisation.TenantID),
		slog.String(jsonlog.OrgID, paired.Agent.Org.String()), slog.String("agent_id", paired.Agent.ID.String()))
	return &bridgev1.PairResponse{
		AgentId:          paired.Agent.ID.String(),
		OrganisationName: clip(paired.Organisation.Name),
		Certificate:      certificate(paired.Certificate),
	}, nil
}

func certificate(issued ca.Issued) *bridgev1.Certificate {
	return &bridgev1.Certificate{ChainDer: issued.ChainDER, NotAfter: timestamppb.New(issued.NotAfter)}
}

// clip keeps an organisation's name to the contract's length.
func clip(name string) string {
	if name == "" {
		return "-"
	}
	if utf8.RuneCountInString(name) <= maxNameLength {
		return name
	}
	return string([]rune(name)[:maxNameLength])
}

var (
	systems = map[bridgev1.OperatingSystem]string{
		bridgev1.OperatingSystem_OPERATING_SYSTEM_WINDOWS: "windows",
		bridgev1.OperatingSystem_OPERATING_SYSTEM_LINUX:   "linux",
	}
	architectures = map[bridgev1.Architecture]string{
		bridgev1.Architecture_ARCHITECTURE_AMD64: "amd64",
		bridgev1.Architecture_ARCHITECTURE_ARM64: "arm64",
	}
	adapters = map[bridgev1.Adapter]string{
		bridgev1.Adapter_ADAPTER_TALLY:        "tally",
		bridgev1.Adapter_ADAPTER_SQL:          "sql",
		bridgev1.Adapter_ADAPTER_ODBC:         "odbc",
		bridgev1.Adapter_ADAPTER_FILES:        "files",
		bridgev1.Adapter_ADAPTER_REPORT_SPOOL: "report_spool",
	}
	states = map[bridgev1.ResourceState]string{
		bridgev1.ResourceState_RESOURCE_STATE_UNKNOWN:        "unknown",
		bridgev1.ResourceState_RESOURCE_STATE_READY:          "ready",
		bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE:    "unreachable",
		bridgev1.ResourceState_RESOURCE_STATE_UNAUTHORIZED:   "unauthorized",
		bridgev1.ResourceState_RESOURCE_STATE_DRIVER_MISSING: "driver_missing",
	}
	engines = map[bridgev1.DatabaseEngine]string{
		bridgev1.DatabaseEngine_DATABASE_ENGINE_POSTGRES: "postgres",
		bridgev1.DatabaseEngine_DATABASE_ENGINE_MYSQL:    "mysql",
		bridgev1.DatabaseEngine_DATABASE_ENGINE_MARIADB:  "mariadb",
		bridgev1.DatabaseEngine_DATABASE_ENGINE_MSSQL:    "mssql",
		bridgev1.DatabaseEngine_DATABASE_ENGINE_ORACLE:   "oracle",
	}
)

func machine(host *bridgev1.Host, version string) store.Machine {
	return store.Machine{
		Hostname: host.GetHostname(), OS: systems[host.GetOs()], Architecture: architectures[host.GetArchitecture()],
		OSVersion: host.GetOsVersion(), Version: version,
	}
}

func resources(inventory *bridgev1.Inventory) []store.Resource {
	all := make([]store.Resource, 0, len(inventory.GetResources()))
	for _, offered := range inventory.GetResources() {
		resource := store.Resource{
			ID: offered.GetResourceId(), Adapter: adapters[offered.GetAdapter()], Label: offered.GetLabel(),
			State: states[offered.GetState()],
		}
		if engine, ok := engines[offered.GetEngine()]; ok {
			resource.Engine = &engine
		}
		all = append(all, resource)
	}
	return all
}
