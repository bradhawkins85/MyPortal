package live

import (
	"errors"
	"fmt"
	"os"
	"runtime"
	"sort"
	"sync"
	"time"
)

// Process is one row of the task manager.
type Process struct {
	PID         int        `json:"pid"`
	PPID        int        `json:"ppid"`
	Name        string     `json:"name"`
	User        string     `json:"user"`
	CPUPercent  float64    `json:"cpu_percent"`
	MemoryBytes uint64     `json:"memory_bytes"`
	Threads     int        `json:"threads"`
	Path        string     `json:"path,omitempty"`
	Command     string     `json:"command,omitempty"`
	Started     *time.Time `json:"started,omitempty"`

	// Recent per-second rates. A field is left out when the device cannot
	// report it for this process, so the page can show it as unknown.
	DiskReadBps  *float64 `json:"disk_read_bps,omitempty"`
	DiskWriteBps *float64 `json:"disk_write_bps,omitempty"`
	NetRxBps     *float64 `json:"net_rx_bps,omitempty"`
	NetTxBps     *float64 `json:"net_tx_bps,omitempty"`

	// cpuTime is cumulative CPU time; platforms that report a share
	// directly set CPUPercent and leave it at -1.
	cpuTime time.Duration
	// io holds cumulative disk bytes when ioKnown is set.
	io      diskIO
	ioKnown bool
}

type diskIO struct{ read, write uint64 }

// socketTraffic is the cumulative traffic of one socket (or, where the
// platform only reports totals, of one process) and the process that owns it.
type socketTraffic struct {
	PID    int
	RX, TX uint64
}

const maxProcesses = 5000

// procSampler keeps the previous CPU times so each list shows recent use.
type procSampler struct {
	mu   sync.Mutex
	at   time.Time
	cpu  map[int]time.Duration
	disk map[int]diskIO
	// net is keyed by socket, so traffic on a socket that closes between
	// samples does not read as a drop for its process.
	net   map[string]socketTraffic
	netOK bool
	freq  time.Duration
}

func newProcSampler() *procSampler { return &procSampler{freq: 500 * time.Millisecond} }

func (p *procSampler) list() ([]Process, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.cpu == nil || time.Since(p.at) > 30*time.Second {
		first, err := readProcesses()
		if err != nil {
			return nil, err
		}
		sockets, netErr := readSocketTraffic()
		p.remember(first, sockets, netErr == nil)
		time.Sleep(p.freq)
	}
	procs, err := readProcesses()
	if err != nil {
		return nil, err
	}
	sockets, netErr := readSocketTraffic()
	elapsed := time.Since(p.at)
	seconds := elapsed.Seconds()
	var rx, tx map[int]float64
	if netErr == nil && p.netOK && seconds > 0 {
		rx, tx = socketRates(p.net, sockets, seconds)
	}
	cores := float64(runtime.NumCPU())
	for i := range procs {
		if procs[i].cpuTime < 0 {
			procs[i].CPUPercent = min(procs[i].CPUPercent/cores, 100)
			continue
		}
		before, ok := p.cpu[procs[i].PID]
		if ok && procs[i].cpuTime >= before && elapsed > 0 {
			percent := float64(procs[i].cpuTime-before) * 100 / float64(elapsed) / cores
			procs[i].CPUPercent = min(percent, 100)
		}
		if procs[i].ioKnown {
			read, write := 0.0, 0.0
			if before, ok := p.disk[procs[i].PID]; ok && seconds > 0 {
				read = counterRate(before.read, procs[i].io.read, seconds)
				write = counterRate(before.write, procs[i].io.write, seconds)
			}
			procs[i].DiskReadBps, procs[i].DiskWriteBps = &read, &write
		}
		if rx != nil {
			in, out := rx[procs[i].PID], tx[procs[i].PID]
			procs[i].NetRxBps, procs[i].NetTxBps = &in, &out
		}
	}
	p.remember(procs, sockets, netErr == nil)
	sort.Slice(procs, func(i, j int) bool { return procs[i].PID < procs[j].PID })
	if len(procs) > maxProcesses {
		procs = procs[:maxProcesses]
	}
	return procs, nil
}

func (p *procSampler) remember(procs []Process, sockets map[string]socketTraffic, netOK bool) {
	p.cpu = make(map[int]time.Duration, len(procs))
	p.disk = make(map[int]diskIO, len(procs))
	for _, proc := range procs {
		p.cpu[proc.PID] = proc.cpuTime
		if proc.ioKnown {
			p.disk[proc.PID] = proc.io
		}
	}
	p.net, p.netOK = sockets, netOK
	p.at = time.Now()
}

func counterRate(before, now uint64, seconds float64) float64 {
	if now < before || seconds <= 0 {
		return 0
	}
	return float64(now-before) / seconds
}

// socketRates turns two socket snapshots into bytes per second for each
// process. A socket that is new since the last snapshot opened during the
// interval, so all of its traffic counts.
func socketRates(before, now map[string]socketTraffic, seconds float64) (rx, tx map[int]float64) {
	rx, tx = map[int]float64{}, map[int]float64{}
	for key, sock := range now {
		prev, ok := before[key]
		if ok && prev.PID != sock.PID {
			ok = false
		}
		if !ok {
			prev = socketTraffic{PID: sock.PID}
		}
		rx[sock.PID] += counterRate(prev.RX, sock.RX, seconds)
		tx[sock.PID] += counterRate(prev.TX, sock.TX, seconds)
	}
	return rx, tx
}

// descendants lists pid's child processes, deepest first, so a tree is
// ended from the leaves up.
func descendants(procs []Process, pid int) []int {
	children := map[int][]int{}
	for _, proc := range procs {
		if proc.PID != proc.PPID {
			children[proc.PPID] = append(children[proc.PPID], proc.PID)
		}
	}
	var out []int
	seen := map[int]bool{pid: true}
	var walk func(int)
	walk = func(parent int) {
		for _, child := range children[parent] {
			if seen[child] {
				continue
			}
			seen[child] = true
			walk(child)
			out = append(out, child)
		}
	}
	walk(pid)
	return out
}

func protectedPID(pid int) error {
	if pid <= 0 || pid == os.Getpid() || protectedSystemPID(pid) {
		return fmt.Errorf("process %d cannot be ended from here", pid)
	}
	return nil
}

type killArgs struct {
	PID   int  `json:"pid"`
	Force bool `json:"force"`
	Tree  bool `json:"tree"`
}

func init() {
	register("process.list", func(s *Session, req Request) (interface{}, error) {
		procs, err := s.procs.list()
		if err != nil {
			return nil, err
		}
		return map[string]interface{}{"processes": procs, "cores": runtime.NumCPU()}, nil
	})
	register("process.kill", func(s *Session, req Request) (interface{}, error) {
		var args killArgs
		if err := decode(req, &args); err != nil {
			return nil, err
		}
		if err := protectedPID(args.PID); err != nil {
			return nil, err
		}
		targets := []int{}
		if args.Tree {
			procs, err := readProcesses()
			if err != nil {
				return nil, err
			}
			for _, child := range descendants(procs, args.PID) {
				if protectedPID(child) == nil {
					targets = append(targets, child)
				}
			}
		}
		targets = append(targets, args.PID)
		var errs []error
		ended := 0
		for _, pid := range targets {
			if err := killProcess(pid, args.Force); err != nil {
				errs = append(errs, fmt.Errorf("process %d: %w", pid, err))
				continue
			}
			ended++
		}
		if ended == 0 && len(errs) > 0 {
			return nil, errors.Join(errs...)
		}
		result := map[string]interface{}{"ended": ended}
		if len(errs) > 0 {
			result["warning"] = errors.Join(errs...).Error()
		}
		return result, nil
	})
}
