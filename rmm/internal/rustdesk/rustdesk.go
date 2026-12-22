// Package rustdesk watches the RustDesk service on the device so the agent can
// stop it once no one has been connected for a while. Technicians switch
// RustDesk on from MyPortal for a session and often leave it running; stopping
// it (and replacing its password) closes that door until the next session,
// whose activation script switches it back on.
package rustdesk

import (
	"bufio"
	"crypto/rand"
	"encoding/json"
	"errors"
	"math/big"
	"strconv"
	"strings"
	"time"
)

// RelayPort is the RustDesk relay server's (hbbr) TCP port. RustDesk only
// holds a connection to it while a session is relayed.
const RelayPort = 21117

// Probe is what one look at RustDesk on the device found.
type Probe struct {
	// Running is whether the RustDesk service is running.
	Running bool
	// CommandLines are the command lines of RustDesk's running processes.
	CommandLines []string
	// RelayConnections counts RustDesk's established connections to a relay.
	RelayConnections int
}

// Connected reports whether anyone is connected. RustDesk starts a
// connection manager (--cm, or --cm-no-ui without a desktop) for incoming
// connections and ends it when the last one closes; a relayed session also
// holds a connection to the relay.
func (p Probe) Connected() bool {
	if p.RelayConnections > 0 {
		return true
	}
	for _, line := range p.CommandLines {
		if hasConnectionManager(line) {
			return true
		}
	}
	return false
}

func hasConnectionManager(commandLine string) bool {
	for _, arg := range strings.Fields(commandLine) {
		arg = strings.Trim(arg, `"'`)
		if arg == "--cm" || strings.HasPrefix(arg, "--cm-") {
			return true
		}
	}
	return false
}

// Watch measures how long RustDesk has been running with no one connected.
type Watch struct {
	idleSince time.Time
}

// Observe records a probe taken at now and returns how long RustDesk has been
// idle: running with no one connected. It is 0 while someone is connected or
// the service is stopped.
func (w *Watch) Observe(now time.Time, p Probe) time.Duration {
	if !p.Running || p.Connected() {
		w.idleSince = time.Time{}
		return 0
	}
	if w.idleSince.IsZero() {
		w.idleSince = now
	}
	return now.Sub(w.idleSince)
}

// Reset starts the idle clock again at the next observation.
func (w *Watch) Reset() {
	w.idleSince = time.Time{}
}

// StopResult says what Stop did besides stopping the service.
type StopResult struct {
	// PasswordReplaced is whether the session password was replaced with a
	// random one no one knows before the service stopped.
	PasswordReplaced bool
}

// ErrUnsupported means this operating system has no RustDesk watch.
var ErrUnsupported = errors.New("RustDesk is not watched on this operating system")

const passwordAlphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"

// newPassword returns a random password that is used once and never stored,
// so the password the technician was given stops working.
func newPassword() (string, error) {
	var b strings.Builder
	limit := big.NewInt(int64(len(passwordAlphabet)))
	for i := 0; i < 24; i++ {
		n, err := rand.Int(rand.Reader, limit)
		if err != nil {
			return "", err
		}
		b.WriteByte(passwordAlphabet[n.Int64()])
	}
	return b.String(), nil
}

// parseWindowsProbe reads the JSON the Windows probe script prints:
// {"command_lines": [...] or "..." or null, "relay": n}.
func parseWindowsProbe(raw []byte) (Probe, error) {
	var out struct {
		CommandLines json.RawMessage `json:"command_lines"`
		Relay        int             `json:"relay"`
	}
	if err := json.Unmarshal([]byte(strings.TrimSpace(string(raw))), &out); err != nil {
		return Probe{}, err
	}
	probe := Probe{Running: true, RelayConnections: out.Relay}
	var lines []string
	if err := json.Unmarshal(out.CommandLines, &lines); err != nil {
		var line string
		if json.Unmarshal(out.CommandLines, &line) == nil && line != "" {
			lines = []string{line}
		}
	}
	probe.CommandLines = lines
	return probe, nil
}

// establishedSockets reads /proc/net/tcp or tcp6 and returns the inodes of
// established connections whose remote port is port.
func establishedSockets(content string, port int) map[string]bool {
	inodes := map[string]bool{}
	scanner := bufio.NewScanner(strings.NewReader(content))
	for scanner.Scan() {
		fields := strings.Fields(scanner.Text())
		// sl local_address rem_address st tx:rx tr:when retrnsmt uid timeout inode
		if len(fields) < 10 || fields[3] != "01" {
			continue
		}
		colon := strings.LastIndexByte(fields[2], ':')
		if colon < 0 {
			continue
		}
		remote, err := strconv.ParseUint(fields[2][colon+1:], 16, 32)
		if err != nil || int(remote) != port {
			continue
		}
		if fields[9] != "0" {
			inodes[fields[9]] = true
		}
	}
	return inodes
}

// isRustDesk reports whether a process's executable path or name is RustDesk.
func isRustDesk(path string) bool {
	path = strings.ReplaceAll(path, `\`, "/")
	base := path[strings.LastIndexByte(path, '/')+1:]
	return strings.HasPrefix(strings.ToLower(base), "rustdesk")
}

// parseLsof counts the RustDesk processes in `lsof -F pc` output (lines
// starting p<pid> then c<command>).
func parseLsof(output string) int {
	count := 0
	for _, line := range strings.Split(output, "\n") {
		if strings.HasPrefix(line, "c") && isRustDesk(strings.TrimSpace(line[1:])) {
			count++
		}
	}
	return count
}

// rustDeskCommandLines keeps the lines of `ps -o command=` output that run
// RustDesk. A RustDesk path may contain spaces (/Applications/RustDesk.app),
// so the line is matched on the app bundle or executable name.
func rustDeskCommandLines(output string) []string {
	var lines []string
	for _, line := range strings.Split(output, "\n") {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		lower := strings.ToLower(line)
		first := strings.Fields(line)[0]
		if strings.Contains(lower, "/rustdesk.app/") || isRustDesk(first) {
			lines = append(lines, line)
		}
	}
	return lines
}
