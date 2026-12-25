package odbc

import (
	"cmp"
	"errors"
	"io/fs"
	"slices"
	"strings"

	"golang.org/x/sys/windows/registry"
)

const listed = `SOFTWARE\ODBC\ODBC.INI\ODBC Data Sources`

// Installed are the data sources somebody has set up on this computer for everybody ("System DSN"). One set up for a
// person alone is theirs: a service does not see it.
func Installed() ([]Installation, error) {
	var found []Installation
	var failed error
	for _, view := range []struct {
		bits  int
		reads uint32
	}{{64, registry.WOW64_64KEY}, {32, registry.WOW64_32KEY}} {
		key, err := registry.OpenKey(registry.LOCAL_MACHINE, listed, registry.QUERY_VALUE|view.reads)
		if errors.Is(err, fs.ErrNotExist) {
			continue
		} else if err != nil {
			failed = errors.Join(failed, err)
			continue
		}
		names, err := key.ReadValueNames(0)
		for _, name := range names {
			driver, _, err := key.GetStringValue(name)
			if err == nil && name != "" { // "": the key's own
				found = append(found, Installation{Name: name, Driver: driver, Bits: view.bits})
			}
		}
		failed = errors.Join(failed, err, key.Close())
	}
	slices.SortFunc(found, func(a, b Installation) int {
		return cmp.Or(strings.Compare(strings.ToLower(a.Name), strings.ToLower(b.Name)), b.Bits-a.Bits)
	})
	return found, failed
}
