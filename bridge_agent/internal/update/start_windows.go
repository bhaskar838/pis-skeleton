package update

import (
	"errors"
	"syscall"
	"unsafe"

	"golang.org/x/sys/windows"
)

const programFile = "dcs-bridge.exe"

// Contain has every program this one starts end with it, however it ends. Its handle to the job object is never closed.
func Contain() error {
	job, err := windows.CreateJobObject(nil, nil)
	if err != nil {
		return err
	}
	limit := windows.JOBOBJECT_EXTENDED_LIMIT_INFORMATION{}
	limit.BasicLimitInformation.LimitFlags = windows.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
	if _, err := windows.SetInformationJobObject(job, windows.JobObjectExtendedLimitInformation,
		uintptr(unsafe.Pointer(&limit)), uint32(unsafe.Sizeof(limit))); err != nil { //nolint:gosec // the call's own struct
		return errors.Join(err, windows.CloseHandle(job))
	}
	if err := windows.AssignProcessToJobObject(job, windows.CurrentProcess()); err != nil {
		return errors.Join(err, windows.CloseHandle(job))
	}
	return nil
}

// attributes: no console window opens for a service's program.
func attributes() *syscall.SysProcAttr {
	return &syscall.SysProcAttr{HideWindow: true, CreationFlags: windows.CREATE_NO_WINDOW}
}
