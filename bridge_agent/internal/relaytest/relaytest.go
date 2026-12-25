// Package relaytest is a stand-in for the Bridge Relay in the agent's tests: real TLS on the loopback, both ways in, and
// whatever a test has it say. tests/bridge runs the agent against the real one.
package relaytest

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"errors"
	"io"
	"math/big"
	"net"
	"net/http"
	"net/url"
	"sync"
	"testing"
	"time"

	"github.com/coder/websocket"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials"
	"google.golang.org/grpc/peer"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/timestamppb"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// Stream is the relay's end of an agent's connection.
type Stream interface {
	Send(msg *bridgev1.ConnectResponse) error
	Recv() (*bridgev1.ConnectRequest, error)
}

// Relay is the stand-in.
type Relay struct {
	bridgev1.UnimplementedPairingServiceServer
	bridgev1.UnimplementedAgentServiceServer

	*CA

	Address string
	// OnPair answers a code: a certificate, or a refusal.
	OnPair func(request *bridgev1.PairRequest) (*bridgev1.PairResponse, *bridgev1.PairRefusal)
	// OnConnect has one connection until it returns.
	OnConnect func(ctx context.Context, shown *x509.Certificate, stream Stream) error
	// NoHTTP2 is an office whose proxy ends HTTP/2.
	NoHTTP2 bool
}

// CA signs the relay's own certificate and the agents'.
type CA struct {
	Roots *x509.CertPool
	ca    *x509.Certificate
	caKey *ecdsa.PrivateKey
}

// NewCA is good for years, by whichever clock the test has.
func NewCA(t testing.TB) *CA {
	t.Helper()
	c := &CA{Roots: x509.NewCertPool(), caKey: key(t)}
	now := time.Now()
	authority := &x509.Certificate{
		SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "test CA"}, NotBefore: now.Add(-time.Hour),
		NotAfter: now.AddDate(5, 0, 0), KeyUsage: x509.KeyUsageCertSign, IsCA: true, BasicConstraintsValid: true,
	}
	c.ca = c.sign(t, authority, authority, &c.caKey.PublicKey)
	c.Roots.AddCert(c.ca)
	return c
}

// Authority is the CA's own certificate, for an agent.json's ca_file.
func (c *CA) Authority() []byte { return c.ca.Raw }

// Start serves until the test ends. The functions are set before the first agent calls.
func Start(t testing.TB) *Relay {
	t.Helper()
	r := &Relay{CA: NewCA(t)}
	now := time.Now()
	serverKey := key(t)
	server := r.sign(t, &x509.Certificate{
		SerialNumber: big.NewInt(2), NotBefore: now.Add(-time.Hour), NotAfter: now.Add(time.Hour),
		IPAddresses: []net.IP{net.IPv4(127, 0, 0, 1)}, ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}, r.ca, &serverKey.PublicKey)

	listener, err := new(net.ListenConfig).Listen(t.Context(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	r.Address = listener.Addr().String()
	r.serve(t, listener, &tls.Config{
		MinVersion: tls.VersionTLS13, NextProtos: []string{"h2", "http/1.1"}, ClientCAs: r.Roots,
		Certificates: []tls.Certificate{{Certificate: [][]byte{server.Raw}, PrivateKey: serverKey}},
		ClientAuth:   tls.VerifyClientCertIfGiven, SessionTicketsDisabled: true,
	})
	return r
}

func key(t testing.TB) *ecdsa.PrivateKey {
	t.Helper()
	made, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	return made
}

func (c *CA) sign(t testing.TB, template, parent *x509.Certificate, public *ecdsa.PublicKey) *x509.Certificate {
	t.Helper()
	der, err := x509.CreateCertificate(rand.Reader, template, parent, public, c.caKey)
	if err != nil {
		t.Fatal(err)
	}
	certificate, err := x509.ParseCertificate(der)
	if err != nil {
		t.Fatal(err)
	}
	return certificate
}

// Issue signs an agent's request, as the relay's CA does.
func (c *CA) Issue(t testing.TB, csr []byte, organisation, agent string, from, to time.Time) *bridgev1.Certificate {
	t.Helper()
	request, err := x509.ParseCertificateRequest(csr)
	if err != nil {
		t.Fatal(err)
	}
	public, ok := request.PublicKey.(*ecdsa.PublicKey)
	if !ok || request.CheckSignature() != nil {
		t.Fatal("not a request")
	}
	signed := c.sign(t, &x509.Certificate{
		SerialNumber: big.NewInt(time.Now().UnixNano()), NotBefore: from, NotAfter: to,
		URIs:        []*url.URL{{Scheme: "spiffe", Host: "bridge.dcs-pis.app", Path: "/org/" + organisation + "/agent/" + agent}},
		ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth},
	}, c.ca, public)
	return &bridgev1.Certificate{ChainDer: [][]byte{signed.Raw, c.ca.Raw}, NotAfter: timestamppb.New(signed.NotAfter)}
}

// queue is a net.Listener of connections that are already set up.
type queue struct {
	conns  chan net.Conn
	closed chan struct{}
	once   sync.Once
	addr   net.Addr
}

func (q *queue) Accept() (net.Conn, error) {
	select {
	case conn := <-q.conns:
		return conn, nil
	case <-q.closed:
		return nil, net.ErrClosed
	}
}

func (q *queue) Close() error   { q.once.Do(func() { close(q.closed) }); return nil }
func (q *queue) Addr() net.Addr { return q.addr }

type shaken struct {
	credentials.TransportCredentials
}

func (shaken) ServerHandshake(conn net.Conn) (net.Conn, credentials.AuthInfo, error) {
	secure, ok := conn.(*tls.Conn)
	if !ok {
		return nil, nil, errors.New("not TLS")
	}
	return conn, credentials.TLSInfo{State: secure.ConnectionState()}, nil
}

func (s shaken) Clone() credentials.TransportCredentials { return s }

func (r *Relay) serve(t testing.TB, listener net.Listener, config *tls.Config) {
	calls := &queue{conns: make(chan net.Conn), closed: make(chan struct{}), addr: listener.Addr()}
	web := &queue{conns: make(chan net.Conn), closed: make(chan struct{}), addr: listener.Addr()}
	server := grpc.NewServer(grpc.Creds(shaken{credentials.NewTLS(config)}), grpc.MaxRecvMsgSize(protocol.MaxMessageBytes))
	bridgev1.RegisterPairingServiceServer(server, r)
	bridgev1.RegisterAgentServiceServer(server, r)
	fallback := &http.Server{Handler: http.HandlerFunc(r.http), ReadHeaderTimeout: 10 * time.Second}
	go func() { _ = server.Serve(calls) }()
	go func() { _ = fallback.Serve(web) }()
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			go func() {
				secure := tls.Server(conn, config)
				if secure.HandshakeContext(context.Background()) != nil {
					hangUp(conn)
					return
				}
				to := web
				if secure.ConnectionState().NegotiatedProtocol == "h2" {
					if to = calls; r.NoHTTP2 {
						_ = conn.Close()
						return
					}
				}
				select {
				case to.conns <- secure:
				case <-to.closed:
					_ = conn.Close()
				}
			}()
		}
	}()
	t.Cleanup(func() {
		_ = listener.Close()
		server.Stop()
		_ = fallback.Close()
	})
}

// hangUp closes once the agent has heard why it was refused, as the relay does.
func hangUp(conn net.Conn) {
	defer conn.Close() //nolint:errcheck // it is over either way
	half, can := conn.(interface{ CloseWrite() error })
	if can && half.CloseWrite() == nil && conn.SetReadDeadline(time.Now().Add(time.Second)) == nil {
		_, _ = io.Copy(io.Discard, conn)
	}
}

// Pair is the gRPC call.
func (r *Relay) Pair(_ context.Context, request *bridgev1.PairRequest) (*bridgev1.PairResponse, error) {
	answer, refusal := r.OnPair(request)
	if refusal != nil {
		refused, err := status.New(codes.PermissionDenied, "not paired").WithDetails(refusal)
		if err != nil {
			return nil, err
		}
		return nil, refused.Err()
	}
	return answer, nil
}

// Connect is the gRPC call.
func (r *Relay) Connect(stream grpc.BidiStreamingServer[bridgev1.ConnectRequest, bridgev1.ConnectResponse]) error {
	from, _ := peer.FromContext(stream.Context())
	info, _ := from.AuthInfo.(credentials.TLSInfo)
	if len(info.State.VerifiedChains) == 0 {
		return status.Error(codes.Unauthenticated, "no certificate")
	}
	return r.OnConnect(stream.Context(), info.State.VerifiedChains[0][0], stream)
}

func (r *Relay) http(w http.ResponseWriter, request *http.Request) {
	switch request.URL.Path {
	case bridgev1.PairingService_Pair_FullMethodName:
		body, _ := io.ReadAll(request.Body)
		asked := &bridgev1.PairRequest{}
		_ = proto.Unmarshal(body, asked)
		answer, refusal := r.OnPair(asked)
		if refusal != nil {
			text, _ := proto.Marshal(refusal)
			w.WriteHeader(http.StatusForbidden)
			_, _ = w.Write(text) //nolint:gosec // a message
			return
		}
		text, _ := proto.Marshal(answer)
		_, _ = w.Write(text) //nolint:gosec // a message
	case bridgev1.AgentService_Connect_FullMethodName:
		if len(request.TLS.VerifiedChains) == 0 {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		conn, err := websocket.Accept(w, request, nil)
		if err != nil {
			return
		}
		conn.SetReadLimit(protocol.MaxMessageBytes)
		end := websocket.StatusNormalClosure
		if err := r.OnConnect(request.Context(), request.TLS.VerifiedChains[0][0], socket{request.Context(), conn}); err != nil {
			end = websocket.StatusCode(4000 + int(status.Code(err))) //nolint:gosec // to 16
		}
		_ = conn.Close(end, "")
	default:
		w.WriteHeader(http.StatusNotFound)
	}
}

type socket struct {
	ctx  context.Context //nolint:containedctx // as a gRPC stream has one
	conn *websocket.Conn
}

func (s socket) Send(msg *bridgev1.ConnectResponse) error {
	data, err := proto.Marshal(msg)
	if err != nil {
		return err
	}
	return s.conn.Write(s.ctx, websocket.MessageBinary, data)
}

func (s socket) Recv() (*bridgev1.ConnectRequest, error) {
	_, data, err := s.conn.Read(s.ctx)
	if err != nil {
		return nil, err
	}
	msg := &bridgev1.ConnectRequest{}
	return msg, proto.Unmarshal(data, msg)
}
