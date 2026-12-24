package identity_test

import (
	"crypto/x509"
	"net/url"
	"strings"
	"testing"

	"github.com/google/uuid"

	"dcs-pis.app/bridge/relay/internal/identity"
)

func TestAnAgentIsReadBackFromItsURI(t *testing.T) {
	who := identity.Agent{Org: uuid.New(), ID: uuid.New()}
	got, err := identity.FromCertificate(&x509.Certificate{URIs: []*url.URL{who.URI()}})
	if err != nil || got != who {
		t.Errorf("%+v, %v", got, err)
	}
}

func TestOtherCertificatesNameNoAgent(t *testing.T) {
	who := identity.Agent{Org: uuid.New(), ID: uuid.New()}
	good := who.URI().String()
	for name, uris := range map[string][]string{
		"none":                  nil,
		"two":                   {good, good},
		"another scheme":        {strings.Replace(good, "spiffe:", "https:", 1)},
		"another trust domain":  {strings.Replace(good, "bridge.", "", 1)},
		"no agent":              {strings.Split(good, "/agent/")[0]},
		"something after it":    {good + "/admin"},
		"the other way round":   {strings.NewReplacer("/org/", "/agent/", "/agent/", "/org/").Replace(good)},
		"not a UUID":            {strings.Replace(good, who.ID.String(), "1", 1)},
		"a UUID written anew":   {strings.Replace(good, who.ID.String(), strings.ToUpper(who.ID.String())+"", 1)},
		"a query":               {good + "?org=" + uuid.NewString()},
		"a user in the address": {strings.Replace(good, "spiffe://", "spiffe://a@", 1)},
	} {
		cert := &x509.Certificate{}
		for _, text := range uris {
			uri, err := url.Parse(text)
			if err != nil {
				t.Fatal(err)
			}
			cert.URIs = append(cert.URIs, uri)
		}
		if name == "a UUID written anew" && strings.ToUpper(who.ID.String()) == who.ID.String() {
			continue // no letter in it
		}
		if got, err := identity.FromCertificate(cert); err == nil {
			t.Errorf("%s: read as %+v", name, got)
		}
	}
}
