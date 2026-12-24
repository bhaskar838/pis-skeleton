package link

import (
	"bytes"
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"time"

	"github.com/coder/websocket"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	messageType  = "application/x-protobuf"
	maxPairBytes = 64 << 10
	// closeCode is where a WebSocket's private codes begin: the relay closes a stream that ends with a gRPC code with 4000
	// and it.
	closeCode = 4000
)

// web is an HTTP/1.1 client with one connection, already open.
func web(conn *held) *http.Client {
	give := once(conn)
	return &http.Client{
		Transport: &http.Transport{
			DialTLSContext: func(ctx context.Context, _, address string) (net.Conn, error) { return give(ctx, address) },
			DialContext:    func(context.Context, string, string) (net.Conn, error) { return nil, net.ErrClosed },
		},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
}

func (l *Link) pairByPost(ctx context.Context, request *bridgev1.PairRequest) (*bridgev1.PairResponse, error) {
	body, err := proto.Marshal(request)
	if err != nil {
		return nil, err
	}
	conn, err := l.secure(ctx, nil, "http/1.1")
	if err != nil {
		return nil, err
	}
	defer conn.Close() //nolint:errcheck // done with it
	ctx, cancel := context.WithTimeout(ctx, handshake)
	defer cancel()
	ask, err := http.NewRequestWithContext(ctx, http.MethodPost,
		"https://"+l.address+bridgev1.PairingService_Pair_FullMethodName, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	ask.Header.Set("Content-Type", messageType)
	got, err := web(conn).Do(ask)
	if err != nil {
		return nil, err
	}
	defer got.Body.Close() //nolint:errcheck // read below
	answer, err := io.ReadAll(io.LimitReader(got.Body, maxPairBytes))
	if err != nil {
		return nil, err
	}
	if got.StatusCode == http.StatusOK {
		paired := &bridgev1.PairResponse{}
		if err := proto.Unmarshal(answer, paired); err != nil {
			return nil, errors.New("the relay's answer cannot be read")
		}
		return paired, protocol.Check(paired)
	}
	refusal := &bridgev1.PairRefusal{}
	if proto.Unmarshal(answer, refusal) == nil && protocol.Check(refusal) == nil {
		return nil, refused(refusal)
	}
	return nil, fmt.Errorf("the relay answered %d", got.StatusCode)
}

// socketStream is a WebSocket that carries one message per binary frame.
type socketStream struct {
	ctx    context.Context //nolint:containedctx // a stream's own, as gRPC's has
	cancel context.CancelFunc
	conn   *held
	socket *websocket.Conn
}

func (l *Link) connectByWebSocket(ctx context.Context, certificate tls.Certificate) (Stream, error) {
	conn, err := l.secure(ctx, &certificate, "http/1.1")
	if err != nil {
		return nil, err
	}
	opening, opened := context.WithTimeout(ctx, handshake)
	defer opened()
	//nolint:bodyclose // Dial has read it
	socket, answer, err := websocket.Dial(opening, "wss://"+l.address+bridgev1.AgentService_Connect_FullMethodName,
		&websocket.DialOptions{HTTPClient: web(conn), CompressionMode: websocket.CompressionDisabled})
	if err != nil {
		_ = conn.Close()
		if answer != nil && answer.StatusCode == http.StatusUnauthorized {
			return nil, status.Error(codes.Unauthenticated, "the relay asks for a certificate")
		}
		return nil, conn.why(err)
	}
	socket.SetReadLimit(protocol.MaxMessageBytes)
	s := &socketStream{conn: conn, socket: socket}
	s.ctx, s.cancel = context.WithCancel(ctx)
	go s.watch() //nolint:contextcheck // the stream's own
	return s, nil
}

// watch ends a connection whose other end is gone. gRPC does this by itself.
func (s *socketStream) watch() {
	tick := time.NewTicker(alive)
	defer tick.Stop()
	for {
		select {
		case <-s.ctx.Done():
			return
		case <-tick.C:
			ctx, cancel := context.WithTimeout(s.ctx, unheard)
			err := s.socket.Ping(ctx)
			cancel()
			if err != nil {
				_ = s.socket.CloseNow()
				return
			}
		}
	}
}

func (s *socketStream) Send(msg *bridgev1.ConnectRequest) error {
	data, err := proto.Marshal(msg)
	if err != nil {
		return err
	}
	if err := s.socket.Write(s.ctx, websocket.MessageBinary, data); err != nil {
		return errEnded // Recv has the reason
	}
	return nil
}

func (s *socketStream) Recv() (*bridgev1.ConnectResponse, error) {
	kind, data, err := s.socket.Read(s.ctx)
	if err != nil {
		switch code := websocket.CloseStatus(err); {
		case code == websocket.StatusNormalClosure:
			return nil, io.EOF
		case code > closeCode && code <= closeCode+websocket.StatusCode(codes.Unauthenticated):
			return nil, status.Error(codes.Code(code-closeCode), "the relay ended the connection") //nolint:gosec // 1 to 16
		default:
			return nil, s.conn.why(err)
		}
	}
	msg := &bridgev1.ConnectResponse{}
	if kind != websocket.MessageBinary || proto.Unmarshal(data, msg) != nil {
		return nil, errors.New("the relay's message cannot be read")
	}
	return msg, nil
}

func (s *socketStream) Close() {
	s.cancel()
	_ = s.socket.CloseNow()
	_ = s.conn.Close()
}
