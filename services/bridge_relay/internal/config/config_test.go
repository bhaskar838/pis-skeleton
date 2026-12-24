package config_test

import (
	"log/slog"
	"maps"
	"strings"
	"testing"

	"dcs-pis.app/bridge/relay/internal/config"
)

func load(values map[string]string) (config.Config, error) {
	return config.Load(func(name string) string { return values[name] })
}

func with(base map[string]string, name, value string) map[string]string {
	next := maps.Clone(base)
	next[name] = value
	return next
}

const secret = "a-pairing-key-that-is-long-enough-0123"

var (
	local = map[string]string{
		"DCS_CONTROL_DB_URL": "postgresql://u:p@db/x", "DCS_BRIDGE_PAIRING_KEY": secret, "DCS_BRIDGE_DEV_DIR": "/var/ca",
		"DCS_S3_BUCKET": "b", "DCS_S3_ENDPOINT": "http://s3:9000",
	}
	prod = map[string]string{
		"DCS_ENV": "prod", "DCS_CONTROL_DB_URL": "postgresql://u:p@db/x", "DCS_BRIDGE_PAIRING_KEY": secret,
		"DCS_BRIDGE_TLS_CERT_FILE": "c", "DCS_BRIDGE_TLS_KEY_FILE": "k", "DCS_BRIDGE_CA_CHAIN_FILE": "a",
		"DCS_BRIDGE_CA_KMS_KEY": "alias/dcs-bridge-ca", "DCS_AWS_REGION": "ap-south-1", "DCS_S3_BUCKET": "b",
	}
)

func TestDefaults(t *testing.T) {
	c, err := load(local)
	if err != nil {
		t.Fatal(err)
	}
	if c.Env != "local" || c.Listen != ":8443" || c.LogLevel != slog.LevelInfo || c.ProductionLike() || len(c.DevNames) != 2 {
		t.Errorf("%+v", c)
	}
	if c, err = load(with(local, "DCS_LOG_LEVEL", "WARNING")); err != nil || c.LogLevel != slog.LevelWarn {
		t.Errorf("%+v, %v", c, err)
	}
	if c, err = load(prod); err != nil || !c.ProductionLike() {
		t.Errorf("%+v, %v", c, err)
	}
}

func TestWhatIsRefused(t *testing.T) {
	cases := map[string]struct {
		values map[string]string
		says   string
	}{
		"no database":              {with(local, "DCS_CONTROL_DB_URL", ""), "DCS_CONTROL_DB_URL"},
		"a short key":              {with(local, "DCS_BRIDGE_PAIRING_KEY", "short"), "DCS_BRIDGE_PAIRING_KEY"},
		"no folder":                {with(local, "DCS_BRIDGE_DEV_DIR", ""), "DCS_BRIDGE_DEV_DIR"},
		"no bucket":                {with(prod, "DCS_S3_BUCKET", ""), "DCS_S3_BUCKET"},
		"no S3 server":             {with(local, "DCS_S3_ENDPOINT", ""), "DCS_S3_ENDPOINT"},
		"a key for S3":             {with(prod, "DCS_S3_ACCESS_KEY", "AKIAEXAMPLE"), "role signs"},
		"an unknown environment":   {with(local, "DCS_ENV", "production"), "DCS_ENV"},
		"an unknown level":         {with(local, "DCS_LOG_LEVEL", "LOUD"), "DCS_LOG_LEVEL"},
		"a CA in a file":           {with(prod, "DCS_BRIDGE_DEV_DIR", "/var/ca"), "KMS"},
		"no CA key":                {with(prod, "DCS_BRIDGE_CA_KMS_KEY", ""), "DCS_BRIDGE_CA_KMS_KEY"},
		"no certificate":           {with(prod, "DCS_BRIDGE_TLS_CERT_FILE", ""), "DCS_BRIDGE_TLS_CERT_FILE"},
		"staging is as production": {with(local, "DCS_ENV", "staging"), "DCS_BRIDGE_CA_KMS_KEY"},
	}
	for name, c := range cases {
		_, err := load(c.values)
		if err == nil || !strings.Contains(err.Error(), c.says) {
			t.Errorf("%s: %v", name, err)
		} else if strings.Contains(err.Error(), "u:p@") {
			t.Errorf("%s: the error holds a value: %v", name, err)
		}
	}
}
