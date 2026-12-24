package link

import (
	"context"
	"crypto/tls"
	"errors"
	"io"
	"net"

	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"
	"google.golang.org/grpc/keepalive"
	"google.golang.org/grpc/status"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// shaken hands gRPC a connection whose TLS handshake is done.
type shaken struct{ conn *held }

func (s shaken) ClientHandshake(_ context.Context, _ string, conn net.Conn) (net.Conn, credentials.AuthInfo, error) {
	return conn, credentials.TLSInfo{
		State:          s.conn.ConnectionState(),
		CommonAuthInfo: credentials.CommonAuthInfo{SecurityLevel: credentials.PrivacyAndIntegrity},
	}, nil
}

func (shaken) ServerHandshake(net.Conn) (net.Conn, credentials.AuthInfo, error) {
	return nil, nil, errors.New("the agent is a client only")
}

func (shaken) Info() credentials.ProtocolInfo {
	return credentials.ProtocolInfo{SecurityProtocol: "tls"}
}

func (s shaken) Clone() credentials.TransportCredentials { return s }

func (shaken) OverrideServerName(string) error { return nil }

func client(conn *held) (*grpc.ClientConn, error) {
	return grpc.NewClient("passthrough:///relay",
		grpc.WithContextDialer(once(conn)),
		grpc.WithNoProxy(),
		grpc.WithTransportCredentials(shaken{conn}),
		grpc.WithDisableRetry(),
		grpc.WithDisableServiceConfig(),
		grpc.WithKeepaliveParams(keepalive.ClientParameters{Time: alive, Timeout: unheard}),
		grpc.WithDefaultCallOptions(
			grpc.MaxCallRecvMsgSize(protocol.MaxMessageBytes), grpc.MaxCallSendMsgSize(protocol.MaxMessageBytes)),
	)
}

func (l *Link) pairByCall(ctx context.Context, request *bridgev1.PairRequest) (*bridgev1.PairResponse, error) {
	conn, err := l.secure(ctx, nil, "h2")
	if err != nil {
		return nil, err
	}
	defer conn.Close() //nolint:errcheck // done with it
	relay, err := client(conn)
	if err != nil {
		return nil, err
	}
	defer relay.Close() //nolint:errcheck // done with it
	ctx, cancel := context.WithTimeout(ctx, handshake)
	defer cancel()
	answer, err := bridgev1.NewPairingServiceClient(relay).Pair(ctx, request)
	if err != nil {
		for _, detail := range status.Convert(err).Details() {
			if refusal, ok := detail.(*bridgev1.PairRefusal); ok && protocol.Check(refusal) == nil {
				return nil, refused(refusal)
			}
		}
		return nil, err
	}
	return answer, protocol.Check(answer)
}

// callStream is a gRPC stream with the connection it has to itself.
type callStream struct {
	grpc.BidiStreamingClient[bridgev1.ConnectRequest, bridgev1.ConnectResponse]
	conn   *held
	relay  *grpc.ClientConn
	cancel context.CancelFunc
}

func (l *Link) connectByCall(ctx context.Context, certificate tls.Certificate) (Stream, error) {
	conn, err := l.secure(ctx, &certificate, "h2")
	if err != nil {
		return nil, err
	}
	relay, err := client(conn)
	if err != nil {
		_ = conn.Close()
		return nil, err
	}
	ctx, cancel := context.WithCancel(ctx)
	s := &callStream{conn: conn, relay: relay, cancel: cancel}
	if s.BidiStreamingClient, err = bridgev1.NewAgentServiceClient(relay).Connect(ctx); err != nil {
		s.Close()
		return nil, conn.why(err)
	}
	return s, nil
}

func (s *callStream) Send(msg *bridgev1.ConnectRequest) error {
	err := s.BidiStreamingClient.Send(msg)
	if errors.Is(err, io.EOF) { // the stream has ended: Recv has the reason
		return errEnded
	}
	return err
}

func (s *callStream) Recv() (*bridgev1.ConnectResponse, error) {
	msg, err := s.BidiStreamingClient.Recv()
	if err != nil {
		return nil, s.conn.why(err)
	}
	return msg, nil
}

func (s *callStream) Close() {
	s.cancel() // not CloseSend: another goroutine may be in Send
	_ = s.relay.Close()
	_ = s.conn.Close()
}
