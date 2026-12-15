package live

import (
	"strconv"
	"strings"
)

// parseNettop reads the "time,name.pid,bytes_in,bytes_out," rows that
// macOS's nettop prints. It lives here so it is tested on every platform.
func parseNettop(text string) map[string]socketTraffic {
	var traffic map[string]socketTraffic
	for _, line := range strings.Split(text, "\n") {
		fields := strings.Split(strings.TrimSuffix(strings.TrimSpace(line), ","), ",")
		if len(fields) < 4 {
			continue
		}
		rx, err1 := strconv.ParseUint(fields[len(fields)-2], 10, 64)
		tx, err2 := strconv.ParseUint(fields[len(fields)-1], 10, 64)
		if err1 != nil || err2 != nil {
			continue
		}
		// The name may hold commas or dots; the PID follows the last dot.
		name := strings.Join(fields[1:len(fields)-2], ",")
		dot := strings.LastIndexByte(name, '.')
		if dot < 0 {
			continue
		}
		pid, err := strconv.Atoi(name[dot+1:])
		if err != nil {
			continue
		}
		if traffic == nil {
			traffic = map[string]socketTraffic{}
		}
		key := strconv.Itoa(pid)
		sum := traffic[key]
		traffic[key] = socketTraffic{PID: pid, RX: sum.RX + rx, TX: sum.TX + tx}
	}
	return traffic
}
