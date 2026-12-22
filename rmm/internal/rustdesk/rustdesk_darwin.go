//go:build darwin

package rustdesk

import (
	"context"
	"errors"
	"os"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// Supported is whether this operating system has a RustDesk watch.
const Supported = true

const (
	macApp         = "/Applications/RustDesk.app/Contents/MacOS/RustDesk"
	macDaemonLabel = "com.carriez.RustDesk_service"
	macAgentLabel  = "com.carriez.RustDesk_server"
)

// Inspect looks at RustDesk's launch daemon, processes and relay connections.
func Inspect(ctx context.Context) (Probe, error) {
	out, err := run(ctx, 15*time.Second, nil, "launchctl", "print", "system/"+macDaemonLabel)
	if err != nil || !strings.Contains(string(out), "state = running") {
		return Probe{}, nil
	}
	probe := Probe{Running: true}
	ps, err := run(ctx, 15*time.Second, nil, "ps", "-axww", "-o", "command=")
	if err != nil {
		return Probe{}, err
	}
	probe.CommandLines = rustDeskCommandLines(string(ps))
	// lsof exits 1 when nothing matches.
	lsof, _ := run(ctx, 15*time.Second, nil, "lsof", "-nP", "-iTCP:"+strconv.Itoa(RelayPort), "-sTCP:ESTABLISHED", "-F", "pc")
	probe.RelayConnections = parseLsof(string(lsof))
	return probe, nil
}

// Stop replaces the session password, then unloads RustDesk's launch daemon
// and the signed-in user's launch agent and disables both, so they do not
// start again at boot or sign-in. The next session's activation script
// enables and starts them again.
func Stop(ctx context.Context) (StopResult, error) {
	var result StopResult
	if _, err := os.Stat(macApp); err == nil {
		if password, err := newPassword(); err == nil {
			if _, err := run(ctx, 20*time.Second, nil, macApp, "--password", password); err == nil {
				result.PasswordReplaced = true
			}
		}
	}
	var errs []error
	if _, err := run(ctx, 15*time.Second, nil, "launchctl", "disable", "system/"+macDaemonLabel); err != nil {
		errs = append(errs, err)
	}
	if _, err := run(ctx, 30*time.Second, nil, "launchctl", "bootout", "system/"+macDaemonLabel); err != nil {
		errs = append(errs, err)
	}
	if info, err := os.Stat("/dev/console"); err == nil {
		if stat, ok := info.Sys().(*syscall.Stat_t); ok && stat.Uid != 0 {
			domain := "gui/" + strconv.FormatUint(uint64(stat.Uid), 10) + "/" + macAgentLabel
			_, _ = run(ctx, 15*time.Second, nil, "launchctl", "disable", domain)
			_, _ = run(ctx, 30*time.Second, nil, "launchctl", "bootout", domain)
		}
	}
	return result, errors.Join(errs...)
}
