//go:build !windows

package eventlog

import "path/filepath"

// NewSyncer returns the log file and journal collector, keeping its place in dir.
func NewSyncer(dir string, send SendFunc) Syncer {
	return &FileCollector{Send: send, Path: filepath.Join(dir, "logfile-cursors.json")}
}
