package client

import (
	"context"
	"net/http"
)

// RustDeskIdleConfig says how long RustDesk may run with no one connected
// before the agent stops it; 0 never stops it.
type RustDeskIdleConfig struct {
	IdleStopMinutes int `json:"idle_stop_minutes"`
}

// RustDeskIdleConfig asks MyPortal for its RUSTDESK_IDLE_STOP_MINUTES.
func (c *Client) RustDeskIdleConfig(ctx context.Context) (RustDeskIdleConfig, error) {
	var out RustDeskIdleConfig
	err := c.do(ctx, http.MethodGet, "/api/rmm/agent/rustdesk/idle-config", nil, &out)
	return out, err
}

// RustDeskIdleStop reports an idle RustDesk service the agent stopped, or
// failed to stop.
type RustDeskIdleStop struct {
	IdleMinutes      int    `json:"idle_minutes"`
	Stopped          bool   `json:"stopped"`
	PasswordReplaced bool   `json:"password_replaced"`
	Error            string `json:"error,omitempty"`
}

// ReportRustDeskIdleStop records the stop in MyPortal's audit log.
func (c *Client) ReportRustDeskIdleStop(ctx context.Context, report RustDeskIdleStop) error {
	return c.do(ctx, http.MethodPost, "/api/rmm/agent/rustdesk/idle-stop", report, nil)
}
