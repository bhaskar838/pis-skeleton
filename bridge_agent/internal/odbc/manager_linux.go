//go:build cgo

package odbc

/*
#cgo LDFLAGS: -ldl
#include <dlfcn.h>
#include <locale.h>
#include <stdint.h>
#include <stdlib.h>

#define MOST 14
typedef uintptr_t (*any_proc)(uintptr_t, uintptr_t, uintptr_t, uintptr_t, uintptr_t, uintptr_t, uintptr_t,
	uintptr_t, uintptr_t, uintptr_t, uintptr_t, uintptr_t, uintptr_t, uintptr_t);

// Every argument of ODBC's is a whole number or a pointer: each has a place of eight bytes, in a register or on the stack,
// and a function that takes fewer never looks at the rest.
static uintptr_t call(void *proc, const uintptr_t *a) {
	return ((any_proc)proc)(a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7], a[8], a[9], a[10], a[11], a[12], a[13]);
}

static void *open_library(const char *name) { return dlopen(name, RTLD_NOW | RTLD_LOCAL); }

// Drivers write text of the system's kind by the program's locale: UTF-8, whatever the service was started with.
// Numbers keep C's own form, with a point.
static void speak_utf8(void) {
	if (setlocale(LC_CTYPE, "C.UTF-8") == NULL) setlocale(LC_CTYPE, "en_US.UTF-8");
}
*/
import "C"

import (
	"errors"
	"os"
	"strings"
	"unsafe"
)

// Native says that drivers can be loaded into this program.
const Native = true

// library is unixODBC, by the name every release since 2009 has.
const library = "libodbc.so.2"

// proc is one of the driver manager's functions. Its Call keeps what its arguments point to where it is.
type proc struct{ at unsafe.Pointer }

// Call is as windows.LazyProc's.
//
//go:uintptrescapes
func (p *proc) Call(arguments ...uintptr) (uintptr, uintptr, error) {
	var all [C.MOST]C.uintptr_t
	for i, one := range arguments {
		all[i] = C.uintptr_t(one)
	}
	return uintptr(C.call(p.at, &all[0])), 0, nil
}

// load finds this computer's driver manager. It is looked for when the program runs and not when it is made: a computer
// without one is told so.
func load() (*manager, error) {
	C.speak_utf8()
	// A list of the agent's own account is none of the computer's; unixODBC would make one in its folder.
	if err := os.Setenv("ODBCINI", os.DevNull); err != nil {
		return nil, err
	}
	name := C.CString(library)
	defer C.free(unsafe.Pointer(name))
	found := C.open_library(name)
	if found == nil {
		return nil, errors.New("this computer has no unixODBC")
	}
	whole := true
	m := managerOf(func(function string) *proc {
		name := C.CString(function)
		defer C.free(unsafe.Pointer(name))
		at := C.dlsym(found, name)
		whole = whole && at != nil
		return &proc{at}
	})
	if !whole {
		return nil, errors.New("this computer's unixODBC lacks a function")
	}
	return m, nil
}

// fromSystem is text a driver wrote in the program's locale.
func fromSystem(raw []byte) string { return strings.ToValidUTF8(string(raw), "\uFFFD") }

// toSystem is text for such a driver, and whether all of it can be said to one.
func toSystem(text string) ([]byte, bool) { return []byte(text), true }
