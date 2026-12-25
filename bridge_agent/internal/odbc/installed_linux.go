package odbc

import (
	"bufio"
	"errors"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
)

// maxList is more than any computer's list of data sources.
const maxList = 1 << 20

// systemLists are where unixODBC keeps the data sources of the whole computer: where most systems have it, SUSE's place,
// and one built from its sources.
var systemLists = []string{"/etc/odbc.ini", "/etc/unixODBC/odbc.ini", "/usr/local/etc/odbc.ini"}

// Installed are the data sources somebody has set up on this computer for everybody. One in a person's own .odbc.ini is
// theirs: a service does not see it.
func Installed() ([]Installation, error) {
	lists := systemLists
	if instead := os.Getenv("ODBCSYSINI"); instead != "" { // unixODBC's own word for another folder
		lists = []string{filepath.Join(instead, "odbc.ini")}
	}
	for _, list := range lists {
		file, err := os.Open(list) //nolint:gosec // the system's, or where its administrator says it is
		if errors.Is(err, fs.ErrNotExist) {
			continue
		} else if err != nil {
			return nil, err
		}
		defer file.Close() //nolint:errcheck,revive // it is only read, and it is the last one
		return listedIn(io.LimitReader(file, maxList))
	}
	return nil, nil
}

// listedIn reads an odbc.ini: [name] and what is set for it.
func listedIn(text io.Reader) (found []Installation, err error) {
	lines := bufio.NewScanner(text)
	var is *Installation
	for lines.Scan() {
		line := strings.TrimSpace(lines.Text())
		if strings.HasPrefix(line, "[") {
			name, _, _ := strings.Cut(line[1:], "]")
			if name = strings.TrimSpace(name); !nameable(name) {
				is = nil
				continue
			}
			found = append(found, Installation{Name: name, Bits: strconv.IntSize})
			is = &found[len(found)-1]
			continue
		}
		key, set, _ := strings.Cut(line, "=")
		if is != nil && strings.EqualFold(strings.TrimSpace(key), "Driver") {
			is.Driver = strings.TrimSuffix(filepath.Base(strings.TrimSpace(set)), ".so") // a driver's name, or where it is
		}
	}
	found = slices.DeleteFunc(found, func(one Installation) bool { return one.Driver == "" })
	slices.SortStableFunc(found, func(a, b Installation) int {
		return strings.Compare(strings.ToLower(a.Name), strings.ToLower(b.Name))
	})
	return found, lines.Err()
}

// nameable: a data source, and one whose name a connection string can hold, as Windows asks of every one.
func nameable(name string) bool {
	return name != "" && !strings.EqualFold(name, "ODBC Data Sources") && !strings.EqualFold(name, "ODBC") &&
		!strings.ContainsAny(name, "[]{}(),;?*=!@\\\x00")
}
