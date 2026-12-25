package throttle

import (
	"runtime"
	"sync"
	"testing"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

func used(t *testing.T) time.Duration {
	t.Helper()
	var made, ended, kernel, user windows.Filetime
	if err := windows.GetProcessTimes(windows.CurrentProcess(), &made, &ended, &kernel, &user); err != nil {
		t.Fatal(err)
	}
	ticks := func(f windows.Filetime) int64 { return int64(f.HighDateTime)<<32 | int64(f.LowDateTime) } // of 100 ns
	return time.Duration(ticks(kernel)+ticks(user)) * 100
}

func TestTheProcessorIsShared(t *testing.T) {
	if err := Gently(); err != nil {
		t.Fatal(err)
	}
	var priority, size uint32
	if err := windows.NtQueryInformationProcess(windows.CurrentProcess(), windows.ProcessIoPriority,
		unsafe.Pointer(&priority), uint32(unsafe.Sizeof(priority)), &size); err != nil || priority != lowIO {
		t.Errorf("the disk's priority is %d, %v", priority, err)
	}
	if err := Cap(5); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := Cap(100); err != nil {
			t.Error(err)
		}
	}()
	var job cpuRate
	handle, err := own()
	if err != nil {
		t.Fatal(err)
	}
	if err := windows.QueryInformationJobObject(handle, cpuRateInformation, uintptr(unsafe.Pointer(&job)),
		uint32(unsafe.Sizeof(job)), nil); err != nil || job.rate != 500 {
		t.Errorf("%+v, %v", job, err)
	}
	before, began, cores := used(t), time.Now(), runtime.NumCPU()
	var busy sync.WaitGroup
	for range cores { // as busy as it can be: all of the machine, but for the cap
		busy.Go(func() {
			for time.Since(began) < 3*time.Second {
			}
		})
	}
	busy.Wait()
	if share := (used(t) - before).Seconds() / time.Since(began).Seconds() / float64(cores); share > 0.15 {
		t.Errorf("it used %.0f%% of the machine", share*100)
	}
}
