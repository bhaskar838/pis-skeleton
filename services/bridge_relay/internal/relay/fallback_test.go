package relay_test

import (
	"bytes"
	"context"
	"crypto/tls"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/coder/websocket"
	"google.golang.org/grpc/codes"
	"google.golang.org/protobuf/proto"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// client speaks HTTP/1.1 only, as an agent behind a proxy that blocks HTTP/2.
func (b *bench) client(who *machineKey) *http.Client {
	config := &tls.Config{RootCAs: b.roots, ServerName: "localhost", MinVersion: tls.VersionTLS13, NextProtos: []string{"http/1.1"}}
	if who != nil {
		config.Certificates = []tls.Certificate{{Certificate: who.der, PrivateKey: who.key}}
	}
	transport := &http.Transport{TLSClientConfig: config}
	b.t.Cleanup(transport.CloseIdleConnections)
	return &http.Client{Transport: transport}
}

func (b *bench) post(body []byte, origin string) (int, []byte) {
	b.t.Helper()
	req, err := http.NewRequestWithContext(b.t.Context(), http.MethodPost,
		"https://"+b.address+bridgev1.PairingService_Pair_FullMethodName, bytes.NewReader(body))
	if err != nil {
		b.t.Fatal(err)
	}
	if origin != "" {
		req.Header.Set("Origin", origin)
	}
	answer, err := b.client(nil).Do(req)
	if err != nil {
		b.t.Fatal(err)
	}
	defer answer.Body.Close() //nolint:errcheck // a test's
	read, err := io.ReadAll(answer.Body)
	if err != nil {
		b.t.Fatal(err)
	}
	return answer.StatusCode, read
}

func marshal(t *testing.T, msg proto.Message) []byte {
	t.Helper()
	data, err := proto.Marshal(msg)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

// socketed is an agent's stream over a WebSocket.
type socketed struct {
	ctx  context.Context //nolint:containedctx // a test's
	conn *websocket.Conn
}

func (s *socketed) Send(msg *bridgev1.ConnectRequest) error {
	data, err := proto.Marshal(msg)
	if err != nil {
		return err
	}
	return s.conn.Write(s.ctx, websocket.MessageBinary, data)
}

func (s *socketed) Recv() (*bridgev1.ConnectResponse, error) {
	_, data, err := s.conn.Read(s.ctx)
	if websocket.CloseStatus(err) == websocket.StatusNormalClosure {
		return nil, io.EOF
	} else if err != nil {
		return nil, err
	}
	msg := &bridgev1.ConnectResponse{}
	return msg, proto.Unmarshal(data, msg)
}

func (s *socketed) CloseSend() error { return s.conn.Close(websocket.StatusNormalClosure, "") }

func (b *bench) socket(who *machineKey, headers http.Header) (*socketed, int, error) {
	b.t.Helper()
	//nolint:bodyclose // Dial has read it
	conn, answer, err := websocket.Dial(b.t.Context(), "https://"+b.address+bridgev1.AgentService_Connect_FullMethodName,
		&websocket.DialOptions{HTTPClient: b.client(who), HTTPHeader: headers})
	code := 0
	if answer != nil {
		code = answer.StatusCode
	}
	if err != nil {
		return nil, code, err
	}
	conn.SetReadLimit(8 << 20)
	b.t.Cleanup(func() { _ = conn.CloseNow() })
	return &socketed{ctx: b.t.Context(), conn: conn}, code, nil
}

func (b *bench) socketed(who *machineKey) *socketed {
	b.t.Helper()
	stream, _, err := b.socket(who, nil)
	if err != nil {
		b.t.Fatal(err)
	}
	b.send(stream, hello())
	if b.receive(stream).GetWelcome() == nil {
		b.t.Fatal("no Welcome")
	}
	return stream
}

func TestPairingByPost(t *testing.T) {
	b := start(t, quick)
	key := newKey(t)
	code, body := b.post(marshal(t, pairRequest(t, key, b.code("AB23CDEF"))), "")
	paired := &bridgev1.PairResponse{}
	if err := proto.Unmarshal(body, paired); err != nil || code != http.StatusOK || paired.GetAgentId() == "" {
		t.Fatalf("%d %v %v", code, paired, err)
	}
	b.connected(&machineKey{id: paired.GetAgentId(), key: key, der: paired.GetCertificate().GetChainDer()}) // by gRPC, as well

	refused := func(name string, body []byte, want int, reason bridgev1.PairRefusalReason) {
		t.Helper()
		code, answer := b.post(body, "")
		refusal := &bridgev1.PairRefusal{}
		if err := proto.Unmarshal(answer, refusal); err != nil || code != want || refusal.GetReason() != reason {
			t.Errorf("%s: %d %v %v", name, code, refusal, err)
		}
	}
	invalid := bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_REQUEST_NOT_VALID
	refused("noise", []byte("not a message"), http.StatusBadRequest, invalid)
	refused("too long", bytes.Repeat([]byte("x"), 1<<20), http.StatusBadRequest, invalid)
	wrong := marshal(t, pairRequest(t, key, "ZZZZ9999"))
	for range 3 {
		refused("a wrong code", wrong, http.StatusForbidden, bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_CODE_NOT_VALID)
	}
	refused("spent tries", wrong, http.StatusTooManyRequests, bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_TOO_MANY_TRIES)
	if code, _ := b.post(wrong, "https://evil.example"); code != http.StatusForbidden {
		t.Errorf("a page's request: %d", code)
	}
	b.memory.panicsOn = "H7KMNPQR"
	b.memory.tries = nil
	if code, _ := b.post(marshal(t, pairRequest(t, key, "H7KMNPQR")), ""); code != http.StatusInternalServerError {
		t.Errorf("a fault: %d", code)
	}
}

func TestAnAgentWorksOverAWebSocket(t *testing.T) {
	b := start(t, quick)
	who := b.paired()
	stream := b.socketed(who)
	b.send(stream, heartbeat(0))
	job := b.ask(who, tally)
	b.sent(stream, job, 1)
	big := strings.Repeat("x", 1<<20)
	b.send(stream, chunk(job, 1, 0, big))
	b.acknowledged(stream, job, 1)
	b.send(stream, finished(job, 1))
	b.closed(stream, job)
	if b.staged.at(place(organisation.TenantID, job, 1, 0)) != big {
		t.Error("the piece is not stored")
	}
	b.memory.revoke(who.id)
	if end := b.goodbye(stream); end.GetReason() != bridgev1.DisconnectReason_DISCONNECT_REASON_REVOKED {
		t.Errorf("%v", end)
	}
}

func TestAWebSocketNeedsTheAgentsCertificate(t *testing.T) {
	b := start(t, quick)
	if _, code, err := b.socket(nil, nil); err == nil || code != http.StatusUnauthorized {
		t.Errorf("without one: %d %v", code, err)
	}
	who := b.paired()
	if _, code, err := b.socket(who, http.Header{"Origin": {"https://localhost"}}); err == nil || code != http.StatusForbidden {
		t.Errorf("from a page: %d %v", code, err)
	}
	b.memory.mu.Lock()
	b.memory.away = errorAway
	b.memory.mu.Unlock()
	stream, _, err := b.socket(who, nil)
	if err != nil {
		t.Fatal(err)
	}
	b.send(stream, hello())
	if _, err := stream.Recv(); websocket.CloseStatus(err) != 4000+websocket.StatusCode(codes.Unavailable) {
		t.Errorf("a stream that ends says why: %v", err)
	}
}

func TestAWebSocketCarriesMessagesOnly(t *testing.T) {
	b := start(t, quick)
	stream := b.socketed(b.paired())
	if err := stream.conn.Write(t.Context(), websocket.MessageText, []byte("hello")); err != nil {
		t.Fatal(err)
	}
	if _, err := stream.Recv(); websocket.CloseStatus(err) != 4000+websocket.StatusCode(codes.InvalidArgument) {
		t.Errorf("%v", err)
	}
}

func TestDrainingEndsWebSocketsToo(t *testing.T) {
	b := start(t, quick)
	stream := b.socketed(b.paired())
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	drained := make(chan struct{})
	go func() {
		b.relay.Drain(ctx)
		close(drained)
	}()
	if end := b.goodbye(stream); end.GetReason() != bridgev1.DisconnectReason_DISCONNECT_REASON_DRAINING {
		t.Errorf("%v", end)
	}
	select {
	case <-drained:
	case <-ctx.Done():
		t.Error("still draining")
	}
	if err := <-b.served; err != nil {
		t.Error(err)
	}
}
