//go:build integration

// Package integration runs the relay on a real Control DB: tests/bridge makes one with control-api's migrations and two
// organisations, starts these tests, and then looks at what they left through control-api.
package integration

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"log/slog"
	"net"
	"net/netip"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/protocol/jsonlog"
	"dcs-pis.app/bridge/relay/internal/ca"
	"dcs-pis.app/bridge/relay/internal/identity"
	"dcs-pis.app/bridge/relay/internal/relay"
	"dcs-pis.app/bridge/relay/internal/settings"
	"dcs-pis.app/bridge/relay/internal/staging"
	"dcs-pis.app/bridge/relay/internal/store"
)

type organisation struct {
	ID     uuid.UUID `json:"id"`
	Tenant string    `json:"tenant"`
	Name   string    `json:"name"`
	Codes  []string  `json:"codes"`
}

type seeded struct {
	Relay  string `json:"relay"`  // dcs_control_bridge's address
	App    string `json:"app"`    // control-api's
	Worker string `json:"worker"` // the acquire worker's
	S3     struct {
		Endpoint, Bucket, AccessKey, SecretKey string
	} `json:"s3"`
	PairingKey string       `json:"pairing_key"`
	A          organisation `json:"a"`
	B          organisation `json:"b"`
	Expired    string       `json:"expired"` // a code of A's that nobody used in time
	Tries      int          `json:"tries"`   // the panel's value, which is not the default
}

var (
	given   seeded
	address = netip.MustParseAddr("203.0.113.7")
	next    atomic.Int32
)

func TestMain(m *testing.M) {
	if err := json.Unmarshal([]byte(os.Getenv("DCS_TEST_BRIDGE")), &given); err != nil {
		panic("run by tests/bridge: " + err.Error())
	}
	os.Exit(m.Run())
}

// code is the next of A's.
func code() string { return given.A.Codes[int(next.Add(1))-1] }

func open(t *testing.T) *store.Store {
	t.Helper()
	db, err := store.Open(t.Context(), given.Relay, []byte(given.PairingKey), false)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	return db
}

func authority(t *testing.T, dir string) *ca.Authority {
	t.Helper()
	made, err := ca.Dev(dir, []string{"localhost", "127.0.0.1"})
	if err != nil {
		t.Fatal(err)
	}
	return made
}

type machine struct {
	key *ecdsa.PrivateKey
	der [][]byte
}

func csr(t *testing.T) (*ecdsa.PrivateKey, []byte) {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	der, err := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{}, key)
	if err != nil {
		t.Fatal(err)
	}
	return key, der
}

var pc = store.Machine{
	Hostname: "ACCOUNTS\x00-PC", OS: "windows", Architecture: "amd64", OSVersion: "Windows Server 2016", Version: "1.0.0",
}

func pair(t *testing.T, db *store.Store, with *ca.Authority, code string) (store.Paired, error) {
	t.Helper()
	_, request := csr(t)
	return db.Pair(t.Context(), code, address, pc, func(who identity.Agent) (ca.Issued, error) {
		return with.Issue(request, who, 24*time.Hour)
	})
}

// asControlAPI runs a statement as control-api would, in the platform's scope.
func asControlAPI(t *testing.T, sql string, args ...any) {
	t.Helper()
	conn, err := pgx.Connect(t.Context(), given.App)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(context.WithoutCancel(t.Context())) //nolint:errcheck // the test's own
	err = pgx.BeginFunc(t.Context(), conn, func(tx pgx.Tx) error {
		if _, err := tx.Exec(t.Context(), `SELECT set_config('app.scope', 'platform', true)`); err != nil {
			return err
		}
		tag, err := tx.Exec(t.Context(), sql, args...)
		if err == nil && tag.RowsAffected() == 0 {
			err = errors.New("nothing changed")
		}
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
}

func eventually(t *testing.T, what string, is func() bool) {
	t.Helper()
	for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); time.Sleep(5 * time.Millisecond) {
		if is() {
			return
		}
	}
	t.Fatalf("never: %s", what)
}

func TestACodePairsOneMachineOnce(t *testing.T) {
	db, with, once := open(t), authority(t, t.TempDir()), code()
	var paired, refused atomic.Int32
	var tried sync.WaitGroup
	for range 5 {
		tried.Go(func() {
			switch got, err := pair(t, db, with, once); {
			case err == nil:
				paired.Add(1)
				if got.Agent.Org != given.A.ID || got.Organisation.TenantID != given.A.Tenant ||
					got.Organisation.Name != given.A.Name || len(got.Certificate.Fingerprint) != 32 {
					t.Errorf("%+v", got)
				}
			case errors.Is(err, store.ErrCodeNotValid):
				refused.Add(1)
			default:
				t.Error(err)
			}
		})
	}
	tried.Wait()
	if paired.Load() != 1 || refused.Load() != 4 {
		t.Errorf("paired %d, refused %d", paired.Load(), refused.Load())
	}
	for name, bad := range map[string]string{"unknown": "ZZZZ9999", "expired": given.Expired} {
		if _, err := pair(t, db, with, bad); !errors.Is(err, store.ErrCodeNotValid) {
			t.Errorf("%s: %v", name, err)
		}
	}
}

func TestACodeSurvivesAFailedSignature(t *testing.T) {
	db, with, kept := open(t), authority(t, t.TempDir()), code()
	away := errors.New("KMS is away")
	if _, err := db.Pair(t.Context(), kept, address, pc, func(identity.Agent) (ca.Issued, error) {
		return ca.Issued{}, away
	}); !errors.Is(err, away) {
		t.Fatal(err)
	}
	if _, err := pair(t, db, with, kept); err != nil {
		t.Error(err)
	}
}

func TestTriesAreCountedOverEveryReplica(t *testing.T) {
	const most = 10
	from := netip.MustParseAddr("198.51.100.9")
	replicas := []*store.Store{open(t), open(t)}
	var allowed atomic.Int32
	var tried sync.WaitGroup
	for i := range 30 {
		tried.Go(func() {
			wait, err := replicas[i%2].CountTry(t.Context(), from, most)
			if err != nil {
				t.Error(err)
			} else if wait == 0 {
				allowed.Add(1)
			} else if wait > time.Hour {
				t.Errorf("wait %s", wait)
			}
		})
	}
	tried.Wait()
	if allowed.Load() != most {
		t.Errorf("%d tries were let through", allowed.Load())
	}
	// a code that works gives its try back
	if wait, err := replicas[0].CountTry(t.Context(), address, 1); err != nil || wait != 0 {
		t.Fatal(wait, err)
	}
	if _, err := pair(t, replicas[0], authority(t, t.TempDir()), code()); err != nil {
		t.Fatal(err)
	}
	if wait, err := replicas[1].CountTry(t.Context(), address, 1); err != nil || wait != 0 {
		t.Errorf("wait %s, %v", wait, err)
	}
}

func TestAConnectionsLife(t *testing.T) {
	ctx, db := t.Context(), open(t)
	got, err := pair(t, db, authority(t, t.TempDir()), code())
	if err != nil {
		t.Fatal(err)
	}
	who, first, second := got.Agent, uuid.New(), uuid.New()
	mssql := "mssql"
	offers := []store.Resource{{ID: uuid.NewString(), Adapter: "sql", Label: "Billing", State: "ready", Engine: &mssql}}
	attach := func(connection uuid.UUID, fingerprint []byte) store.Standing {
		t.Helper()
		organisation, standing, err := db.Attach(ctx, who, connection, fingerprint, address, pc, offers)
		if err != nil {
			t.Fatal(err)
		}
		if standing == store.Current && (organisation.TenantID != given.A.Tenant || organisation.Name != given.A.Name) {
			t.Errorf("%+v", organisation)
		}
		return standing
	}
	is := func(want store.Standing, got store.Standing, err error) {
		t.Helper()
		if err != nil || got != want {
			t.Errorf("stands %d, not %d: %v", got, want, err)
		}
	}
	if attach(first, got.Certificate.Fingerprint) != store.Current {
		t.Fatal("not attached")
	}
	if attach(second, bytes.Repeat([]byte{1}, 32)) != store.Revoked {
		t.Error("attached with a certificate that is not the agent's")
	}
	// another organisation's certificate finds no such agent
	_, standing, err := db.Attach(ctx, identity.Agent{Org: given.B.ID, ID: who.ID}, second, got.Certificate.Fingerprint, address, pc, nil)
	is(store.Revoked, standing, err)

	standing, err = db.Heard(ctx, who, first, store.Beat{Paused: true, RunningJobs: 1<<32 - 1, SpoolBytes: 1<<64 - 1})
	is(store.Current, standing, err)
	standing, err = db.Offered(ctx, who, first, nil)
	is(store.Current, standing, err)

	renewed := ca.Issued{Fingerprint: bytes.Repeat([]byte{7}, 32), NotAfter: time.Now().Add(time.Hour)}
	standing, err = db.Renewed(ctx, who, first, renewed, address)
	is(store.Current, standing, err)
	if attach(second, renewed.Fingerprint) != store.Current {
		t.Error("the renewed certificate is not the agent's")
	}
	if attach(uuid.New(), got.Certificate.Fingerprint) != store.Revoked {
		t.Error("the old certificate is still the agent's")
	}
	standing, err = db.Heard(ctx, who, first, store.Beat{})
	is(store.Replaced, standing, err)
	standing, err = db.Renewed(ctx, who, first, ca.Issued{Fingerprint: bytes.Repeat([]byte{9}, 32), NotAfter: time.Now()}, address)
	is(store.Replaced, standing, err)
	if err := db.Detach(ctx, who, first); err != nil { // the older connection's end leaves the newer one
		t.Error(err)
	}
	standing, err = db.Standing(ctx, who, second)
	is(store.Current, standing, err)
	if err := db.Detach(ctx, who, second); err != nil {
		t.Error(err)
	}
	standing, err = db.Standing(ctx, who, second)
	is(store.Replaced, standing, err)
}

func TestThePanelsValuesAreRead(t *testing.T) {
	panel, err := settings.New(open(t), slog.New(slog.DiscardHandler))
	if err != nil {
		t.Fatal(err)
	}
	if got := panel.Now(t.Context()); got.PairingTries != given.Tries || got.CPUPercent != 20 {
		t.Errorf("%+v", got)
	}
}

// served is a whole relay on this machine.
type served struct {
	with    *ca.Authority
	address string
}

func serve(t *testing.T) *served {
	t.Helper()
	db, dir := open(t), t.TempDir()
	with := authority(t, dir)
	log := jsonlog.New(os.Stderr, "bridge-relay", slog.LevelWarn)
	panel, err := settings.New(db, log)
	if err != nil {
		t.Fatal(err)
	}
	own, err := relay.NewServerCertificate(filepath.Join(dir, ca.DevServerFile), filepath.Join(dir, ca.DevServerKey), log)
	if err != nil {
		t.Fatal(err)
	}
	pieces := staging.New(aws.Config{Region: "us-east-1"}, staging.Options{
		Bucket: given.S3.Bucket, Prefix: "staging/",
		Endpoint: given.S3.Endpoint, AccessKey: given.S3.AccessKey, SecretKey: given.S3.SecretKey,
	})
	r := relay.New(db, pieces, with, panel, log, relay.DefaultTimings, own.Get)
	var listen net.ListenConfig
	listener, err := listen.Listen(t.Context(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	go func() { _ = r.Serve(t.Context(), listener) }()
	go func() { _ = r.Listen(t.Context()) }()
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		r.Drain(ctx)
	})
	eventually(t, "ready", func() bool { return r.Ready() == nil })
	return &served{with: with, address: listener.Addr().String()}
}

func (s *served) dial(t *testing.T, who *machine) *grpc.ClientConn {
	t.Helper()
	config := &tls.Config{RootCAs: s.with.Pool(), ServerName: "localhost", MinVersion: tls.VersionTLS13}
	if who != nil {
		config.Certificates = []tls.Certificate{{Certificate: who.der, PrivateKey: who.key}}
	}
	conn, err := grpc.NewClient(s.address, grpc.WithTransportCredentials(credentials.NewTLS(config)))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })
	return conn
}

// agent is a machine that has paired and connected.
func (s *served) agent(t *testing.T) (
	identity.Agent, grpc.BidiStreamingClient[bridgev1.ConnectRequest, bridgev1.ConnectResponse],
) {
	t.Helper()
	host := &bridgev1.Host{
		Hostname: "FRONT-DESK", Os: bridgev1.OperatingSystem_OPERATING_SYSTEM_LINUX,
		Architecture: bridgev1.Architecture_ARCHITECTURE_ARM64, OsVersion: "Debian 13",
	}
	key, request := csr(t)
	answer, err := bridgev1.NewPairingServiceClient(s.dial(t, nil)).Pair(t.Context(), &bridgev1.PairRequest{
		PairingCode: code(), CsrDer: request, Host: host, AgentVersion: "1.0.0",
	})
	if err != nil {
		t.Fatal(err)
	}
	stream, err := bridgev1.NewAgentServiceClient(
		s.dial(t, &machine{key, answer.GetCertificate().GetChainDer()})).Connect(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	if err := stream.Send(&bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_Hello{Hello: &bridgev1.Hello{
		AgentVersion: "1.0.0", Host: host, Inventory: &bridgev1.Inventory{},
	}}}); err != nil {
		t.Fatal(err)
	}
	first, err := stream.Recv()
	if err != nil || first.GetWelcome().GetOrganisationName() != given.A.Name ||
		first.GetWelcome().GetPolicy().GetTimeZone() == "" {
		t.Fatal(first, err)
	}
	return identity.Agent{Org: given.A.ID, ID: uuid.MustParse(answer.GetAgentId())}, stream
}

// TestRevokingCutsAnAgentOff is the whole relay: a machine pairs and connects over TLS, control-api revokes it, and the
// stream ends because Postgres said so, not because the agent spoke.
func TestRevokingCutsAnAgentOff(t *testing.T) {
	who, stream := serve(t).agent(t)
	asControlAPI(t, `UPDATE bridge_agent SET status = 'revoked', revoked_at = now() WHERE id = $1`, who.ID)
	began := time.Now()
	last, err := stream.Recv()
	if err != nil || last.GetDisconnect().GetReason() != bridgev1.DisconnectReason_DISCONNECT_REASON_REVOKED {
		t.Fatal(last, err)
	}
	if took := time.Since(began); took > 5*time.Second { // a heartbeat would have been 20
		t.Errorf("cut off after %s", took)
	}
}

func TestListeningBeginsAgainWhenTheConnectionIsLost(t *testing.T) {
	db := open(t)
	var begun, lost atomic.Int32
	heard := make(chan uuid.UUID, 100)
	go func() {
		_ = db.Listen(t.Context(), func(on bool) {
			if on {
				begun.Add(1)
			} else {
				lost.Add(1)
			}
		}, func(id uuid.UUID) { heard <- id })
	}()
	eventually(t, "listening", func() bool { return begun.Load() == 1 })
	conn, err := pgx.Connect(t.Context(), given.Relay)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(context.WithoutCancel(t.Context())) //nolint:errcheck // the test's own
	if _, err := conn.Exec(t.Context(), `
		SELECT pg_terminate_backend(pid) FROM pg_stat_activity
		WHERE usename = current_user AND query = 'LISTEN dcs_bridge' AND pid <> pg_backend_pid()`); err != nil {
		t.Fatal(err)
	}
	eventually(t, "listening again", func() bool { return begun.Load() == 2 && lost.Load() == 1 })
	id := uuid.New()
	if _, err := conn.Exec(t.Context(), `SELECT pg_notify('dcs_bridge', $1)`, id.String()); err != nil {
		t.Fatal(err)
	}
	for {
		select {
		case got := <-heard:
			if got == id {
				return
			}
		case <-time.After(10 * time.Second):
			t.Fatal("not heard")
		}
	}
}
