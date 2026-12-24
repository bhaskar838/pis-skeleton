// Command bridge-relay runs one replica of the Bridge Relay (SPEC §5.9, ADR-0159).
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	awsconfig "github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/service/kms"

	"dcs-pis.app/bridge/protocol/jsonlog"
	"dcs-pis.app/bridge/relay/internal/ca"
	"dcs-pis.app/bridge/relay/internal/config"
	"dcs-pis.app/bridge/relay/internal/relay"
	"dcs-pis.app/bridge/relay/internal/settings"
	"dcs-pis.app/bridge/relay/internal/staging"
	"dcs-pis.app/bridge/relay/internal/store"
)

const (
	service      = "bridge-relay"
	drainWithin  = 25 * time.Second // an orchestrator waits 30 before it kills
	healthWithin = 3 * time.Second
)

func main() {
	healthy := flag.Bool("healthy", false, "ask the relay on this machine whether it is ready, and exit")
	flag.Parse()
	cfg, err := config.Load(os.Getenv)
	log := jsonlog.New(os.Stdout, service, cfg.LogLevel)
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	switch {
	case *healthy:
		err = askReady(ctx, cfg.Health)
	case err == nil:
		err = run(ctx, cfg, log)
	}
	stop()
	if err != nil {
		log.Error("stopped", slog.Any("error", err)) //nolint:sloglint // its context has ended
		os.Exit(1)
	}
}

func run(ctx context.Context, cfg config.Config, log *slog.Logger) error {
	db, err := store.Open(ctx, cfg.DatabaseURL, cfg.PairingKey, cfg.ProductionLike())
	if err != nil {
		return err
	}
	defer db.Close()
	cloud := aws.Config{Region: "us-east-1"} // what development's S3 server is asked with
	if cfg.ProductionLike() {
		if cloud, err = awsconfig.LoadDefaultConfig(ctx, awsconfig.WithRegion(cfg.AWSRegion)); err != nil {
			return err
		}
	}
	authority, certFile, keyFile, err := certificates(ctx, cfg, cloud)
	if err != nil {
		return err
	}
	panel, err := settings.New(db, log)
	if err != nil {
		return err
	}
	own, err := relay.NewServerCertificate(certFile, keyFile, log)
	if err != nil {
		return err
	}
	pieces := staging.New(cloud, staging.Options{
		Bucket: cfg.Bucket, Prefix: cfg.StagingPrefix,
		Endpoint: cfg.S3Endpoint, AccessKey: cfg.S3AccessKey, SecretKey: cfg.S3SecretKey,
	})
	r := relay.New(db, pieces, authority, panel, log, relay.DefaultTimings, own.Get)

	var listen net.ListenConfig
	public, err := listen.Listen(ctx, "tcp", cfg.Listen)
	if err != nil {
		return err
	}
	inside, err := listen.Listen(ctx, "tcp", cfg.Health)
	if err != nil {
		return err
	}
	health := &http.Server{Handler: healthHandler(r, db), ReadHeaderTimeout: healthWithin}
	go func() { _ = health.Serve(inside) }()
	defer health.Close() //nolint:errcheck // the process ends

	following, unfollow := context.WithCancel(context.WithoutCancel(ctx)) // revocations are heard while it drains too
	defer unfollow()
	go func() { _ = r.Listen(following) }()

	served := make(chan error, 1)
	go func() { served <- r.Serve(following, public) }()
	log.InfoContext(ctx, "serving", slog.String("listen", public.Addr().String()), slog.String("env", cfg.Env))
	select {
	case err := <-served:
		return err
	case <-ctx.Done():
	}
	log.InfoContext(following, "draining")
	last, cancel := context.WithTimeout(following, drainWithin)
	defer cancel()
	r.Drain(last)
	return <-served
}

// certificates opens the agent CA and finds the relay's own certificate: in KMS and files a deployment gives, or made on
// the first start of a development stack.
func certificates(ctx context.Context, cfg config.Config, cloud aws.Config) (*ca.Authority, string, string, error) {
	if !cfg.ProductionLike() {
		authority, err := ca.Dev(cfg.DevDir, cfg.DevNames)
		return authority, filepath.Join(cfg.DevDir, ca.DevServerFile), filepath.Join(cfg.DevDir, ca.DevServerKey), err
	}
	chain, err := ca.ReadChain(cfg.CAChainFile)
	if err != nil {
		return nil, "", "", err
	}
	signer, err := ca.NewKMSSigner(ctx, kms.NewFromConfig(cloud), cfg.CAKMSKey)
	if err != nil {
		return nil, "", "", err
	}
	authority, err := ca.New(signer, chain)
	return authority, cfg.TLSCertFile, cfg.TLSKeyFile, err
}

type pinger interface{ Ping(context.Context) error }

// healthHandler: /healthz says the process answers, /readyz that this replica should get connections.
func healthHandler(r *relay.Relay, db pinger) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) { answer(w, nil) })
	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, req *http.Request) {
		err := r.Ready()
		if err == nil {
			ctx, cancel := context.WithTimeout(req.Context(), healthWithin)
			defer cancel()
			if db.Ping(ctx) != nil {
				err = errors.New("the Control DB does not answer")
			}
		}
		answer(w, err)
	})
	return mux
}

func answer(w http.ResponseWriter, problem error) {
	w.Header().Set("Content-Type", "application/json")
	body := map[string]string{"status": "ok"}
	if problem != nil {
		w.WriteHeader(http.StatusServiceUnavailable)
		body = map[string]string{"status": "unavailable", "problem": problem.Error()}
	}
	_ = json.NewEncoder(w).Encode(body)
}

// askReady is the container's health check: the image holds nothing else that could ask.
func askReady(ctx context.Context, address string) error {
	_, port, err := net.SplitHostPort(address)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(ctx, healthWithin)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://"+net.JoinHostPort("127.0.0.1", port)+"/readyz", nil)
	if err != nil {
		return err
	}
	answered, err := http.DefaultClient.Do(req)
	if err != nil {
		return err
	}
	defer answered.Body.Close() //nolint:errcheck // read only for its status
	if answered.StatusCode != http.StatusOK {
		return fmt.Errorf("not ready: %d", answered.StatusCode)
	}
	return nil
}
