// Package identity says who an agent is: its organisation and its own ID, in the one URI of its certificate. Nothing an
// agent sends can say otherwise (ADR-0157).
package identity

import (
	"crypto/x509"
	"errors"
	"fmt"
	"net/url"
	"strings"

	"github.com/google/uuid"
)

const trustDomain = "bridge.dcs-pis.app"

// Agent is a paired machine.
type Agent struct {
	Org uuid.UUID
	ID  uuid.UUID
}

// ErrNotAnAgent is a certificate that does not name an agent the way this deployment writes it.
var ErrNotAnAgent = errors.New("the certificate names no agent")

// URI is the certificate's only name: spiffe://bridge.dcs-pis.app/org/<id>/agent/<id>.
func (a Agent) URI() *url.URL {
	return &url.URL{Scheme: "spiffe", Host: trustDomain, Path: fmt.Sprintf("/org/%s/agent/%s", a.Org, a.ID)}
}

// FromCertificate reads what URI wrote. The certificate's chain has been verified before.
func FromCertificate(cert *x509.Certificate) (Agent, error) {
	if len(cert.URIs) != 1 {
		return Agent{}, ErrNotAnAgent
	}
	uri := cert.URIs[0]
	parts := strings.Split(uri.Path, "/")
	if uri.Scheme != "spiffe" || uri.Host != trustDomain || len(parts) != 5 || parts[1] != "org" || parts[3] != "agent" {
		return Agent{}, ErrNotAnAgent
	}
	org, orgErr := uuid.Parse(parts[2])
	id, idErr := uuid.Parse(parts[4])
	found := Agent{Org: org, ID: id}
	if orgErr != nil || idErr != nil || found.URI().String() != uri.String() {
		return Agent{}, ErrNotAnAgent
	}
	return found, nil
}
