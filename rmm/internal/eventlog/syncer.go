package eventlog

import (
	"context"
	"time"

	"github.com/bradhawkins85/myportal-rmm/internal/client"
)

// SendFunc sends a batch of entries to MyPortal.
type SendFunc func(ctx context.Context, entries []client.EventLogEntry) error

// Syncer sends what is new in the logs MyPortal asks for: event logs on
// Windows, and log files and the system journal elsewhere. NewSyncer makes the
// one for this platform.
type Syncer interface {
	// Reload reads the saved place in each log again, which another
	// collection may have moved, and sets the least severe level to send.
	Reload(maxLevel int)
	// SyncLog sends everything new in one log. ErrNoLog means the device
	// does not have it.
	SyncLog(ctx context.Context, log string, maxBatch int, lookback time.Duration) error
}

// Reload implements Syncer.
func (c *Collector) Reload(maxLevel int) {
	c.Cursors = LoadCursors(c.Path)
	c.MaxLevel = maxLevel
}
