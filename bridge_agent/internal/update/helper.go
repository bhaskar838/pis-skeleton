package update

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"sync"

	"dcs-pis.app/bridge/agent/internal/odbc"
	"dcs-pis.app/bridge/agent/internal/vault"
)

const (
	helperFolder = "helper"
	helperVerb   = "odbc"
)

// Helpers starts the processes ODBC drivers run in. A driver needs a program that can load it, of as many bits as it has.
// Where the agent itself is one, it is started again (odbc.Native); what else is needed it carries inside itself, so that
// it is what DCS signed and never of another release: for the 32-bit drivers of old software on Windows (ADR-0179), and
// for every driver on Linux (ADR-0189).
type Helpers struct {
	own     string
	dir     string
	carried []byte
	bits    int // of the drivers it is for
	native  bool

	mu sync.Mutex
}

// NewHelpers keeps the program the agent carries (none: empty), for drivers of that many bits, in a folder in the agent's
// own.
func NewHelpers(dataDir string, carried []byte, bits int) (*Helpers, error) {
	own, err := os.Executable()
	if err != nil {
		return nil, err
	}
	return &Helpers{
		own: own, dir: filepath.Join(dataDir, helperFolder), carried: carried, bits: bits, native: odbc.Native,
	}, nil
}

// Any says whether this agent can read any data source at all.
func (h *Helpers) Any() bool { return h.native || len(h.carried) > 0 }

// Start starts a helper for drivers of that many bits.
func (h *Helpers) Start(bits int) (odbc.Process, error) {
	switch {
	case bits == strconv.IntSize && h.native:
		return startHelper(h.own, helperVerb)
	case bits == h.bits && len(h.carried) > 0:
		program, err := h.unpacked()
		if err != nil {
			return nil, err
		}
		return startHelper(program)
	default:
		return nil, odbc.ErrNoHelper
	}
}

// unpacked is the carried program as a file. It is compared with what the agent carries before every start, though only
// the agent's own account and administrators can write in its folder.
func (h *Helpers) unpacked() (string, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if err := vault.Folder(h.dir); err != nil {
		return "", err
	}
	sum := sha256.Sum256(h.carried)
	name := fmt.Sprintf("dcs-bridge-odbc%d-%s", h.bits, hex.EncodeToString(sum[:6]))
	if runtime.GOOS == "windows" {
		name += ".exe"
	}
	path := filepath.Join(h.dir, name)
	there, err := os.ReadFile(path) //nolint:gosec // a name of its own making
	if err == nil && bytes.Equal(there, h.carried) {
		return path, nil
	} else if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return "", err
	}
	others, err := os.ReadDir(h.dir)
	if err != nil {
		return "", err
	}
	for _, other := range others { // of releases before this one; one that still runs is left for the next time
		_ = os.Remove(filepath.Join(h.dir, other.Name())) //nolint:errcheck,gosec // see above; names of its own folder
	}
	return path, errors.Join(vault.Replace(path, h.carried), os.Chmod(path, 0o700)) //nolint:gosec // a program, for its own account
}
