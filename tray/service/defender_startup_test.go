package main

import (
	"errors"
	"testing"
	"testing/synctest"
	"time"

	"github.com/bradhawkins85/myportal-tray/internal/api"
)

var protectedStatus = api.DefenderStatus{
	AntivirusEnabled: true, RealtimeProtectionEnabled: true, TamperProtectionEnabled: true,
}

func TestDefenderStartupWaitsForProtectionToComeUp(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		start, checks := time.Now(), 0
		collect := func() (api.DefenderStatus, error) {
			checks++
			switch checks {
			case 1:
				return api.DefenderStatus{}, errors.New("Defender service is not running")
			case 2:
				return api.DefenderStatus{}, nil
			case 3:
				return api.DefenderStatus{AntivirusEnabled: true, RealtimeProtectionEnabled: true}, nil
			}
			return protectedStatus, nil
		}
		if !waitForDefenderStartup(nil, start.Add(defenderStartupGrace), collect) {
			t.Fatal("wait reported that the service was stopping")
		}
		if checks != 4 || time.Since(start) != 3*defenderStartupPoll {
			t.Fatalf("checks = %d after %s", checks, time.Since(start))
		}
	})
}

func TestDefenderStartupStillReportsProtectionThatStaysOff(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		start := time.Now()
		collect := func() (api.DefenderStatus, error) { return api.DefenderStatus{}, nil }
		if !waitForDefenderStartup(nil, start.Add(defenderStartupGrace), collect) {
			t.Fatal("wait suppressed the report")
		}
		if waited := time.Since(start); waited != defenderStartupGrace {
			t.Fatalf("waited %s, want %s", waited, defenderStartupGrace)
		}
	})
}

func TestDefenderStartupDoesNotDelayReportsAfterTheGracePeriod(t *testing.T) {
	collect := func() (api.DefenderStatus, error) {
		t.Fatal("routine report ran a startup check")
		return api.DefenderStatus{}, nil
	}
	if !waitForDefenderStartup(nil, time.Now().Add(-time.Second), collect) {
		t.Fatal("routine report was suppressed")
	}
}

func TestDefenderStartupWaitEndsWhenTheServiceStops(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		start, stop := time.Now(), make(chan struct{})
		go func() {
			time.Sleep(5 * time.Second)
			close(stop)
		}()
		collect := func() (api.DefenderStatus, error) { return api.DefenderStatus{}, nil }
		if waitForDefenderStartup(stop, start.Add(defenderStartupGrace), collect) {
			t.Fatal("reported status while stopping")
		}
		if waited := time.Since(start); waited != 5*time.Second {
			t.Fatalf("stopped after %s", waited)
		}
	})
}
