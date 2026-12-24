package machine

import (
	"fmt"
	"strings"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"
)

const (
	firstWindows11 = 22000
	workstation    = 1 // VER_NT_WORKSTATION
)

// version is "Windows Server 2016 Standard (10.0.14393)".
func version() string {
	is := windows.RtlGetVersion() // GetVersion answers programs what their manifest says, not what runs
	number := fmt.Sprintf("%d.%d.%d", is.MajorVersion, is.MinorVersion, is.BuildNumber)
	key, err := registry.OpenKey(registry.LOCAL_MACHINE, `SOFTWARE\Microsoft\Windows NT\CurrentVersion`, registry.QUERY_VALUE)
	if err != nil {
		return "Windows (" + number + ")"
	}
	defer key.Close() //nolint:errcheck // read only
	name, _, err := key.GetStringValue("ProductName")
	if err != nil || name == "" {
		name = "Windows"
	}
	if is.BuildNumber >= firstWindows11 && is.ProductType == workstation { // it still says 10
		name = strings.Replace(name, "Windows 10", "Windows 11", 1)
	}
	return name + " (" + number + ")"
}
