// Package config reads the file the installer wrote: which relay this machine calls, and where the agent keeps things.
// What the owner decides (which data DCS may read, a proxy, a pause) is set on the local page (package settings).
package config

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

// Relay is the relay's address when the file names none. A release's build sets it.
var Relay = "bridge.dcs-pis.app:443"

// Downloads is where the files of releases are, each named by its SHA-256 (ADR-0169), when the file names no other place.
// A release's build sets it.
var Downloads = "https://downloads.dcs-pis.app/bridge/"

// Page is where the local page is when the file does not say: a port that nothing registers, below those that systems
// give out by themselves.
const Page = "127.0.0.1:18473"

// Config is the deployment's part of an agent's settings.
type Config struct {
	Relay   string `json:"relay"`    // host:port
	CAFile  string `json:"ca_file"`  // the relay's CA, where it is not a public one (development)
	DataDir string `json:"data_dir"` // the vault and the spool
	LogDir  string `json:"log_dir"`
	Page    string `json:"page"` // the local page's address: on this machine, never on the network
	// Downloads is where new releases are fetched from. Whatever is there, only what DCS signed is used.
	Downloads string `json:"downloads"`
}

// DefaultPath is where the installers put the file.
func DefaultPath() string { return filepath.Join(home(), "agent.json") }

// Read reads the file at path, or the defaults when there is none. It names the relay the agent trusts and where the keys
// are kept, so one that somebody other than an administrator wrote is refused.
func Read(path string) (Config, error) {
	c := Config{Relay: Relay, DataDir: dataDir(), LogDir: logDir(), Page: Page, Downloads: Downloads}
	text, err := contents(path)
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return c, err
	}
	if err == nil {
		decoder := json.NewDecoder(bytes.NewReader(bytes.TrimPrefix(text, []byte("\xef\xbb\xbf")))) // Notepad's mark
		decoder.DisallowUnknownFields()
		if err := decoder.Decode(&c); err != nil {
			return c, fmt.Errorf("%s: %w", path, err)
		}
		if _, err := decoder.Token(); !errors.Is(err, io.EOF) {
			return c, fmt.Errorf("%s holds more than one object", path)
		}
	}
	return c, c.check()
}

func contents(path string) ([]byte, error) {
	file, err := os.Open(path) //nolint:gosec // the command line's, or the installer's
	if err != nil {
		return nil, err
	}
	defer file.Close() //nolint:errcheck // read only
	if err := trusted(file); err != nil {
		return nil, err
	}
	return io.ReadAll(file)
}

func (c Config) check() error {
	host, port, err := net.SplitHostPort(c.Relay)
	if err != nil || host == "" {
		return fmt.Errorf("relay %q is not host:port", c.Relay)
	}
	if number, err := strconv.ParseUint(port, 10, 16); err != nil || number == 0 {
		return fmt.Errorf("relay %q is not host:port", c.Relay)
	}
	if page, err := netip.ParseAddrPort(c.Page); err != nil || !page.Addr().IsLoopback() || page.Port() == 0 {
		return fmt.Errorf("page %q is not an address of this machine alone, such as %s", c.Page, Page)
	}
	if place, err := url.Parse(c.Downloads); err != nil || place.Host == "" || !strings.HasSuffix(place.Path, "/") ||
		place.Scheme != "https" && (place.Scheme != "http" || !here(place.Hostname())) {
		return fmt.Errorf("downloads %q is not an https:// address that ends with /", c.Downloads)
	}
	for name, dir := range map[string]string{"data_dir": c.DataDir, "log_dir": c.LogDir} {
		if !filepath.IsAbs(dir) {
			return fmt.Errorf("%s %q is not a whole path", name, dir)
		}
	}
	return nil
}

// here says whether a host is this machine (development).
func here(host string) bool {
	address, err := netip.ParseAddr(host)
	return host == "localhost" || err == nil && address.IsLoopback()
}
