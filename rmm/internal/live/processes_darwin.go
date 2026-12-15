package live

import (
	"encoding/binary"
	"errors"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"unsafe"
)

// readProcesses uses ps, which reports each process's recent CPU share
// directly (as a percentage of one processor).
func readProcesses() ([]Process, error) {
	out, err := command("/bin/ps", "-axww", "-o", "pid=,ppid=,user=,%cpu=,rss=,comm=")
	if err != nil {
		return nil, err
	}
	procs := parsePsProcesses(out)
	if len(procs) == 0 {
		return nil, errors.New("ps listed no processes")
	}
	for i := range procs {
		procs[i].io, procs[i].ioKnown = processDiskIO(procs[i].PID)
	}
	return procs, nil
}

func parsePsProcesses(text string) []Process {
	var procs []Process
	for _, line := range strings.Split(text, "\n") {
		fields := strings.Fields(line)
		if len(fields) < 6 {
			continue
		}
		pid, err1 := strconv.Atoi(fields[0])
		ppid, err2 := strconv.Atoi(fields[1])
		cpu, err3 := strconv.ParseFloat(strings.ReplaceAll(fields[3], ",", "."), 64)
		rss, err4 := strconv.ParseUint(fields[4], 10, 64)
		if err1 != nil || err2 != nil || err3 != nil || err4 != nil {
			continue
		}
		// comm is last and may contain spaces.
		path := strings.Join(fields[5:], " ")
		procs = append(procs, Process{
			PID: pid, PPID: ppid, User: fields[2], CPUPercent: cpu, MemoryBytes: rss * 1024,
			Name: filepath.Base(path), Path: path, cpuTime: -1,
		})
	}
	return procs
}

const (
	procInfoCallPIDRusage = 9 // PROC_INFO_CALL_PIDRUSAGE
	rusageInfoV2          = 2 // RUSAGE_INFO_V2
	// Offsets of ri_diskio_bytesread and ri_diskio_byteswritten in
	// struct rusage_info_v2.
	rusageDiskRead  = 144
	rusageDiskWrite = 152
)

// processDiskIO is proc_pid_rusage without cgo: the bytes the process has
// read from and written to disk.
func processDiskIO(pid int) (diskIO, bool) {
	var buf [512]byte // larger than any rusage_info version
	_, _, errno := syscall.Syscall6(syscall.SYS_PROC_INFO, procInfoCallPIDRusage, uintptr(pid), rusageInfoV2, 0, uintptr(unsafe.Pointer(&buf[0])), 0)
	if errno != 0 {
		return diskIO{}, false
	}
	return diskIO{
		read:  binary.LittleEndian.Uint64(buf[rusageDiskRead:]),
		write: binary.LittleEndian.Uint64(buf[rusageDiskWrite:]),
	}, true
}
