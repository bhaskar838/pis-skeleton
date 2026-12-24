package throttle

import (
	"errors"
	"fmt"
	"sync"
	"unsafe"

	"golang.org/x/sys/windows"
)

// JOBOBJECT_CPU_RATE_CONTROL_INFORMATION
type cpuRate struct {
	flags uint32
	rate  uint32 // hundredths of a per cent of the whole machine
}

const (
	cpuRateInformation = 15 // JobObjectCpuRateControlInformation
	rateEnable         = 0x1
	rateHardCap        = 0x4
	lowIO              = uint32(1) // IoPriorityLow
)

// own is the job object this process is in. Its handle stays open as long as the process runs.
var own = sync.OnceValues(func() (windows.Handle, error) {
	job, err := windows.CreateJobObject(nil, nil)
	if err != nil {
		return 0, err
	}
	if err := windows.AssignProcessToJobObject(job, windows.CurrentProcess()); err != nil {
		return 0, errors.Join(err, windows.CloseHandle(job))
	}
	return job, nil
})

// Gently has everyone else on this machine served first: the processor and the disk.
func Gently() error {
	priority := lowIO
	return errors.Join(
		windows.SetPriorityClass(windows.CurrentProcess(), windows.BELOW_NORMAL_PRIORITY_CLASS),
		windows.NtSetInformationProcess(windows.CurrentProcess(), windows.ProcessIoPriority,
			unsafe.Pointer(&priority), uint32(unsafe.Sizeof(priority))), //nolint:gosec // the call's own value
	)
}

// Cap is the most of the machine's processors this process may use, in per cent.
func Cap(percent uint32) error {
	job, err := own()
	if err != nil {
		return fmt.Errorf("no job object: %w", err)
	}
	limit := cpuRate{flags: rateEnable | rateHardCap, rate: percent * 100}
	if percent >= 100 {
		limit = cpuRate{}
	}
	_, err = windows.SetInformationJobObject(job, cpuRateInformation,
		uintptr(unsafe.Pointer(&limit)), uint32(unsafe.Sizeof(limit))) //nolint:gosec // the call's own struct
	return err
}
