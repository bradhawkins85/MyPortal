//go:build windows

package eventlog

import "path/filepath"

// NewSyncer returns the Windows event log collector, keeping its place in dir.
func NewSyncer(dir string, send SendFunc) Syncer {
	return &Collector{Source: NewSource(), Send: send, Path: filepath.Join(dir, "eventlog-cursors.json")}
}
