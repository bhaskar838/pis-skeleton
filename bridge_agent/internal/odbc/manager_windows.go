package odbc

import (
	"strings"
	"unsafe"

	"golang.org/x/sys/windows"
)

// Native says that drivers can be loaded into this program.
const Native = true

// proc is one of the driver manager's functions. Its Call keeps what its arguments point to where it is.
type proc = windows.LazyProc

// load finds Windows' own driver manager, which every Windows has: the 64-bit one in a 64-bit program, and the 32-bit
// one, with the drivers of old software, in a 32-bit program.
func load() (*manager, error) {
	dll := windows.NewLazySystemDLL("odbc32.dll")
	if err := dll.Load(); err != nil {
		return nil, err
	}
	return managerOf(dll.NewProc), nil
}

// fromSystem is text in the system's own code page.
func fromSystem(raw []byte) string {
	if len(raw) == 0 {
		return ""
	}
	size, err := windows.MultiByteToWideChar(windows.GetACP(), 0, &raw[0], int32(len(raw)), nil, 0) //nolint:gosec // a value's
	if err != nil {
		return strings.ToValidUTF8(string(raw), "\uFFFD")
	}
	wide := make([]uint16, size)
	if _, err := windows.MultiByteToWideChar(windows.GetACP(), 0, &raw[0], int32(len(raw)), &wide[0], size); err != nil { //nolint:gosec // as above
		return strings.ToValidUTF8(string(raw), "\uFFFD")
	}
	return windows.UTF16ToString(append(wide, 0))
}

const (
	noBestFit = 0x400 // WC_NO_BEST_FIT_CHARS
	utf8      = 65001 // which has every letter, and takes no flag
)

var wideToMulti = windows.NewLazySystemDLL("kernel32.dll").NewProc("WideCharToMultiByte")

// toSystem is text in the system's own code page, and whether that has all of its letters.
func toSystem(text string) ([]byte, bool) {
	if text == "" || windows.GetACP() == utf8 {
		return []byte(text), true
	}
	wide, length := wideOf(text)
	raw := make([]byte, 4*length) // no code page needs more
	var lost int32
	size, _, _ := wideToMulti.Call(uintptr(windows.GetACP()), noBestFit, uintptr(unsafe.Pointer(&wide[0])), arg(length),
		uintptr(unsafe.Pointer(&raw[0])), arg(len(raw)), 0, uintptr(unsafe.Pointer(&lost)))
	return raw[:size], size > 0 && lost == 0
}
