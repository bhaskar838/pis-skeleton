package relay_test

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"log/slog"
	"net"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/encoding/protowire"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/protocol/jsonlog"
	"dcs-pis.app/bridge/relay/internal/ca"
	"dcs-pis.app/bridge/relay/internal/identity"
	"dcs-pis.app/bridge/relay/internal/relay"
	"dcs-pis.app/bridge/relay/internal/settings"
)

const job = "0b9f5c1e-3a55-4f5e-9d0b-0d3f0c4a7e11"

func refusedFor(t *testing.T, err error) (codes.Code, *bridgev1.PairRefusal) {
	t.Helper()
	answer := status.Convert(err)
	for _, detail := range answer.Details() {
		if refusal, ok := detail.(*bridgev1.PairRefusal); ok {
			if err := protocol.Check(refusal); err != nil {
				t.Error(err)
			}
			return answer.Code(), refusal
		}
	}
	return answer.Code(), nil
}

func TestAMachineIsPairedThenConnects(t *testing.T) {
	b := start(t, quick)
	key := newKey(t)
	answer, err := bridgev1.NewPairingServiceClient(b.dial(nil)).Pair(t.Context(), pairRequest(t, key, b.code("AB23CDEF")))
	if err != nil {
		t.Fatal(err)
	}
	if err := protocol.Check(answer); err != nil {
		t.Error(err)
	}
	cert, err := x509.ParseCertificate(answer.GetCertificate().GetChainDer()[0])
	if err != nil {
		t.Fatal(err)
	}
	who, err := identity.FromCertificate(cert)
	if err != nil || who.Org != b.org || who.ID.String() != answer.GetAgentId() || answer.GetOrganisationName() != "Asha Fitness" {
		t.Errorf("%+v, %v", answer, err)
	}
	if got := b.memory.agent(answer.GetAgentId()).machine; got.Hostname != "ACCOUNTS-PC" || got.OS != "windows" ||
		got.Architecture != "amd64" || got.Version != "1.0.0" {
		t.Errorf("%+v", got)
	}

	stream, welcome := b.connected(&machineKey{key: key, der: answer.GetCertificate().GetChainDer()})
	policy := welcome.GetPolicy()
	if welcome.GetAgentId() != answer.GetAgentId() || welcome.GetOrganisationName() != "Asha Fitness" ||
		time.Since(welcome.GetRelayTime().AsTime()).Abs() > time.Minute {
		t.Errorf("%+v", welcome)
	}
	if policy.GetTimeZone() != "Asia/Kolkata" || policy.GetCpuPercent() != 20 || policy.GetSpoolMaxBytes() != 1<<30 ||
		len(policy.GetBusinessHours()) != 1 || policy.GetHeartbeatEvery().AsDuration() != quick.Heartbeat {
		t.Errorf("%+v", policy)
	}
	if window := policy.GetMaintenanceWindow(); len(window.GetDays()) != 7 || window.GetStartMinute() != 300 ||
		window.GetEndMinute() != 480 || policy.GetUpdateTrial().AsDuration() != 15*time.Minute ||
		policy.GetUpdatePatience().AsDuration() != 72*time.Hour {
		t.Errorf("%+v", policy)
	}
	b.send(stream, heartbeat(2))
	b.eventually("the heartbeat", func() bool {
		beats := b.memory.agent(answer.GetAgentId()).beats
		return len(beats) == 1 && beats[0].RunningJobs == 2
	})
	kept := b.memory.agent(answer.GetAgentId())
	if kept.connection == uuid.Nil || len(kept.resources) != 1 || kept.resources[0].Adapter != "tally" ||
		kept.resources[0].State != "ready" || kept.resources[0].Engine != nil || kept.machine.Version != "1.0.1" {
		t.Errorf("%+v", kept)
	}
	if err := stream.CloseSend(); err != nil {
		t.Fatal(err)
	}
	b.eventually("detached", func() bool { return b.memory.agent(answer.GetAgentId()).connection == uuid.Nil })
}

func TestPairingIsRefused(t *testing.T) {
	b := start(t, quick)
	client := bridgev1.NewPairingServiceClient(b.dial(nil))
	b.code("AB23CDEF")
	notValid := bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_REQUEST_NOT_VALID
	broken := pairRequest(t, newKey(t), "AB23CDEF")
	broken.CsrDer = []byte("not a request")
	for name, req := range map[string]*bridgev1.PairRequest{
		"a code nobody types": pairRequest(t, newKey(t), "ab23cdef"), "a broken request": broken, "nothing": {},
	} {
		_, err := client.Pair(t.Context(), req)
		if code, refusal := refusedFor(t, err); code != codes.InvalidArgument || refusal.GetReason() != notValid {
			t.Errorf("%s: %v", name, err)
		}
	}
	// none of those was a try; three wrong codes are, and then the right one is not looked at
	for range 3 {
		_, err := client.Pair(t.Context(), pairRequest(t, newKey(t), "ZZZZ9999"))
		if code, refusal := refusedFor(t, err); code != codes.PermissionDenied ||
			refusal.GetReason() != bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_CODE_NOT_VALID {
			t.Errorf("%v", err)
		}
	}
	_, err := client.Pair(t.Context(), pairRequest(t, newKey(t), "AB23CDEF"))
	if code, refusal := refusedFor(t, err); code != codes.ResourceExhausted ||
		refusal.GetReason() != bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_TOO_MANY_TRIES ||
		refusal.GetRetryAfter().AsDuration() != 20*time.Minute {
		t.Errorf("%v", err)
	}
	if text := b.logs.String(); strings.Contains(text, "ZZZZ9999") || strings.Contains(text, "AB23CDEF") ||
		strings.Contains(text, "127.0.0.1") {
		t.Errorf("a code or an address was logged: %s", text)
	}
}

func TestTheControlDBAway(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	stream, _ := b.connected(who)
	b.send(stream, heartbeat(0)) // kept: the relay has looked at the agent's jobs, which it cannot do without
	b.eventually("the first heartbeat", func() bool { return len(b.memory.agent(who.id).beats) == 1 })
	b.memory.mu.Lock()
	b.memory.away = errors.New("connection refused")
	b.memory.mu.Unlock()
	if _, err := bridgev1.NewPairingServiceClient(b.dial(nil)).Pair(t.Context(), pairRequest(t, newKey(t), "AB23CDEF")); status.
		Code(err) != codes.Unavailable {
		t.Errorf("pairing: %v", err)
	}
	other := b.open(who)
	b.send(other, hello())
	if _, err := other.Recv(); status.Code(err) != codes.Unavailable {
		t.Errorf("connecting: %v", err)
	}
	b.send(stream, heartbeat(1)) // the one that is open goes on
	b.eventually("a heartbeat that is not kept", func() bool {
		b.memory.mu.Lock()
		defer b.memory.mu.Unlock()
		return b.memory.missed == 1
	})
	if !strings.Contains(b.logs.String(), "the Control DB did not answer") {
		t.Error("nothing says so")
	}
	b.memory.mu.Lock()
	b.memory.away = nil
	b.memory.mu.Unlock()
	b.send(stream, heartbeat(2))
	b.eventually("the next heartbeat", func() bool { return len(b.memory.agent(who.id).beats) == 2 })
}

func TestOnlyThisCAsAgentsConnect(t *testing.T) {
	b := start(t, quick)
	if _, err := b.open(nil).Recv(); status.Code(err) != codes.Unauthenticated {
		t.Errorf("without a certificate: %v", err)
	}
	stranger, err := ca.Dev(t.TempDir(), nil)
	if err != nil {
		t.Fatal(err)
	}
	key := newKey(t)
	forged, err := stranger.Issue(csr(t, key), identity.Agent{Org: b.org, ID: uuid.New()}, time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	stream, err := bridgev1.NewAgentServiceClient(b.dial(&machineKey{key: key, der: forged.ChainDER})).Connect(t.Context())
	if err == nil {
		_, err = stream.Recv()
	}
	if status.Code(err) != codes.Unavailable { // the handshake failed
		t.Errorf("another CA's certificate: %v", err)
	}
	// and it is told so, though it has begun to speak and goes on
	conn, err := (&tls.Dialer{Config: &tls.Config{
		RootCAs: b.roots, ServerName: "localhost", MinVersion: tls.VersionTLS13, NextProtos: []string{"h2"},
		Certificates: []tls.Certificate{{Certificate: forged.ChainDER, PrivateKey: key}},
	}}).DialContext(t.Context(), "tcp", b.address)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close() //nolint:errcheck // a test's
	for range 3 {
		if _, err := conn.Write(make([]byte, 10_000)); err != nil {
			t.Fatalf("hung up on: %v", err)
		}
		time.Sleep(30 * time.Millisecond)
	}
	var alert *net.OpError
	if _, err := conn.Read(make([]byte, 1)); !errors.As(err, &alert) || alert.Op != "remote error" {
		t.Errorf("it is not told why: %v", err)
	}
	// pairing with a certificate is allowed: a machine paired again has its old one
	who := b.paired()
	if _, err := bridgev1.NewPairingServiceClient(b.dial(who)).Pair(t.Context(), pairRequest(t, newKey(t), b.code("H7KMNPQR"))); err != nil {
		t.Error(err)
	}
}

func TestTransportRules(t *testing.T) {
	b := start(t, quick)
	for name, config := range map[string]*tls.Config{
		"TLS 1.2":          {RootCAs: b.roots, ServerName: "localhost", MaxVersion: tls.VersionTLS12, NextProtos: []string{"h2"}},
		"another protocol": {RootCAs: b.roots, ServerName: "localhost", NextProtos: []string{"ftp"}, MinVersion: tls.VersionTLS13},
	} {
		conn, err := (&tls.Dialer{Config: config}).DialContext(t.Context(), "tcp", b.address)
		if err == nil {
			_, err = conn.Read(make([]byte, 1))
			_ = conn.Close()
		}
		if err == nil {
			t.Errorf("%s: served", name)
		}
	}
	b.paired() // and the next one is served
}

func TestARevokedAgentIsCutOffAtOnce(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	stream, _ := b.connected(who)
	b.memory.revoke(who.id)
	if end := b.goodbye(stream); end.GetReason() != bridgev1.DisconnectReason_DISCONNECT_REASON_REVOKED {
		t.Errorf("%v", end)
	}
	again := b.open(who)
	b.send(again, hello())
	if end := b.goodbye(again); end.GetReason() != bridgev1.DisconnectReason_DISCONNECT_REASON_REVOKED {
		t.Errorf("%v", end)
	}
}

func TestTheNewerConnectionStays(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	first, _ := b.connected(who)
	second, _ := b.connected(who)
	if end := b.goodbye(first); end.GetReason() != bridgev1.DisconnectReason_DISCONNECT_REASON_REPLACED {
		t.Errorf("%v", end)
	}
	b.send(second, heartbeat(7))
	b.eventually("the newer one is served", func() bool {
		agent := b.memory.agent(who.id)
		return agent.connection != uuid.Nil && len(agent.beats) == 1
	})
}

func TestAnInactiveOrganisationIsNotServed(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	stream, _ := b.connected(who)
	b.memory.mu.Lock()
	b.memory.suspended[b.org] = true
	b.memory.mu.Unlock()
	b.send(stream, heartbeat(0))
	reason := bridgev1.DisconnectReason_DISCONNECT_REASON_ORGANISATION_NOT_ACTIVE
	if end := b.goodbye(stream); end.GetReason() != reason || end.GetRetryAfter().AsDuration() != time.Hour {
		t.Errorf("%v", end)
	}
	again := b.open(who)
	b.send(again, hello())
	if end := b.goodbye(again); end.GetReason() != reason {
		t.Errorf("%v", end)
	}
}

func TestACertificateIsRenewedOverTheStream(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	stream, _ := b.connected(who)
	next := newKey(t)
	b.send(stream, &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_RenewCertificate{
		RenewCertificate: &bridgev1.RenewCertificate{CsrDer: csr(t, next)},
	}})
	issued := b.receive(stream).GetCertificate()
	if issued == nil {
		t.Fatal("no certificate")
	}
	renewed := &machineKey{id: who.id, key: next, der: issued.GetChainDer()}
	b.connected(who) // the old one is good until the new one is used
	b.connected(renewed)
	old := b.open(who)
	b.send(old, hello())
	if end := b.goodbye(old); end.GetReason() != bridgev1.DisconnectReason_DISCONNECT_REASON_REVOKED {
		t.Errorf("the old certificate after the new one was used: %v", end)
	}
	b.connected(renewed)
}

func TestWhatBreaksTheProtocolEndsTheStream(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	flood := slices.Repeat([]*bridgev1.ConnectRequest{heartbeat(0)}, 40)
	badRenewal := &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_RenewCertificate{
		RenewCertificate: &bridgev1.RenewCertificate{CsrDer: []byte("x")},
	}}
	for name, sent := range map[string][]*bridgev1.ConnectRequest{
		"no Hello first":     {heartbeat(0)},
		"an invalid Hello":   {{Message: &bridgev1.ConnectRequest_Hello{Hello: &bridgev1.Hello{}}}},
		"a second Hello":     {hello(), hello()},
		"an empty message":   {hello(), {}},
		"an invalid renewal": {hello(), badRenewal},
		"a flood":            append([]*bridgev1.ConnectRequest{hello()}, flood...),
	} {
		stream := b.open(who)
		for _, msg := range sent {
			b.send(stream, msg)
		}
		if end := b.goodbye(stream); end.GetReason() != bridgev1.DisconnectReason_DISCONNECT_REASON_PROTOCOL_ERROR {
			t.Errorf("%s: %v", name, end)
		}
	}
}

func TestANewerAgentsMessageIsIgnored(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	stream, _ := b.connected(who)
	newer := &bridgev1.ConnectRequest{}
	newer.ProtoReflect().SetUnknown(protowire.AppendBytes(protowire.AppendTag(nil, 900, protowire.BytesType), []byte("x")))
	b.send(stream, newer)
	b.send(stream, heartbeat(3))
	b.eventually("the heartbeat after it", func() bool { return len(b.memory.agent(who.id).beats) == 1 })
}

func TestJobsTheRelayDoesNotKnowAreClosed(t *testing.T) {
	b := start(t, quick)
	stream, _ := b.connected(b.paired(), &bridgev1.HeldJob{JobId: job, Attempt: 2})
	closed := func(attempt uint32) {
		t.Helper()
		if got := b.receive(stream).GetJobClosed(); got.GetJobId() != job || got.GetAttempt() != attempt {
			t.Errorf("%v", got)
		}
	}
	closed(2)
	sum := make([]byte, 32)
	b.send(stream, &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_JobAccepted{
		JobAccepted: &bridgev1.JobAccepted{JobId: job, Attempt: 3},
	}})
	closed(3)
	b.send(stream, &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_Chunk{Chunk: &bridgev1.Chunk{
		JobId: job, Attempt: 4, Compression: bridgev1.Compression_COMPRESSION_NONE, Data: []byte("x"), Sha256: sum,
	}}})
	closed(4)
	b.send(stream, &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_JobFinished{JobFinished: &bridgev1.JobFinished{
		JobId: job, Attempt: 5, Outcome: bridgev1.JobOutcome_JOB_OUTCOME_CANCELLED,
	}}})
	closed(5)
}

func TestTheInventoryIsKeptWhole(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	stream, _ := b.connected(who)
	b.send(stream, &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_Inventory{Inventory: &bridgev1.Inventory{
		Resources: []*bridgev1.Resource{{
			ResourceId: job, Adapter: bridgev1.Adapter_ADAPTER_SQL, Label: "Billing",
			Engine: bridgev1.DatabaseEngine_DATABASE_ENGINE_MSSQL, State: bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE,
		}},
	}}})
	b.eventually("the new inventory", func() bool {
		kept := b.memory.agent(who.id).resources
		return len(kept) == 1 && kept[0].Adapter == "sql" && *kept[0].Engine == "mssql" && kept[0].State == "unreachable"
	})
}

func TestAChangedPanelValueReachesAgents(t *testing.T) {
	b := start(t, quick)
	stream, _ := b.connected(b.paired())
	b.panel.change(func(v *settings.Values) { v.CPUPercent, v.BusinessDays, v.UpdateStart = 55, nil, v.UpdateEnd })
	if policy := b.receive(stream).GetPolicy(); policy.GetCpuPercent() != 55 || len(policy.GetBusinessHours()) != 0 ||
		policy.GetMaintenanceWindow() != nil {
		t.Errorf("%v", policy)
	}
}

func TestSilenceEndsAConnection(t *testing.T) {
	timings := quick
	timings.Heartbeat, timings.Hello = 5*time.Second, 50*time.Millisecond
	b := start(t, timings)
	who := b.paired()
	if _, err := b.open(who).Recv(); status.Code(err) != codes.DeadlineExceeded {
		t.Errorf("no Hello: %v", err)
	}
}

func TestDrainingSendsAgentsElsewhere(t *testing.T) {
	b := start(t, quick)
	stream, _ := b.connected(b.paired())
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	go b.relay.Drain(ctx)
	end := b.goodbye(stream)
	if wait := end.GetRetryAfter().AsDuration(); end.GetReason() != bridgev1.DisconnectReason_DISCONNECT_REASON_DRAINING ||
		wait < time.Second || wait > 11*time.Second {
		t.Errorf("%v", end)
	}
	select {
	case err := <-b.served:
		if err != nil {
			t.Error(err)
		}
	case <-ctx.Done():
		t.Error("still serving")
	}
	if b.relay.Ready() == nil {
		t.Error("a draining replica said it was ready")
	}
}

func TestOneCallsFaultIsItsOwn(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	stream, _ := b.connected(who)
	b.memory.panicsOn = "ZZZZ9999"
	_, err := bridgev1.NewPairingServiceClient(b.dial(nil)).Pair(t.Context(), pairRequest(t, newKey(t), "ZZZZ9999"))
	if status.Code(err) != codes.Internal {
		t.Errorf("%v", err)
	}
	b.send(stream, heartbeat(1))
	b.eventually("the others go on", func() bool { return len(b.memory.agent(who.id).beats) == 1 })
}

func TestTheRelaysCertificateIsReadAgainWhenItChanges(t *testing.T) {
	dir, next := t.TempDir(), t.TempDir()
	for _, d := range []string{dir, next} {
		if _, err := ca.Dev(d, []string{"localhost"}); err != nil {
			t.Fatal(err)
		}
	}
	certFile, keyFile := filepath.Join(dir, ca.DevServerFile), filepath.Join(dir, ca.DevServerKey)
	log := jsonlog.New(&lockedBuffer{}, "bridge-relay", slog.LevelInfo)
	own, err := relay.NewServerCertificate(certFile, keyFile, log)
	if err != nil {
		t.Fatal(err)
	}
	ask := func() string {
		got, err := own.Get(&tls.ClientHelloInfo{})
		if err != nil {
			t.Fatal(err)
		}
		return string(got.Certificate[0])
	}
	first := ask()
	relay.Impatient(own)
	if ask() != first {
		t.Error("changed without its files changing")
	}
	move := func(from, to string) {
		t.Helper()
		text, err := os.ReadFile(from)
		if err == nil {
			err = os.WriteFile(to, text, 0o600)
		}
		if err == nil {
			err = os.Chtimes(to, time.Time{}, time.Now().Add(time.Hour))
		}
		if err != nil {
			t.Fatal(err)
		}
	}
	move(filepath.Join(next, ca.DevServerFile), certFile)
	if ask() != first {
		t.Error("a certificate was shown without its key")
	}
	move(filepath.Join(next, ca.DevServerKey), keyFile)
	if ask() == first {
		t.Error("the new certificate is not shown")
	}
	if _, err := relay.NewServerCertificate(filepath.Join(dir, "none"), keyFile, log); err == nil {
		t.Error("started without a certificate")
	}
}
