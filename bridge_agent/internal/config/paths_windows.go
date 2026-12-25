package config

import (
	"fmt"
	"os"
	"path/filepath"

	"golang.org/x/sys/windows"

	"dcs-pis.app/bridge/agent/internal/access"
)

func home() string {
	data, err := windows.KnownFolderPath(windows.FOLDERID_ProgramData, 0)
	if err != nil {
		data = `C:\ProgramData`
	}
	return filepath.Join(data, "DCS Bridge")
}

func dataDir() string { return filepath.Join(home(), "data") }

func logDir() string { return filepath.Join(home(), "logs") }

// trusted refuses a file of another account. Every user of a computer may make files in ProgramData, and one there first
// would choose the relay that a new agent calls. The file is open already: it is the one that is read.
func trusted(file *os.File) error {
	owner, err := access.OwnerOf(windows.Handle(file.Fd()))
	if err != nil {
		return err
	}
	if ok, err := access.Trusted(owner); err != nil {
		return err
	} else if !ok {
		return fmt.Errorf("%s was written by %s, who is not an administrator: delete it, or have an administrator write it",
			file.Name(), access.Name(owner))
	}
	return nil
}
