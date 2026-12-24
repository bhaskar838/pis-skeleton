package link_test

import (
	"context"
	"crypto/x509"
	"encoding/base64"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/durationpb"

	"dcs-pis.app/bridge/agent/internal/identity"
	"dcs-pis.app/bridge/agent/internal/link"
	"dcs-pis.app/bridge/agent/internal/relaytest"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	org     = "0b9f2a52-6f4e-4c39-9d5f-8a1d2c3b4e5f"
	machine = "7c1e4d80-93a5-4b1e-a0ce-5d6f7a8b9c0d"
)

func to(t *testing.T, relay *relaytest.Relay, proxy string) *link.Link {
	t.Helper()
	l, err := link.New(relay.Address, relay.Roots, func() string { return proxy })
	if err != nil {
		t.Fatal(err)
	}
	return l
}

func both(t *testing.T, test func(t *testing.T, way link.Way)) {
	t.Helper()
	for _, way := range []link.Way{link.GRPC, link.WebSocket} {
		t.Run(way.String(), func(t *testing.T) { test(t, way) })
	}
}

func identified(t *testing.T, relay *relaytest.Relay, from, to time.Duration) *identity.Identity {
	t.Helper()
	request, err := identity.NewRequest()
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	who, err := request.Signed(relay.Issue(t, request.CSR, org, machine, now.Add(from), now.Add(to)), "Shop")
	if err != nil {
		t.Fatal(err)
	}
	return who
}

func asking(t *testing.T) (*identity.Request, *bridgev1.PairRequest) {
	t.Helper()
	request, err := identity.NewRequest()
	if err != nil {
		t.Fatal(err)
	}
	return request, &bridgev1.PairRequest{PairingCode: "ABCD2345", CsrDer: request.CSR, AgentVersion: "1.0.0", Host: &bridgev1.Host{
		Hostname: "PC", Os: bridgev1.OperatingSystem_OPERATING_SYSTEM_WINDOWS,
		Architecture: bridgev1.Architecture_ARCHITECTURE_AMD64,
	}}
}

func TestPairing(t *testing.T) {
	both(t, func(t *testing.T, way link.Way) {
		relay := relaytest.Start(t)
		relay.OnPair = func(asked *bridgev1.PairRequest) (*bridgev1.PairResponse, *bridgev1.PairRefusal) {
			if asked.GetPairingCode() != "ABCD2345" {
				return nil, &bridgev1.PairRefusal{
					Reason: bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_TOO_MANY_TRIES, RetryAfter: durationpb.New(time.Hour),
				}
			}
			now := time.Now()
			return &bridgev1.PairResponse{
				AgentId: machine, OrganisationName: "Shop",
				Certificate: relay.Issue(t, asked.GetCsrDer(), org, machine, now.Add(-time.Minute), now.Add(time.Hour)),
			}, nil
		}
		request, asked := asking(t)
		answer, err := to(t, relay, link.Direct).Pair(t.Context(), way, asked)
		if err != nil {
			t.Fatal(err)
		}
		who, err := request.Signed(answer.GetCertificate(), answer.GetOrganisationName())
		if err != nil || who.AgentID != machine || who.OrganisationID != org {
			t.Errorf("%+v, %v", who, err)
		}

		asked.PairingCode = "WXYZ2345"
		var refused *link.Refused
		_, err = to(t, relay, link.Direct).Pair(t.Context(), way, asked)
		if !errors.As(err, &refused) || refused.RetryAfter != time.Hour || !link.Answered(err) ||
			refused.Reason != bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_TOO_MANY_TRIES {
			t.Errorf("%v", err)
		}
	})
}

func hello() *bridgev1.ConnectRequest {
	return &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_Heartbeat{Heartbeat: &bridgev1.Heartbeat{RunningJobs: 7}}}
}

func TestAConnection(t *testing.T) {
	both(t, func(t *testing.T, way link.Way) {
		relay := relaytest.Start(t)
		relay.OnConnect = func(_ context.Context, shown *x509.Certificate, stream relaytest.Stream) error {
			msg, err := stream.Recv()
			if err != nil || msg.GetHeartbeat().GetRunningJobs() != 7 || !strings.HasSuffix(shown.URIs[0].Path, machine) {
				return status.Error(codes.InvalidArgument, "not that")
			}
			if err := stream.Send(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_JobClosed{
				JobClosed: &bridgev1.JobClosed{JobId: machine, Attempt: 1},
			}}); err != nil {
				return err
			}
			if _, err := stream.Recv(); err != nil {
				return err
			}
			return nil
		}
		who := identified(t, relay, -time.Minute, time.Hour)
		stream, err := to(t, relay, link.Direct).Connect(t.Context(), way, who.Certificate())
		if err != nil {
			t.Fatal(err)
		}
		defer stream.Close()
		if err := stream.Send(hello()); err != nil {
			t.Fatal(err)
		}
		if msg, err := stream.Recv(); err != nil || msg.GetJobClosed().GetJobId() != machine {
			t.Fatalf("%v, %v", msg, err)
		}
		if err := stream.Send(hello()); err != nil {
			t.Fatal(err)
		}
		if _, err := stream.Recv(); !errors.Is(err, io.EOF) {
			t.Errorf("the relay's end in order: %v", err)
		}
	})
}

func TestTheRelaysErrorKeepsItsCode(t *testing.T) {
	both(t, func(t *testing.T, way link.Way) {
		relay := relaytest.Start(t)
		relay.OnConnect = func(context.Context, *x509.Certificate, relaytest.Stream) error {
			return status.Error(codes.Unavailable, "try again in a moment")
		}
		who := identified(t, relay, -time.Minute, time.Hour)
		stream, err := to(t, relay, link.Direct).Connect(t.Context(), way, who.Certificate())
		if err != nil {
			t.Fatal(err)
		}
		defer stream.Close()
		if _, err := stream.Recv(); status.Code(err) != codes.Unavailable {
			t.Errorf("%v", err)
		}
	})
}

func TestACertificateTheRelayRefuses(t *testing.T) {
	both(t, func(t *testing.T, way link.Way) {
		relay, another := relaytest.Start(t), relaytest.Start(t)
		relay.OnConnect = func(context.Context, *x509.Certificate, relaytest.Stream) error { return nil }
		for name, who := range map[string]*identity.Identity{
			"expired":    identified(t, relay, -2*time.Hour, -time.Hour),
			"another CA": identified(t, another, -time.Minute, time.Hour),
		} {
			stream, err := to(t, relay, link.Direct).Connect(t.Context(), way, who.Certificate())
			if err == nil {
				_, err = stream.Recv()
				stream.Close()
			}
			if !errors.Is(err, link.ErrCertificateRefused) || !link.Answered(err) {
				t.Errorf("%s: %v", name, err)
			}
		}
	})
}

func TestOnlyTheRelayIsSpokenTo(t *testing.T) {
	both(t, func(t *testing.T, way link.Way) {
		relay, another := relaytest.Start(t), relaytest.Start(t)
		l, err := link.New(relay.Address, another.Roots, func() string { return link.Direct })
		if err != nil {
			t.Fatal(err)
		}
		_, asked := asking(t)
		var unknown x509.UnknownAuthorityError
		if _, err := l.Pair(t.Context(), way, asked); !errors.As(err, &unknown) || link.Answered(err) {
			t.Errorf("%v", err)
		}
	})
}

func TestANetworkThatEndsHTTP2HasTheOtherWay(t *testing.T) {
	relay := relaytest.Start(t)
	relay.NoHTTP2 = true
	relay.OnConnect = func(context.Context, *x509.Certificate, relaytest.Stream) error { return nil }
	who := identified(t, relay, -time.Minute, time.Hour)
	for way, works := range map[link.Way]bool{link.GRPC: false, link.WebSocket: true} {
		stream, err := to(t, relay, link.Direct).Connect(t.Context(), way, who.Certificate())
		if err == nil {
			_, err = stream.Recv()
			stream.Close()
		}
		if errors.Is(err, io.EOF) != works || link.Answered(err) != works {
			t.Errorf("%s: %v", way, err)
		}
	}
}

// office is an HTTP proxy that lets a tunnel through for the right name and password.
func office(t *testing.T, want string, status int) (address string, tunnels *int) {
	t.Helper()
	tunnels = new(int)
	proxy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodConnect {
			w.WriteHeader(http.StatusMethodNotAllowed)
			return
		}
		if want != "" && r.Header.Get("Proxy-Authorization") != "Basic "+base64.StdEncoding.EncodeToString([]byte(want)) {
			w.WriteHeader(http.StatusProxyAuthRequired)
			return
		}
		if status != http.StatusOK {
			w.WriteHeader(status)
			return
		}
		out, err := new(net.Dialer).DialContext(r.Context(), "tcp", r.Host)
		if err != nil {
			w.WriteHeader(http.StatusBadGateway)
			return
		}
		*tunnels++
		in, _, err := http.NewResponseController(w).Hijack()
		if err != nil {
			t.Error(err)
			return
		}
		_, _ = io.WriteString(in, "HTTP/1.1 200 Connection established\r\nVia: office\r\n\r\n")
		go func() { _, _ = io.Copy(out, in); _ = out.Close() }()
		_, _ = io.Copy(in, out)
		_ = in.Close()
	}))
	t.Cleanup(proxy.Close)
	return proxy.Listener.Addr().String(), tunnels
}

func TestThroughAnOfficesProxy(t *testing.T) {
	both(t, func(t *testing.T, way link.Way) {
		relay := relaytest.Start(t)
		relay.OnConnect = func(context.Context, *x509.Certificate, relaytest.Stream) error { return nil }
		who := identified(t, relay, -time.Minute, time.Hour)
		reach := func(proxy string) error {
			stream, err := to(t, relay, proxy).Connect(t.Context(), way, who.Certificate())
			if err != nil {
				return err
			}
			defer stream.Close()
			_, err = stream.Recv()
			return err
		}
		open, tunnels := office(t, "", http.StatusOK)
		if err := reach(open); !errors.Is(err, io.EOF) || *tunnels != 1 {
			t.Errorf("an open proxy: %v, %d tunnels", err, *tunnels)
		}
		locked, _ := office(t, "clerk:p@ss word", http.StatusOK)
		if err := reach("http://clerk:p%40ss%20word@" + locked); !errors.Is(err, io.EOF) {
			t.Errorf("with a sign-in: %v", err)
		}
		if err := reach(locked); !errors.Is(err, link.ErrProxySignIn) {
			t.Errorf("without its sign-in: %v", err)
		}
		closed, _ := office(t, "", http.StatusForbidden)
		var refused *link.ProxyError
		if err := reach(closed); !errors.As(err, &refused) || refused.Status != http.StatusForbidden || link.Answered(err) {
			t.Errorf("a proxy that refuses: %v", err)
		}
	})
}

func TestADownload(t *testing.T) {
	files := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/bridge/abc":
			_, _ = w.Write([]byte("the program"))
		case "/bridge/elsewhere":
			http.Redirect(w, r, "/bridge/abc", http.StatusFound)
		default:
			http.NotFound(w, r)
		}
	}))
	defer files.Close()
	roots := x509.NewCertPool()
	roots.AddCert(files.Certificate())
	port := files.URL[strings.LastIndex(files.URL, ":"):]
	fetch := func(proxy, address string) (string, error) {
		l, err := link.New("127.0.0.1:1", roots, func() string { return proxy })
		if err != nil {
			t.Fatal(err)
		}
		body, err := l.Fetch(t.Context(), address)
		if err != nil {
			return "", err
		}
		defer body.Close() //nolint:errcheck // read only
		text, err := io.ReadAll(body)
		return string(text), err
	}
	if text, err := fetch(link.Direct, files.URL+"/bridge/abc"); err != nil || text != "the program" {
		t.Errorf("%q, %v", text, err)
	}
	proxy, tunnels := office(t, "", http.StatusOK)
	if text, err := fetch(proxy, files.URL+"/bridge/abc"); err != nil || text != "the program" || *tunnels != 1 {
		t.Errorf("through the proxy: %q, %v, %d tunnels", text, err, *tunnels)
	}
	for _, not := range []string{files.URL + "/bridge/none", files.URL + "/bridge/elsewhere", "https://localhost" + port + "/bridge/abc"} {
		if text, err := fetch(link.Direct, not); err == nil {
			t.Errorf("%s: %q", not, text)
		}
	}
	plain := httptest.NewServer(files.Config.Handler) // a developer's own machine
	defer plain.Close()
	if text, err := fetch(link.Direct, plain.URL+"/bridge/abc"); err != nil || text != "the program" {
		t.Errorf("%q, %v", text, err)
	}
}

func TestTheEnvironmentsProxy(t *testing.T) {
	relay := relaytest.Start(t)
	l, err := link.New("bridge.example.com:443", relay.Roots, func() string { return "" })
	if err != nil {
		t.Fatal(err)
	}
	proxy, _ := office(t, "", http.StatusForbidden)
	t.Setenv("HTTPS_PROXY", "http://"+proxy)
	t.Setenv("NO_PROXY", "")
	_, asked := asking(t)
	var refused *link.ProxyError
	if _, err := l.Pair(t.Context(), link.GRPC, asked); !errors.As(err, &refused) {
		t.Errorf("%v", err)
	}
}

func TestAProxyAsTheOwnerTypesIt(t *testing.T) {
	for text, want := range map[string]string{
		"proxy:8080":                   "http://proxy:8080",
		"http://proxy:8080/":           "http://proxy:8080/",
		"https://a:b@proxy.local:3128": "https://a:b@proxy.local:3128",
	} {
		if got, err := link.ParseProxy(text); err != nil || got.String() != want {
			t.Errorf("%s: %v, %v", text, got, err)
		}
	}
	for _, text := range []string{"proxy", "socks5://proxy:1080", "http://proxy", "http://proxy:80/pac", ":8080", "a:pa ss@b:80:"} {
		if got, err := link.ParseProxy(text); err == nil || strings.Contains(err.Error(), "pa ss") {
			t.Errorf("%s: %v, %v", text, got, err)
		}
	}
}
