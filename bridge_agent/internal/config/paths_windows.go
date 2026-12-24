package config

import (
	"path/filepath"

	"golang.org/x/sys/windows"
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
