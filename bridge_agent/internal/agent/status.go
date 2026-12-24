package agent

import (
	"crypto/x509"
	"errors"
	"net"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"dcs-pis.app/bridge/agent/internal/link"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// State is what the agent is doing about its connection.
type State string

// The states the local page shows.
const (
	NotPaired  State = "not_paired"
	Connecting State = "connecting"
	Connected  State = "connected"
	Waiting    State = "waiting" // for NextTry
)

// Problem is why the agent is not connected, as the local page words it. No error's text goes there.
type Problem string

// The problems the local page explains.
const (
	NoProblem          Problem = ""
	Revoked            Problem = "revoked" // from DCS: this machine must be paired again
	Replaced           Problem = "replaced"
	AgentTooOld        Problem = "agent_too_old"
	NotActive          Problem = "organisation_not_active"
	CertificateRefused Problem = "certificate_refused"
	CertificateEnded   Problem = "certificate_ended" // off for too long: this machine must be paired again
	ProxySignIn        Problem = "proxy_sign_in"
	ProxyRefused       Problem = "proxy_refused"
	WrongClock         Problem = "wrong_clock"
	NotTheRelay        Problem = "not_the_relay" // something between opens TLS
	NoNetwork          Problem = "no_network"
	RelayAway          Problem = "relay_away"
)

// Problems are all of them, for whoever words them.
func Problems() []Problem {
	return []Problem{
		Revoked, Replaced, AgentTooOld, NotActive, CertificateRefused, CertificateEnded, ProxySignIn, ProxyRefused, WrongClock,
		NotTheRelay, NoNetwork, RelayAway,
	}
}

// Status is how the agent stands.
type Status struct {
	State          State
	Problem        Problem
	Since          time.Time
	NextTry        time.Time
	AgentID        string
	Organisation   string
	OrganisationID string
	CertificateEnd time.Time
	Paused         bool
	RunningJobs    uint32
	WaitingBytes   uint64
}

// ProblemOf says what kept the agent from the relay.
func ProblemOf(err error) Problem {
	var certificate *x509.CertificateInvalidError
	var authority *x509.UnknownAuthorityError
	var hostname *x509.HostnameError
	var proxy *link.ProxyError
	var network *net.OpError
	var name *net.DNSError
	var end *disconnected
	switch {
	case err == nil:
		return NoProblem
	case errors.As(err, &end):
		return ends[end.reason]
	case errors.Is(err, link.ErrProxySignIn):
		return ProxySignIn
	case errors.As(err, &proxy):
		return ProxyRefused
	case errors.Is(err, link.ErrCertificateRefused), status.Code(err) == codes.Unauthenticated:
		return CertificateRefused
	case asValue(err, &certificate) && certificate.Reason == x509.Expired:
		return WrongClock // the relay's certificate is a public CA's and kept in date: this machine's clock is not
	case asValue(err, &certificate), asValue(err, &authority), asValue(err, &hostname):
		return NotTheRelay
	case errors.As(err, &name), errors.As(err, &network):
		return NoNetwork
	default:
		return RelayAway
	}
}

// asValue finds an error that crypto/x509 returns by value.
func asValue[E error](err error, into **E) bool {
	var found E
	if errors.As(err, &found) {
		*into = &found
		return true
	}
	return false
}

var ends = map[bridgev1.DisconnectReason]Problem{
	bridgev1.DisconnectReason_DISCONNECT_REASON_REVOKED:                 Revoked,
	bridgev1.DisconnectReason_DISCONNECT_REASON_REPLACED:                Replaced,
	bridgev1.DisconnectReason_DISCONNECT_REASON_DRAINING:                NoProblem,
	bridgev1.DisconnectReason_DISCONNECT_REASON_AGENT_TOO_OLD:           AgentTooOld,
	bridgev1.DisconnectReason_DISCONNECT_REASON_PROTOCOL_ERROR:          RelayAway,
	bridgev1.DisconnectReason_DISCONNECT_REASON_ORGANISATION_NOT_ACTIVE: NotActive,
}
