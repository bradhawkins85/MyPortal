package live

import (
	"encoding/binary"
	"fmt"
	"sync"
	"syscall"
	"unsafe"

	"golang.org/x/sys/windows"
)

// Windows counts bytes per TCP connection once extended statistics are
// switched on for it, which needs an administrator (the agent runs as
// SYSTEM). Collection is switched on the first time a connection is seen,
// so its traffic is counted from then on.

var (
	iphlpapi                       = windows.NewLazySystemDLL("iphlpapi.dll")
	procGetExtendedTcpTable        = iphlpapi.NewProc("GetExtendedTcpTable")
	procSetPerTcpConnectionEStats  = iphlpapi.NewProc("SetPerTcpConnectionEStats")
	procGetPerTcpConnectionEStats  = iphlpapi.NewProc("GetPerTcpConnectionEStats")
	procSetPerTcp6ConnectionEStats = iphlpapi.NewProc("SetPerTcp6ConnectionEStats")
	procGetPerTcp6ConnectionEStats = iphlpapi.NewProc("GetPerTcp6ConnectionEStats")
)

const (
	tcpTableOwnerPIDConnections = 4
	tcpStateEstablished         = 5
	tcpConnectionEstatsData     = 1
	// sizeof(TCP_ESTATS_DATA_ROD_v0); DataBytesOut is at 0, DataBytesIn at 16.
	tcpEstatsDataRodSize = 96
	tcp4RowOwnerPIDSize  = 24 // MIB_TCPROW_OWNER_PID
	tcp6RowOwnerPIDSize  = 56 // MIB_TCP6ROW_OWNER_PID
	tcp6RowSize          = 52 // MIB_TCP6ROW
)

var (
	estatsMu      sync.Mutex
	estatsEnabled = map[string]bool{}
)

func readSocketTraffic() (map[string]socketTraffic, error) {
	estatsMu.Lock()
	defer estatsMu.Unlock()
	out := map[string]socketTraffic{}
	seen := map[string]bool{}
	v4, err := tcpTable(windows.AF_INET)
	if err != nil {
		return nil, err
	}
	for _, row := range tableRows(v4, tcp4RowOwnerPIDSize) {
		if binary.LittleEndian.Uint32(row[0:4]) != tcpStateEstablished {
			continue
		}
		// MIB_TCPROW is the first 20 bytes of MIB_TCPROW_OWNER_PID.
		key := fmt.Sprintf("4-%x", row[4:20])
		seen[key] = true
		pid := int(binary.LittleEndian.Uint32(row[20:24]))
		if rx, tx, ok := connectionTraffic(key, procSetPerTcpConnectionEStats, procGetPerTcpConnectionEStats, row[:20]); ok {
			out[key] = socketTraffic{PID: pid, RX: rx, TX: tx}
		}
	}
	if v6, err := tcpTable(windows.AF_INET6); err == nil {
		for _, row := range tableRows(v6, tcp6RowOwnerPIDSize) {
			if binary.LittleEndian.Uint32(row[48:52]) != tcpStateEstablished {
				continue
			}
			mib := tcp6Row(row)
			key := fmt.Sprintf("6-%x", mib[4:])
			seen[key] = true
			pid := int(binary.LittleEndian.Uint32(row[52:56]))
			if rx, tx, ok := connectionTraffic(key, procSetPerTcp6ConnectionEStats, procGetPerTcp6ConnectionEStats, mib); ok {
				out[key] = socketTraffic{PID: pid, RX: rx, TX: tx}
			}
		}
	}
	for key := range estatsEnabled {
		if !seen[key] {
			delete(estatsEnabled, key)
		}
	}
	return out, nil
}

// tcpTable returns a MIB_TCP(6)TABLE_OWNER_PID of connections with their PIDs.
func tcpTable(family uint32) ([]byte, error) {
	size := uint32(16 * 1024)
	for attempt := 0; attempt < 5; attempt++ {
		buf := make([]byte, size)
		r, _, _ := procGetExtendedTcpTable.Call(uintptr(unsafe.Pointer(&buf[0])), uintptr(unsafe.Pointer(&size)), 0, uintptr(family), tcpTableOwnerPIDConnections, 0)
		if r == 0 {
			return buf, nil
		}
		if syscall.Errno(r) != windows.ERROR_INSUFFICIENT_BUFFER {
			return nil, syscall.Errno(r)
		}
	}
	return nil, windows.ERROR_INSUFFICIENT_BUFFER
}

// tableRows splits a table whose DWORD count is followed by fixed-size rows.
func tableRows(table []byte, rowSize int) [][]byte {
	if len(table) < 4 {
		return nil
	}
	count := int(binary.LittleEndian.Uint32(table[0:4]))
	var rows [][]byte
	for i := 0; i < count; i++ {
		start := 4 + i*rowSize
		if start+rowSize > len(table) {
			break
		}
		rows = append(rows, table[start:start+rowSize])
	}
	return rows
}

// tcp6Row reorders a MIB_TCP6ROW_OWNER_PID into the MIB_TCP6ROW the
// statistics calls take: the state moves to the front.
func tcp6Row(owner []byte) []byte {
	mib := make([]byte, tcp6RowSize)
	copy(mib[0:4], owner[48:52])
	copy(mib[4:], owner[0:48])
	return mib
}

func connectionTraffic(key string, set, get *windows.LazyProc, row []byte) (rx, tx uint64, ok bool) {
	rowPtr := uintptr(unsafe.Pointer(&row[0]))
	if !estatsEnabled[key] {
		enable := []byte{1} // TCP_ESTATS_DATA_RW_v0{EnableCollection: TRUE}
		if r, _, _ := set.Call(rowPtr, tcpConnectionEstatsData, uintptr(unsafe.Pointer(&enable[0])), 0, uintptr(len(enable)), 0); r != 0 {
			return 0, 0, false
		}
		estatsEnabled[key] = true
	}
	rod := make([]byte, tcpEstatsDataRodSize)
	r, _, _ := get.Call(rowPtr, tcpConnectionEstatsData, 0, 0, 0, 0, 0, 0, uintptr(unsafe.Pointer(&rod[0])), 0, uintptr(len(rod)))
	if r != 0 {
		return 0, 0, false
	}
	return binary.LittleEndian.Uint64(rod[16:24]), binary.LittleEndian.Uint64(rod[0:8]), true
}
