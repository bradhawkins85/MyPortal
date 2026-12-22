package main

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/bradhawkins85/myportal-rmm/internal/client"
	"github.com/bradhawkins85/myportal-rmm/internal/rustdesk"
)

type fakeRustDeskAPI struct {
	minutes   int
	configErr error
	reports   []client.RustDeskIdleStop
	asked     int
}

func (f *fakeRustDeskAPI) RustDeskIdleConfig(context.Context) (client.RustDeskIdleConfig, error) {
	f.asked++
	return client.RustDeskIdleConfig{IdleStopMinutes: f.minutes}, f.configErr
}

func (f *fakeRustDeskAPI) ReportRustDeskIdleStop(_ context.Context, report client.RustDeskIdleStop) error {
	f.reports = append(f.reports, report)
	return nil
}

func newTestWatcher(api *fakeRustDeskAPI, probe *rustdesk.Probe, stopErr error, stops *int) (*rustdeskWatcher, *time.Time) {
	clock := time.Date(2026, 12, 22, 9, 0, 0, 0, time.UTC)
	w := &rustdeskWatcher{
		api:     api,
		inspect: func(context.Context) (rustdesk.Probe, error) { return *probe, nil },
		stop: func(context.Context) (rustdesk.StopResult, error) {
			*stops++
			return rustdesk.StopResult{PasswordReplaced: stopErr == nil}, stopErr
		},
		now: func() time.Time { return clock },
	}
	return w, &clock
}

func TestRustDeskWatcherStopsAfterTheIdleLimit(t *testing.T) {
	api := &fakeRustDeskAPI{minutes: 60}
	probe := rustdesk.Probe{Running: true}
	stops := 0
	w, clock := newTestWatcher(api, &probe, nil, &stops)
	ctx := context.Background()

	for minute := 0; minute < 60; minute++ {
		w.tick(ctx)
		*clock = clock.Add(time.Minute)
	}
	if stops != 0 {
		t.Fatalf("stopped after %d idle minutes", 59)
	}
	w.tick(ctx)
	if stops != 1 || len(api.reports) != 1 {
		t.Fatalf("stops = %d, reports = %d; want 1 each", stops, len(api.reports))
	}
	got := api.reports[0]
	if !got.Stopped || !got.PasswordReplaced || got.IdleMinutes != 60 || got.Error != "" {
		t.Fatalf("report = %+v", got)
	}
	if api.asked != 5 {
		t.Fatalf("asked for the setting %d times in an hour, want every 15 minutes (5)", api.asked)
	}
}

func TestRustDeskWatcherLeavesAConnectedSessionRunning(t *testing.T) {
	api := &fakeRustDeskAPI{minutes: 60}
	probe := rustdesk.Probe{Running: true, CommandLines: []string{"rustdesk --cm"}}
	stops := 0
	w, clock := newTestWatcher(api, &probe, nil, &stops)
	for minute := 0; minute < 180; minute++ {
		w.tick(context.Background())
		*clock = clock.Add(time.Minute)
	}
	if stops != 0 {
		t.Fatalf("stopped a session someone was connected to")
	}
}

func TestRustDeskWatcherOffWithoutASetting(t *testing.T) {
	for _, api := range []*fakeRustDeskAPI{{minutes: 0}, {minutes: 60, configErr: errors.New("HTTP 404")}} {
		probe := rustdesk.Probe{Running: true}
		stops := 0
		w, clock := newTestWatcher(api, &probe, nil, &stops)
		for minute := 0; minute < 180; minute++ {
			w.tick(context.Background())
			*clock = clock.Add(time.Minute)
		}
		if stops != 0 {
			t.Fatalf("stopped RustDesk with idle stop off (%+v)", api)
		}
	}
}

func TestRustDeskWatcherReportsAFailedStopAndWaitsAnotherPeriod(t *testing.T) {
	api := &fakeRustDeskAPI{minutes: 30}
	probe := rustdesk.Probe{Running: true}
	stops := 0
	w, clock := newTestWatcher(api, &probe, errors.New("access denied"), &stops)
	for minute := 0; minute <= 45; minute++ {
		w.tick(context.Background())
		*clock = clock.Add(time.Minute)
	}
	if stops != 1 || len(api.reports) != 1 {
		t.Fatalf("stops = %d, reports = %d; want 1 each", stops, len(api.reports))
	}
	if got := api.reports[0]; got.Stopped || got.Error != "access denied" {
		t.Fatalf("report = %+v", got)
	}
}
