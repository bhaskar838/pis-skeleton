// Package install is what the installers ask of the agent (ADR-0182): its folders made before it first runs, and
// everything it keeps deleted when it is removed. An installer copies files and registers a service; what those folders
// hold, and who may read them, only the agent knows.
package install

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
)

// LinkFile opens the agent's page, for who installed it. It lies beside agent.json, and the Start menu points at it.
const LinkFile = "DCS Bridge.url"

// CodeFile is where the agent looks for the code of a silent install, once (ADR-0161 §6).
const CodeFile = "pairing-code"

// What the agent keeps, by name, in the order it is deleted: the keys first, so that what an interrupted removal leaves
// behind can be read by nobody.
var (
	inData = []string{
		"vault.key", "unreadable-*", // the vault's key, and vaults set aside with theirs
		"*.sealed", "spool.db*", "page.key", CodeFile, "update", ".next-*",
	}
	inHelper = []string{"dcs-bridge-odbc*", ".next-*"} // what ODBC drivers run in (ADR-0179)
	inLogs   = []string{"bridge.log", "bridge.*.log", "service.log"}
	inHome   = []string{LinkFile, ".next-*"}
)

// Wipe deletes what the agent keeps in its folders, and each folder that is empty then. It goes by the agent's own names:
// an administrator may have pointed it at a folder with other things in it. agent.json is the administrator's, and stays.
func Wipe(home, data, logs string) error {
	return errors.Join(rid(filepath.Join(data, "helper"), inHelper), rid(data, inData), rid(logs, inLogs), rid(home, inHome))
}

func rid(dir string, of []string) error {
	found, err := os.ReadDir(dir)
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	} else if err != nil {
		return err
	}
	var failed error
	for _, name := range of {
		for _, one := range found {
			if ours, _ := filepath.Match(name, one.Name()); ours {
				failed = errors.Join(failed, os.RemoveAll(filepath.Join(dir, one.Name())))
			}
		}
	}
	if left, err := os.ReadDir(dir); err != nil || len(left) > 0 {
		return errors.Join(failed, err)
	}
	return os.Remove(dir)
}
