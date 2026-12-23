package main

import (
	"time"

	"github.com/bradhawkins85/myportal-tray/internal/api"
	"github.com/bradhawkins85/myportal-tray/internal/logger"
)

const (
	// defenderStartupGrace is how long after the service starts a protection
	// that reads as off may still be Defender starting up.
	defenderStartupGrace = 10 * time.Minute
	defenderStartupPoll  = time.Minute
)

// waitForDefenderStartup blocks until every protection is on or deadline
// passes. After a reboot this service can start before Defender, which then
// reports its protections as off and would raise false alerts. Protection that
// is still off at the deadline is genuine and must be reported. It returns
// false only when the service is stopping.
func waitForDefenderStartup(stop <-chan struct{}, deadline time.Time, collect func() (api.DefenderStatus, error)) bool {
	for time.Now().Before(deadline) {
		status, err := collect()
		if err == nil && status.AntivirusEnabled && status.RealtimeProtectionEnabled && status.TamperProtectionEnabled {
			return true
		}
		if err != nil {
			logger.Debug("Defender is not ready: %v", err)
		} else {
			logger.Debug("Defender protection is not fully on yet; checking again before reporting")
		}
		timer := time.NewTimer(min(defenderStartupPoll, time.Until(deadline)))
		select {
		case <-stop:
			timer.Stop()
			return false
		case <-timer.C:
		}
	}
	return true
}
