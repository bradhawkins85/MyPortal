package main

import (
	"context"
	"log"
	"time"

	"github.com/bradhawkins85/myportal-rmm/internal/client"
	"github.com/bradhawkins85/myportal-rmm/internal/rustdesk"
)

const (
	rustdeskStartDelay  = time.Minute
	rustdeskCheckEvery  = time.Minute
	rustdeskConfigEvery = 15 * time.Minute
)

// rustdeskAPI is the part of the MyPortal client the RustDesk watch uses.
type rustdeskAPI interface {
	RustDeskIdleConfig(ctx context.Context) (client.RustDeskIdleConfig, error)
	ReportRustDeskIdleStop(ctx context.Context, report client.RustDeskIdleStop) error
}

// rustdeskWatcher stops the RustDesk service once it has run for MyPortal's
// RUSTDESK_IDLE_STOP_MINUTES with no one connected, so a session a technician
// forgot to close does not leave the device open.
type rustdeskWatcher struct {
	api      rustdeskAPI
	inspect  func(context.Context) (rustdesk.Probe, error)
	stop     func(context.Context) (rustdesk.StopResult, error)
	now      func() time.Time
	watch    rustdesk.Watch
	limit    time.Duration
	configAt time.Time
	lastErr  string
}

func rustdeskIdleLoop(ctx context.Context, api *client.Client) {
	if !rustdesk.Supported {
		return
	}
	w := &rustdeskWatcher{api: api, inspect: rustdesk.Inspect, stop: rustdesk.Stop, now: time.Now}
	sleep(ctx, rustdeskStartDelay)
	for ctx.Err() == nil {
		w.tick(ctx)
		sleep(ctx, rustdeskCheckEvery)
	}
}

// refreshConfig asks MyPortal for the limit every rustdeskConfigEvery. Until
// MyPortal answers (an older MyPortal never does) the limit stays 0: off.
func (w *rustdeskWatcher) refreshConfig(ctx context.Context) {
	now := w.now()
	if !w.configAt.IsZero() && now.Sub(w.configAt) < rustdeskConfigEvery {
		return
	}
	w.configAt = now
	cfg, err := w.api.RustDeskIdleConfig(ctx)
	if err != nil {
		w.logOnce("rustdesk: could not read the idle stop setting: %v", err)
		return
	}
	w.limit = time.Duration(max(cfg.IdleStopMinutes, 0)) * time.Minute
}

func (w *rustdeskWatcher) tick(ctx context.Context) {
	w.refreshConfig(ctx)
	if w.limit <= 0 {
		w.watch.Reset()
		return
	}
	probe, err := w.inspect(ctx)
	if err != nil {
		// Unsure whether anyone is connected: never stop on a failed look.
		w.watch.Reset()
		w.logOnce("rustdesk: could not check for connections: %v", err)
		return
	}
	idle := w.watch.Observe(w.now(), probe)
	if idle < w.limit {
		return
	}
	// Start the clock again whatever happens, so a failing stop is retried
	// only after another full idle period.
	w.watch.Reset()
	result, err := w.stop(ctx)
	report := client.RustDeskIdleStop{
		IdleMinutes:      int(idle / time.Minute),
		Stopped:          err == nil,
		PasswordReplaced: result.PasswordReplaced,
	}
	if err != nil {
		report.Error = truncate(err.Error(), 500)
		log.Printf("rustdesk: stopping the idle RustDesk service failed: %v", err)
	} else {
		log.Printf("rustdesk: stopped the RustDesk service after %d minutes with no one connected", report.IdleMinutes)
	}
	if err := w.api.ReportRustDeskIdleStop(ctx, report); err != nil {
		log.Printf("rustdesk: reporting the stop failed: %v", err)
	}
}

func (w *rustdeskWatcher) logOnce(format string, err error) {
	if err.Error() != w.lastErr {
		log.Printf(format, err)
		w.lastErr = err.Error()
	}
}

func truncate(text string, limit int) string {
	if len(text) <= limit {
		return text
	}
	return text[:limit]
}
