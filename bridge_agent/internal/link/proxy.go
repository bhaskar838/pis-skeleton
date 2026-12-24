package link

import (
	"bufio"
	"context"
	"crypto/tls"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"

	"golang.org/x/net/http/httpproxy"
)

// Direct is the owner's choice of no proxy, whatever the machine says.
const Direct = "direct"

// ErrProxySignIn is a proxy that asks for a name and a password, or refused the ones it got.
var ErrProxySignIn = errors.New("the proxy asks for a sign-in")

// ProxyError is a proxy that did not let the agent through.
type ProxyError struct{ Status int }

func (e *ProxyError) Error() string { return fmt.Sprintf("the proxy answered %d", e.Status) }

// ParseProxy reads a proxy's address as the owner types it: "proxy.office.example:8080", or with http(s):// and
// name:password@ before it.
func ParseProxy(text string) (*url.URL, error) {
	if !strings.Contains(text, "://") {
		text = "http://" + text
	}
	proxy, err := url.Parse(text)
	if err != nil { // its words would repeat the password
		return nil, errors.New("a proxy is written as host:port")
	}
	if proxy.Scheme != "http" && proxy.Scheme != "https" {
		return nil, errors.New("a proxy's address begins with http:// or https://")
	}
	if proxy.Hostname() == "" || proxy.Port() == "" || strings.Trim(proxy.Path, "/") != "" || proxy.RawQuery != "" {
		return nil, errors.New("a proxy is written as host:port")
	}
	return proxy, nil
}

// proxyFor is the proxy between this machine and relay (host:port), nil for none: the owner's choice, then the
// environment's (HTTPS_PROXY, NO_PROXY), then the system's own setting for services.
func proxyFor(chosen, relay string) (*url.URL, error) {
	switch chosen {
	case Direct:
		return nil, nil //nolint:nilnil // none
	case "":
		target := &url.URL{Scheme: "https", Host: relay}
		if proxy, err := httpproxy.FromEnvironment().ProxyFunc()(target); err != nil || proxy != nil {
			return proxy, err
		}
		configured := systemProxy()
		return configured.ProxyFunc()(target)
	default:
		return ParseProxy(chosen)
	}
}

// through opens a tunnel to target over proxy (HTTP CONNECT). The TLS inside it is the relay's: the proxy sees where
// the agent goes, and nothing else.
func through(ctx context.Context, dial dialFunc, proxy *url.URL, target string) (net.Conn, error) {
	conn, err := dial(ctx, "tcp", proxy.Host)
	if err != nil {
		return nil, err
	}
	stop := context.AfterFunc(ctx, func() { _ = conn.Close() })
	defer stop()
	if proxy.Scheme == "https" {
		conn = tls.Client(conn, &tls.Config{ServerName: proxy.Hostname(), MinVersion: tls.VersionTLS12})
	}
	tunnel, err := connect(conn, proxy, target)
	if err != nil {
		_ = conn.Close()
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, err
	}
	return tunnel, nil
}

func connect(conn net.Conn, proxy *url.URL, target string) (net.Conn, error) {
	request := &http.Request{
		Method: http.MethodConnect, URL: &url.URL{Opaque: target}, Host: target, Header: http.Header{},
	}
	if proxy.User != nil {
		password, _ := proxy.User.Password()
		request.Header.Set("Proxy-Authorization",
			"Basic "+base64.StdEncoding.EncodeToString([]byte(proxy.User.Username()+":"+password)))
	}
	if err := request.Write(conn); err != nil {
		return nil, err
	}
	answers := bufio.NewReaderSize(io.LimitReader(conn, 64<<10), 4<<10)
	answer, err := http.ReadResponse(answers, request)
	if err != nil {
		return nil, fmt.Errorf("the proxy's answer cannot be read: %w", err)
	}
	_ = answer.Body.Close() // a CONNECT that worked has none
	switch {
	case answer.StatusCode == http.StatusProxyAuthRequired:
		return nil, ErrProxySignIn
	case answer.StatusCode != http.StatusOK:
		return nil, &ProxyError{Status: answer.StatusCode}
	case answers.Buffered() > 0: // the relay speaks only after the agent: these are the proxy's
		return nil, errors.New("the proxy sent more than an answer")
	}
	return conn, nil
}
