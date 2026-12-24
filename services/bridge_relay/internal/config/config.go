// Package config reads what a deployment gives the relay: addresses, files and keys. Everything an operator decides
// (how long, how often, how many) is a panel value instead (package settings, ADR-0011).
package config

import (
	"errors"
	"fmt"
	"log/slog"
	"strings"
)

// Config is one replica's.
type Config struct {
	Env      string // local, ci, staging or prod
	LogLevel slog.Level
	Listen   string // the public side: TLS, passed through by the load balancer
	Health   string // /healthz and /readyz, for the load balancer and the orchestrator only

	DatabaseURL string // dcs_control_bridge's; a secret
	PairingKey  []byte // DCS_BRIDGE_PAIRING_KEY, the one control-api has

	// Staging and production: the relay's own certificate from a public CA, and the agent CA, whose key is in KMS.
	TLSCertFile, TLSKeyFile string
	CAChainFile, CAKMSKey   string
	AWSRegion               string

	// Where the pieces agents send go (ADR-0160).
	Bucket, StagingPrefix string

	// Development and CI: a folder where the relay makes itself a CA and a certificate for DevNames, and an S3 server
	// with a key. In staging and production the relay's role signs its requests.
	DevDir                               string
	DevNames                             []string
	S3Endpoint, S3AccessKey, S3SecretKey string
}

// ProductionLike environments never run on a key kept in a file.
func (c Config) ProductionLike() bool { return c.Env == "staging" || c.Env == "prod" }

const minPairingKey = 32

// Load reads the environment. Its errors name variables, never what is in them.
func Load(getenv func(string) string) (Config, error) {
	or := func(name, fallback string) string {
		if value := getenv(name); value != "" {
			return value
		}
		return fallback
	}
	c := Config{
		Env:         or("DCS_ENV", "local"),
		Listen:      or("DCS_BRIDGE_LISTEN", ":8443"),
		Health:      or("DCS_BRIDGE_HEALTH_LISTEN", ":8081"),
		DatabaseURL: getenv("DCS_CONTROL_DB_URL"),
		PairingKey:  []byte(getenv("DCS_BRIDGE_PAIRING_KEY")),
		TLSCertFile: getenv("DCS_BRIDGE_TLS_CERT_FILE"),
		TLSKeyFile:  getenv("DCS_BRIDGE_TLS_KEY_FILE"),
		CAChainFile: getenv("DCS_BRIDGE_CA_CHAIN_FILE"),
		CAKMSKey:    getenv("DCS_BRIDGE_CA_KMS_KEY"),
		AWSRegion:   getenv("DCS_AWS_REGION"),
		DevDir:      getenv("DCS_BRIDGE_DEV_DIR"),

		Bucket:        getenv("DCS_S3_BUCKET"),
		StagingPrefix: or("DCS_S3_STAGING_PREFIX", "staging/"), // as control-api and the workers have it
		S3Endpoint:    getenv("DCS_S3_ENDPOINT"),
		S3AccessKey:   getenv("DCS_S3_ACCESS_KEY"),
		S3SecretKey:   getenv("DCS_S3_SECRET_KEY"),
	}
	for _, name := range strings.Split(or("DCS_BRIDGE_DEV_NAMES", "localhost,127.0.0.1"), ",") {
		if name = strings.TrimSpace(name); name != "" {
			c.DevNames = append(c.DevNames, name)
		}
	}
	var problems []error
	switch c.Env {
	case "local", "ci", "staging", "prod":
	default:
		problems = append(problems, errors.New("DCS_ENV is local, ci, staging or prod"))
	}
	level := or("DCS_LOG_LEVEL", "INFO")
	if strings.EqualFold(level, "WARNING") { // as Python's services write it
		level = "WARN"
	}
	if err := c.LogLevel.UnmarshalText([]byte(level)); err != nil {
		problems = append(problems, errors.New("DCS_LOG_LEVEL is DEBUG, INFO, WARNING or ERROR"))
	}
	if c.DatabaseURL == "" {
		problems = append(problems, errors.New("DCS_CONTROL_DB_URL is not set"))
	}
	if len(c.PairingKey) < minPairingKey {
		problems = append(problems, fmt.Errorf("DCS_BRIDGE_PAIRING_KEY must be at least %d characters", minPairingKey))
	}
	if c.Bucket == "" {
		problems = append(problems, errors.New("DCS_S3_BUCKET is not set"))
	}
	if c.ProductionLike() {
		problems = append(problems, c.productionProblems()...)
	} else {
		if c.DevDir == "" {
			problems = append(problems, errors.New("DCS_BRIDGE_DEV_DIR is not set"))
		}
		if c.S3Endpoint == "" {
			problems = append(problems, errors.New("DCS_S3_ENDPOINT is not set"))
		}
	}
	return c, errors.Join(problems...)
}

func (c Config) productionProblems() []error {
	var problems []error
	if c.DevDir != "" {
		problems = append(problems, errors.New("DCS_BRIDGE_DEV_DIR is for development only: the agent CA's key is in KMS"))
	}
	if c.S3Endpoint != "" || c.S3AccessKey != "" || c.S3SecretKey != "" {
		problems = append(problems, errors.New("DCS_S3_ENDPOINT and its keys are for development only: the relay's role signs"))
	}
	for name, value := range map[string]string{
		"DCS_BRIDGE_TLS_CERT_FILE": c.TLSCertFile, "DCS_BRIDGE_TLS_KEY_FILE": c.TLSKeyFile,
		"DCS_BRIDGE_CA_CHAIN_FILE": c.CAChainFile, "DCS_BRIDGE_CA_KMS_KEY": c.CAKMSKey, "DCS_AWS_REGION": c.AWSRegion,
	} {
		if value == "" {
			problems = append(problems, fmt.Errorf("%s is not set", name))
		}
	}
	return problems
}
