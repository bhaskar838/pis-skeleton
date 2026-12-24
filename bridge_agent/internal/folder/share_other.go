//go:build !windows

package folder

import "dcs-pis.app/bridge/agent/internal/work"

const (
	example     = "/srv/exports"
	folderTitle = "Folder (a share is mounted by this computer's administrator)"
	notThere    = "There is no such folder on this computer."
)

// signIn has no fields: whoever mounts a share here signs in to it.
var signIn []work.Field

// shareOf has none: a mounted share is a folder like any other.
func shareOf(string) string { return "" }

func connect(string, string, string) error { return nil }

func refused(error) bool { return false }

// inUse has nothing to say: a file that somebody writes can be read, and is then found to change.
func inUse(error) bool { return false }
