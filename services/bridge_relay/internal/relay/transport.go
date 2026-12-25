package relay

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/netip"
	"runtime/debug"
	"sync"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials"
	"google.golang.org/grpc/keepalive"
	"google.golang.org/grpc/peer"
	"google.golang.org/grpc/status"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	// maxConnections is what one replica holds; more wait at the load balancer.
	maxConnections = 10_000
	// maxHeaderBytes: neither end sends a header of its own.
	maxHeaderBytes = 16 << 10
	// maxPairBytes is more than any PairRequest is.
	maxPairBytes = 64 << 10
	// lastWords is how long a caller has to hear why it was refused.
	lastWords = time.Second
)

// serverTLS: TLS 1.3 only. A client certificate is optional here, since pairing has none yet; one that is shown must be
// the agent CA's and in date, or the handshake fails. No session tickets: a resumed session would skip that check.
func serverTLS(agents *x509.CertPool, certificate func(*tls.ClientHelloInfo) (*tls.Certificate, error)) *tls.Config {
	return &tls.Config{
		MinVersion:             tls.VersionTLS13,
		ClientAuth:             tls.VerifyClientCertIfGiven,
		ClientCAs:              agents,
		GetCertificate:         certificate,
		NextProtos:             []string{"h2", "http/1.1"},
		SessionTicketsDisabled: true,
	}
}

func (r *Relay) newGRPC() *grpc.Server {
	server := grpc.NewServer(
		grpc.Creds(shaken{}),
		grpc.MaxRecvMsgSize(protocol.MaxMessageBytes),
		grpc.MaxSendMsgSize(protocol.MaxMessageBytes),
		grpc.MaxHeaderListSize(maxHeaderBytes),
		grpc.MaxConcurrentStreams(4),
		grpc.ConnectionTimeout(r.timings.Handshake),
		grpc.KeepaliveParams(keepalive.ServerParameters{
			MaxConnectionIdle: time.Minute, // a connection without a stream: one that has paired, or never asked
			Time:              30 * time.Second,
			Timeout:           20 * time.Second,
		}),
		grpc.KeepaliveEnforcementPolicy(keepalive.EnforcementPolicy{MinTime: 15 * time.Second}),
		grpc.UnaryInterceptor(r.oneCall),
		grpc.StreamInterceptor(r.oneStream),
	)
	bridgev1.RegisterPairingServiceServer(server, r)
	bridgev1.RegisterAgentServiceServer(server, r)
	return server
}

func (r *Relay) oneCall(ctx context.Context, req any, _ *grpc.UnaryServerInfo, next grpc.UnaryHandler) (
	answer any, err error,
) {
	defer r.recovered(ctx, &err)
	return next(ctx, req)
}

func (r *Relay) oneStream(srv any, stream grpc.ServerStream, _ *grpc.StreamServerInfo, next grpc.StreamHandler) (err error) {
	defer r.recovered(stream.Context(), &err)
	return next(srv, stream)
}

// recovered turns a panic into that caller's error: every other agent's stream goes on.
func (r *Relay) recovered(ctx context.Context, err *error) {
	if what := recover(); what != nil {
		r.log.ErrorContext(ctx, "a call panicked", slog.String("stack", string(debug.Stack())))
		*err = status.Error(codes.Internal, "internal error")
	}
}

// shaken hands gRPC connections whose TLS handshake Serve has done.
type shaken struct{}

func (shaken) ServerHandshake(conn net.Conn) (net.Conn, credentials.AuthInfo, error) {
	secure, ok := conn.(*tls.Conn)
	if !ok {
		return nil, nil, errors.New("not a TLS connection")
	}
	return conn, credentials.TLSInfo{
		State:          secure.ConnectionState(),
		CommonAuthInfo: credentials.CommonAuthInfo{SecurityLevel: credentials.PrivacyAndIntegrity},
	}, nil
}

func (shaken) ClientHandshake(context.Context, string, net.Conn) (net.Conn, credentials.AuthInfo, error) {
	return nil, nil, errors.New("the relay is a server only")
}

func (shaken) Info() credentials.ProtocolInfo {
	return credentials.ProtocolInfo{SecurityProtocol: "tls"}
}

func (s shaken) Clone() credentials.TransportCredentials { return s }

func (shaken) OverrideServerName(string) error { return nil }

// Serve takes connections from listener until the relay drains. The listener's addresses must be the clients' own (a
// load balancer that preserves them): pairing tries are counted by address. ctx is the handshakes', not the relay's end:
// that is Drain.
func (r *Relay) Serve(ctx context.Context, listener net.Listener) error {
	calls, fallback := newQueue(listener.Addr()), newQueue(listener.Addr())
	served := make(chan error, 2)
	go func() { served <- r.grpc.Serve(calls) }()
	go func() { served <- ignoreClosed(r.http.Serve(fallback)) }()
	go func() {
		<-r.draining
		_ = listener.Close()
	}()
	slots := make(chan struct{}, maxConnections)
	for {
		slots <- struct{}{}
		conn, err := listener.Accept()
		if err != nil {
			select {
			case <-r.draining:
				return errors.Join(<-served, <-served) // both end when Drain has emptied them
			default:
			}
			var passing net.Error
			if errors.As(err, &passing) && passing.Timeout() {
				<-slots
				continue
			}
			r.grpc.Stop()
			_ = r.http.Close()
			return err
		}
		held := &slotted{Conn: conn, release: sync.OnceFunc(func() { <-slots })}
		go r.greet(ctx, held, calls, fallback)
	}
}

func (r *Relay) greet(ctx context.Context, conn *slotted, calls, fallback *queue) {
	ctx, cancel := context.WithTimeout(ctx, r.timings.Handshake)
	defer cancel()
	secure := tls.Server(conn, r.tls)
	if err := secure.HandshakeContext(ctx); err != nil {
		r.log.DebugContext(ctx, "a handshake failed", slog.Any("error", err)) // anyone can cause one
		conn.hangUp()
		return
	}
	to := calls
	if secure.ConnectionState().NegotiatedProtocol != "h2" {
		to = fallback
	}
	if !to.push(secure) {
		_ = secure.Close()
	}
}

// slotted gives its place back when it closes.
type slotted struct {
	net.Conn
	release func()
}

func (c *slotted) Close() error {
	defer c.release()
	return c.Conn.Close()
}

// hangUp closes once the caller has heard why it was refused. In TLS 1.3 it is told only after it has begun to speak, and
// closing with that unread resets the connection: Windows then forgets what the caller has not read yet, and an agent
// would not learn that it is its certificate.
func (c *slotted) hangUp() {
	defer c.Close() //nolint:errcheck // it is over either way
	half, can := c.Conn.(interface{ CloseWrite() error })
	if can && half.CloseWrite() == nil && c.SetReadDeadline(time.Now().Add(lastWords)) == nil {
		_, _ = io.CopyN(io.Discard, c.Conn, maxPairBytes)
	}
}

// queue is a net.Listener of connections that are already set up.
type queue struct {
	conns  chan net.Conn
	closed chan struct{}
	once   sync.Once
	addr   net.Addr
}

func newQueue(addr net.Addr) *queue {
	return &queue{conns: make(chan net.Conn), closed: make(chan struct{}), addr: addr}
}

func (q *queue) push(conn net.Conn) bool {
	select {
	case q.conns <- conn:
		return true
	case <-q.closed:
		return false
	}
}

func (q *queue) Accept() (net.Conn, error) {
	select {
	case conn := <-q.conns:
		return conn, nil
	case <-q.closed:
		return nil, net.ErrClosed
	}
}

func (q *queue) Close() error {
	q.once.Do(func() { close(q.closed) })
	return nil
}

func (q *queue) Addr() net.Addr { return q.addr }

// caller is who called: its address, and the certificate it showed, which the handshake verified (nil: none).
func caller(ctx context.Context) (netip.Addr, *x509.Certificate, error) {
	from, ok := peer.FromContext(ctx)
	if !ok {
		return netip.Addr{}, nil, status.Error(codes.Internal, "no peer")
	}
	at, err := netip.ParseAddrPort(from.Addr.String())
	if err != nil {
		return netip.Addr{}, nil, status.Error(codes.Internal, "no address")
	}
	info, ok := from.AuthInfo.(credentials.TLSInfo)
	if !ok {
		return netip.Addr{}, nil, status.Error(codes.Unauthenticated, "not a TLS connection")
	}
	if len(info.State.VerifiedChains) == 0 {
		return at.Addr().Unmap(), nil, nil
	}
	return at.Addr().Unmap(), info.State.VerifiedChains[0][0], nil
}
