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
	"os"
	"path/filepath"
	"strconv"
)

// Relay is the relay's address when the file names none. A release's build sets it.
var Relay = "bridge.dcs-pis.app:443"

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
}

// DefaultPath is where the installers put the file.
func DefaultPath() string { return filepath.Join(home(), "agent.json") }

// Read reads the file at path, or the defaults when there is none.
func Read(path string) (Config, error) {
	c := Config{Relay: Relay, DataDir: dataDir(), LogDir: logDir(), Page: Page}
	text, err := os.ReadFile(path) //nolint:gosec // the command line's, or the installer's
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
	for name, dir := range map[string]string{"data_dir": c.DataDir, "log_dir": c.LogDir} {
		if !filepath.IsAbs(dir) {
			return fmt.Errorf("%s %q is not a whole path", name, dir)
		}
	}
	return nil
}
