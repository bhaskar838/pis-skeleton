package relay

import (
	"context"
	"crypto/tls"
	"log/slog"
	"os"
	"sync"
	"time"
)

// ServerCertificate is the relay's own certificate from its files, read again when they change: whatever renews them
// needs no restart, and agents stay connected.
type ServerCertificate struct {
	certFile, keyFile string
	log               *slog.Logger
	lookEvery         time.Duration

	mu       sync.Mutex
	current  *tls.Certificate
	modified time.Time
	lookedAt time.Time
}

// NewServerCertificate reads the files once, so that a replica without a certificate does not start.
func NewServerCertificate(certFile, keyFile string, log *slog.Logger) (*ServerCertificate, error) {
	c := &ServerCertificate{certFile: certFile, keyFile: keyFile, log: log, lookEvery: time.Minute, lookedAt: time.Now()}
	info, err := os.Stat(certFile)
	if err != nil {
		return nil, err
	}
	pair, err := tls.LoadX509KeyPair(certFile, keyFile)
	if err != nil {
		return nil, err
	}
	c.current, c.modified = &pair, info.ModTime()
	return c, nil
}

// Get is tls.Config's GetCertificate.
func (c *ServerCertificate) Get(hello *tls.ClientHelloInfo) (*tls.Certificate, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if time.Since(c.lookedAt) >= c.lookEvery {
		c.lookedAt = time.Now()
		c.reload(hello.Context())
	}
	return c.current, nil
}

func (c *ServerCertificate) reload(ctx context.Context) {
	info, err := os.Stat(c.certFile)
	if err == nil && info.ModTime().Equal(c.modified) {
		return
	}
	var pair tls.Certificate
	if err == nil {
		pair, err = tls.LoadX509KeyPair(c.certFile, c.keyFile)
	}
	if err != nil { // half written, perhaps: the old one goes on and the files are looked at again
		c.log.ErrorContext(ctx, "the relay's new certificate could not be read", slog.Any("error", err))
		return
	}
	c.current, c.modified = &pair, info.ModTime()
	c.log.InfoContext(ctx, "the relay's certificate was replaced")
}
