package relay

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/netip"
	"runtime/debug"
	"strconv"
	"time"

	"github.com/coder/websocket"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// Some networks block HTTP/2 (ADR-0157 §4). The same two calls then go over HTTP/1.1 at the same addresses: Pair as a
// POST of the serialized message, Connect as a WebSocket whose binary frames are one message each. The TLS, the client
// certificate and everything behind them are the same.

const (
	messageType = "application/x-protobuf"
	// closeCode is where a WebSocket's private codes begin: a stream that ends with a gRPC code closes with 4000 and it.
	closeCode = 4000
)

func (r *Relay) newHTTP() *http.Server {
	mux := http.NewServeMux()
	mux.HandleFunc("POST "+bridgev1.PairingService_Pair_FullMethodName, r.pairByPost)
	mux.HandleFunc("GET "+bridgev1.AgentService_Connect_FullMethodName, r.connectByWebSocket)
	return &http.Server{
		Handler:           r.fallback(mux),
		ReadHeaderTimeout: r.timings.Handshake,
		ReadTimeout:       3 * r.timings.Handshake, // a WebSocket has none: its session watches for silence
		WriteTimeout:      2 * r.timings.Store,
		IdleTimeout:       time.Minute,
		MaxHeaderBytes:    maxHeaderBytes,
		ErrorLog:          slog.NewLogLogger(r.log.Handler(), slog.LevelDebug), // anyone can cause one
	}
}

func (r *Relay) fallback(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		defer r.answered(req.Context(), w)
		if req.Header.Get("Origin") != "" { // an agent is not a browser, and no page may speak for one
			w.WriteHeader(http.StatusForbidden)
			return
		}
		next.ServeHTTP(w, req)
	})
}

// answered is recovered for the fallback.
func (r *Relay) answered(ctx context.Context, w http.ResponseWriter) {
	if what := recover(); what != nil {
		r.log.ErrorContext(ctx, "a call panicked", slog.String("stack", string(debug.Stack())))
		w.WriteHeader(http.StatusInternalServerError)
	}
}

// statuses are the HTTP answers of the refusals an agent acts on; whatever else is 500.
var statuses = map[codes.Code]int{
	codes.InvalidArgument:   http.StatusBadRequest,
	codes.Unauthenticated:   http.StatusUnauthorized,
	codes.PermissionDenied:  http.StatusForbidden,
	codes.ResourceExhausted: http.StatusTooManyRequests,
	codes.Unavailable:       http.StatusServiceUnavailable,
}

// pairByPost answers a PairResponse, or a PairRefusal with a status that is not 200 (and nothing when there is none).
func (r *Relay) pairByPost(w http.ResponseWriter, req *http.Request) {
	address, err := netip.ParseAddrPort(req.RemoteAddr)
	if err != nil {
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	body, err := io.ReadAll(http.MaxBytesReader(w, req.Body, maxPairBytes))
	asked := &bridgev1.PairRequest{}
	if err != nil || proto.Unmarshal(body, asked) != nil {
		asked = &bridgev1.PairRequest{} // which is refused as not valid
	}
	var answer proto.Message
	code := http.StatusOK
	if paired, err := r.pair(req.Context(), address.Addr().Unmap(), asked); err == nil {
		answer = paired
	} else {
		refused := status.Convert(err)
		if code = statuses[refused.Code()]; code == 0 {
			code = http.StatusInternalServerError
		}
		for _, detail := range refused.Details() {
			if refusal, ok := detail.(*bridgev1.PairRefusal); ok {
				answer = refusal
			}
		}
	}
	var written []byte
	if answer != nil {
		if written, err = proto.Marshal(answer); err != nil {
			code = http.StatusInternalServerError
		}
	}
	w.Header().Set("Content-Type", messageType)
	w.Header().Set("Content-Length", strconv.Itoa(len(written)))
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(code)
	_, _ = w.Write(written) //nolint:gosec // G705: a serialized message, typed as one
}

func (r *Relay) connectByWebSocket(w http.ResponseWriter, req *http.Request) {
	address, err := netip.ParseAddrPort(req.RemoteAddr)
	if err != nil {
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	if req.TLS == nil || len(req.TLS.VerifiedChains) == 0 {
		w.WriteHeader(http.StatusUnauthorized)
		return
	}
	if !r.sockets.enter() {
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}
	defer r.sockets.leave()
	conn, err := websocket.Accept(w, req, &websocket.AcceptOptions{CompressionMode: websocket.CompressionDisabled})
	if err != nil {
		return // it has answered
	}
	defer conn.CloseNow() //nolint:errcheck // closed below, or by a panic
	conn.SetReadLimit(protocol.MaxMessageBytes)
	ctx, cancel := context.WithCancel(req.Context())
	defer cancel()
	defer context.AfterFunc(r.sockets.cut, cancel)() //nolint:contextcheck // Drain's end, beside the request's
	err = r.agent(ctx, &socket{ctx: ctx, conn: conn}, address.Addr().Unmap(), req.TLS.VerifiedChains[0][0])
	end := websocket.StatusNormalClosure
	if err != nil {
		end = websocket.StatusCode(closeCode + int(status.Code(err))) //nolint:gosec // codes go to 16
	}
	_ = conn.Close(end, "")
}

// socket is a WebSocket as a session's stream.
type socket struct {
	ctx  context.Context //nolint:containedctx // as a gRPC stream has one
	conn *websocket.Conn
}

func (s *socket) Recv() (*bridgev1.ConnectRequest, error) {
	kind, data, err := s.conn.Read(s.ctx)
	if err != nil {
		if code := websocket.CloseStatus(err); code == websocket.StatusNormalClosure || code == websocket.StatusGoingAway {
			return nil, io.EOF
		}
		return nil, err
	}
	msg := &bridgev1.ConnectRequest{}
	if kind != websocket.MessageBinary || proto.Unmarshal(data, msg) != nil {
		return nil, status.Error(codes.InvalidArgument, "not a message")
	}
	return msg, nil
}

func (s *socket) Send(msg *bridgev1.ConnectResponse) error {
	data, err := proto.Marshal(msg)
	if err != nil {
		return err
	}
	return s.conn.Write(s.ctx, websocket.MessageBinary, data)
}

// ignoreClosed is Serve's end when the server was asked to end.
func ignoreClosed(err error) error {
	if errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}
