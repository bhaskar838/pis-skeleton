// Package link carries the two calls of Bridge Protocol v1 to the relay, always outbound (ADR-0161 §3): over gRPC, or
// where a network ends HTTP/2, over HTTP/1.1 and a WebSocket (ADR-0160 §5). Both go through the office's proxy when
// there is one, and are TLS 1.3 from this machine to the relay itself.
package link

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"io"
	"net"
	"sync"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// Way is how the calls travel.
type Way int

// The agent begins with GRPC and takes the other when one does not get through.
const (
	GRPC Way = iota
	WebSocket
)

// Other is the way to try next.
func (w Way) Other() Way {
	if w == GRPC {
		return WebSocket
	}
	return GRPC
}

func (w Way) String() string {
	if w == GRPC {
		return "grpc"
	}
	return "websocket"
}

const (
	handshake = 30 * time.Second // to reach the relay, proxy and TLS included
	alive     = 30 * time.Second // between signs of life on a quiet connection; the relay allows one every 15
	unheard   = 20 * time.Second // for the answer to one
	lastWords = time.Second      // for what the relay said before it hung up
)

// Stream is the agent's one connection. One goroutine sends and one receives.
type Stream interface {
	Send(msg *bridgev1.ConnectRequest) error
	// Recv is io.EOF when the relay ended the stream in order, or an error with the relay's gRPC status.
	Recv() (*bridgev1.ConnectResponse, error)
	Close()
}

// errEnded is a Send on a stream that has ended: Recv has the reason.
var errEnded = errors.New("the connection has ended")

// ErrCertificateRefused is the relay refusing the machine's certificate itself: it has expired, or is not its CA's.
var ErrCertificateRefused = errors.New("the relay refused this machine's certificate")

// Refused is the relay's answer to a pairing code that did not work.
type Refused struct {
	Reason     bridgev1.PairRefusalReason
	RetryAfter time.Duration
}

func (e *Refused) Error() string { return "not paired: " + e.Reason.String() }

func refused(refusal *bridgev1.PairRefusal) *Refused {
	return &Refused{Reason: refusal.GetReason(), RetryAfter: refusal.GetRetryAfter().AsDuration()}
}

type dialFunc func(ctx context.Context, network, address string) (net.Conn, error)

// Link reaches one relay.
type Link struct {
	address string
	host    string
	roots   *x509.CertPool // nil: the system's
	proxy   func() string  // the owner's choice now: settings.Values.Proxy
	dial    dialFunc
}

// New is a link to the relay at address (host:port).
func New(address string, roots *x509.CertPool, proxy func() string) (*Link, error) {
	host, _, err := net.SplitHostPort(address)
	if err != nil {
		return nil, err
	}
	dialer := &net.Dialer{KeepAliveConfig: net.KeepAliveConfig{Enable: true, Idle: alive, Interval: unheard, Count: 3}}
	return &Link{address: address, host: host, roots: roots, proxy: proxy, dial: dialer.DialContext}, nil
}

// secure opens a TLS connection to the relay that speaks protocol (ALPN). certificate is nil while pairing.
func (l *Link) secure(ctx context.Context, certificate *tls.Certificate, protocol string) (*held, error) {
	ctx, cancel := context.WithTimeout(ctx, handshake)
	defer cancel()
	proxy, err := proxyFor(l.proxy(), l.address)
	if err != nil {
		return nil, err
	}
	var conn net.Conn
	if proxy == nil {
		conn, err = l.dial(ctx, "tcp", l.address)
	} else {
		conn, err = through(ctx, l.dial, proxy, l.address)
	}
	if err != nil {
		return nil, err
	}
	config := &tls.Config{
		MinVersion: tls.VersionTLS13, ServerName: l.host, RootCAs: l.roots, NextProtos: []string{protocol},
	}
	if certificate != nil { // shown whichever CAs the relay names: it is the only one there is
		config.GetClientCertificate = func(*tls.CertificateRequestInfo) (*tls.Certificate, error) { return certificate, nil }
	}
	secure := tls.Client(conn, config)
	if err := secure.HandshakeContext(ctx); err != nil {
		_ = conn.Close()
		return nil, err
	}
	return &held{Conn: secure}, nil
}

// held is a connection that remembers whether the relay refused the certificate: in TLS 1.3 it says so only after the
// handshake, to the first read.
type held struct {
	*tls.Conn
	mu      sync.Mutex
	refused bool
}

func (c *held) Read(into []byte) (int, error) {
	n, err := c.Conn.Read(into)
	var alert *net.OpError
	if errors.As(err, &alert) && alert.Op == "remote error" {
		c.mu.Lock()
		c.refused = true
		c.mu.Unlock()
	}
	return n, err
}

// Write that fails listens once more: the relay may have said why it hung up, and whoever reads gives up now.
func (c *held) Write(data []byte) (int, error) {
	n, err := c.Conn.Write(data)
	if err != nil && c.SetReadDeadline(time.Now().Add(lastWords)) == nil {
		_, _ = io.Copy(io.Discard, struct{ io.Reader }{c})
	}
	return n, err
}

// why is err, unless what ended the connection was the certificate.
func (c *held) why(err error) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.refused {
		return ErrCertificateRefused
	}
	return err
}

// once hands a connection that is already open to a library that wants to open one, and no second one.
func once(conn net.Conn) func(context.Context, string) (net.Conn, error) {
	give := make(chan net.Conn, 1)
	give <- conn
	return func(context.Context, string) (net.Conn, error) {
		select {
		case conn := <-give:
			return conn, nil
		default:
			return nil, net.ErrClosed
		}
	}
}

// Pair turns a code into a certificate: a *Refused when the relay says no.
func (l *Link) Pair(ctx context.Context, way Way, request *bridgev1.PairRequest) (*bridgev1.PairResponse, error) {
	if way == WebSocket {
		return l.pairByPost(ctx, request)
	}
	return l.pairByCall(ctx, request)
}

// Connect opens the machine's connection. It lasts until Close, the relay's end, or ctx.
func (l *Link) Connect(ctx context.Context, way Way, certificate tls.Certificate) (Stream, error) {
	if way == WebSocket {
		return l.connectByWebSocket(ctx, certificate)
	}
	return l.connectByCall(ctx, certificate)
}

// Answered says whether the relay itself gave err: then its other way in would answer the same.
func Answered(err error) bool {
	var no *Refused
	if errors.As(err, &no) || errors.Is(err, ErrCertificateRefused) || errors.Is(err, io.EOF) {
		return true
	}
	switch status.Code(err) {
	case codes.Unauthenticated, codes.PermissionDenied, codes.ResourceExhausted, codes.InvalidArgument:
		return true
	default: // Unavailable is also what a proxy that ends HTTP/2 looks like
		return false
	}
}
