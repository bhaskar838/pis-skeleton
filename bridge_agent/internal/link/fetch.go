package link

import (
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"time"
)

const stalled = time.Minute // without a byte, a download is given up

// Fetch opens a file at address, through the office's proxy when there is one. Whoever reads it checks what it is: nothing
// about where it came from is believed.
func (l *Link) Fetch(ctx context.Context, address string) (io.ReadCloser, error) {
	ctx, cancel := context.WithCancel(ctx)
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, address, nil)
	if err != nil {
		cancel()
		return nil, err
	}
	port := request.URL.Port()
	if port == "" {
		port = "443"
	}
	client := &http.Client{
		CheckRedirect: func(*http.Request, []*http.Request) error { return errors.New("the downloads send elsewhere") },
		Transport: &http.Transport{
			DialContext: l.dial, DisableKeepAlives: true, TLSHandshakeTimeout: handshake, ResponseHeaderTimeout: handshake,
			TLSClientConfig: &tls.Config{MinVersion: tls.VersionTLS12, RootCAs: l.roots},
			Proxy: func(asked *http.Request) (*url.URL, error) {
				if asked.URL.Scheme != "https" { // this machine (development)
					return nil, nil //nolint:nilnil // none
				}
				return proxyFor(l.proxy(), asked.URL.Hostname()+":"+port)
			},
		},
	}
	answer, err := client.Do(request) //nolint:bodyclose // closed by whoever reads it
	if err != nil {
		cancel()
		return nil, err
	}
	if answer.StatusCode != http.StatusOK {
		_ = answer.Body.Close()
		cancel()
		return nil, fmt.Errorf("the downloads answered %d", answer.StatusCode)
	}
	return &download{ReadCloser: answer.Body, late: time.AfterFunc(stalled, cancel), cancel: cancel}, nil
}

// download is a file on its way, given up when it stands still.
type download struct {
	io.ReadCloser
	late   *time.Timer
	cancel context.CancelFunc
}

func (d *download) Read(into []byte) (int, error) {
	n, err := d.ReadCloser.Read(into)
	d.late.Reset(stalled)
	return n, err
}

func (d *download) Close() error {
	d.late.Stop()
	d.cancel()
	return d.ReadCloser.Close()
}
