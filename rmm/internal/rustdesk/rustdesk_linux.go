//go:build linux

package rustdesk

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

// Supported is whether this operating system has a RustDesk watch.
const Supported = true

const linuxUnit = "rustdesk"

// Inspect looks at the RustDesk systemd unit, RustDesk's processes and their
// connections to a relay.
func Inspect(ctx context.Context) (Probe, error) {
	if _, err := exec.LookPath("systemctl"); err != nil {
		return Probe{}, nil
	}
	out, _ := run(ctx, 15*time.Second, nil, "systemctl", "is-active", linuxUnit)
	if strings.TrimSpace(string(out)) != "active" {
		return Probe{}, nil
	}
	probe := Probe{Running: true}
	relay := map[string]bool{}
	for _, name := range []string{"/proc/net/tcp", "/proc/net/tcp6"} {
		if data, err := os.ReadFile(name); err == nil {
			for inode := range establishedSockets(string(data), RelayPort) {
				relay[inode] = true
			}
		}
	}
	pids, err := filepath.Glob("/proc/[0-9]*")
	if err != nil {
		return Probe{}, err
	}
	for _, dir := range pids {
		raw, err := os.ReadFile(filepath.Join(dir, "cmdline"))
		if err != nil || len(raw) == 0 {
			continue
		}
		args := strings.Split(strings.TrimRight(string(raw), "\x00"), "\x00")
		exe, _ := os.Readlink(filepath.Join(dir, "exe"))
		if !isRustDesk(args[0]) && !isRustDesk(exe) {
			continue
		}
		probe.CommandLines = append(probe.CommandLines, strings.Join(args, " "))
		if len(relay) == 0 {
			continue
		}
		fds, _ := os.ReadDir(filepath.Join(dir, "fd"))
		for _, fd := range fds {
			link, err := os.Readlink(filepath.Join(dir, "fd", fd.Name()))
			if err == nil && strings.HasPrefix(link, "socket:[") && relay[strings.TrimSuffix(link[len("socket:["):], "]")] {
				probe.RelayConnections++
			}
		}
	}
	return probe, nil
}

// Stop replaces the session password, then stops the RustDesk unit and
// disables it so it does not start again at boot. The next session's
// activation script runs `systemctl enable --now rustdesk`.
func Stop(ctx context.Context) (StopResult, error) {
	var result StopResult
	if exe, err := exec.LookPath("rustdesk"); err == nil {
		if password, err := newPassword(); err == nil {
			if _, err := run(ctx, 20*time.Second, nil, exe, "--password", password); err == nil {
				result.PasswordReplaced = true
			}
		}
	}
	_, stopErr := run(ctx, 60*time.Second, nil, "systemctl", "stop", linuxUnit)
	_, disableErr := run(ctx, 30*time.Second, nil, "systemctl", "disable", linuxUnit)
	return result, errors.Join(stopErr, disableErr)
}
