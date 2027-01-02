//go:build !windows

package eventlog

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path"
	"regexp"
	"strings"
	"time"

	"github.com/bradhawkins85/myportal-rmm/internal/client"
)

const (
	// UnifiedLog is the name of the macOS unified log among the logs.
	UnifiedLog = "unified"

	// unifiedEvery is how often it is read: each read searches the log files
	// on disk, which is too much work for every minute.
	unifiedEvery = 10 * time.Minute
	// unifiedWindow is the most read at once, when catching up.
	unifiedWindow = time.Hour
	// unifiedSettle leaves macOS time to write entries to disk.
	unifiedSettle  = 5 * time.Second
	unifiedTimeout = 3 * time.Minute
	// maxUnifiedEntries caps the different faults one read sends.
	maxUnifiedEntries = 500

	// unifiedFaults matches the most severe of the log's levels. The next one
	// down, error, is written thousands of times an hour by a healthy Mac.
	unifiedFaults = "messageType == fault"
	unifiedTime   = "2006-01-02 15:04:05.999999-0700"
)

// unifiedCommand is macOS's own tool; other systems do not have it.
var unifiedCommand = "/usr/bin/log"

// changingPart matches the process IDs, addresses and UUIDs that differ
// between otherwise equal messages.
var changingPart = regexp.MustCompile(`[0-9A-Fa-fx-]*\d[0-9A-Fa-fx-]*`)

type unifiedEntry struct {
	Timestamp string `json:"timestamp"`
	Message   string `json:"eventMessage"`
	Process   string `json:"processImagePath"`
}

// syncUnified sends new faults from the macOS unified log. A log never
// collected before starts from now.
func (c *FileCollector) syncUnified(ctx context.Context, maxBatch int, lookback time.Duration) error {
	if _, err := os.Stat(unifiedCommand); err != nil {
		return nil
	}
	if lookback <= 0 {
		lookback = 24 * time.Hour
	}
	// Whole seconds, so reads neither overlap nor leave a gap.
	end := c.now().Add(-unifiedSettle).Truncate(time.Second)
	start := time.Unix(c.state.UnifiedThrough, 0)
	if c.state.UnifiedThrough == 0 || start.After(end) {
		// The first time, or the clock was set back.
		if c.state.UnifiedRecord == 0 {
			c.state.UnifiedRecord = c.firstRecord()
		}
		c.state.UnifiedThrough = end.Unix()
		return c.save()
	}
	if end.Sub(start) < unifiedEvery || c.now().Before(c.unifiedRetry) {
		return nil
	}
	if oldest := end.Add(-lookback); start.Before(oldest) {
		start = oldest
		// Entries get other record IDs than in an earlier try from another start.
		c.state.UnifiedThrough = start.Unix()
		c.state.UnifiedRecord += maxUnifiedEntries
		if err := c.save(); err != nil {
			return err
		}
	}
	if limit := start.Add(unifiedWindow); end.After(limit) {
		end = limit
	}
	var entries []client.EventLogEntry
	if Keep(levelError, c.MaxLevel) {
		var err error
		if entries, err = c.readUnified(ctx, start, end); err != nil {
			c.unifiedRetry = c.now().Add(unifiedEvery)
			return err
		}
	}
	for first := 0; first < len(entries); first += maxBatch {
		if err := c.Send(ctx, entries[first:min(first+maxBatch, len(entries))]); err != nil {
			return err
		}
	}
	c.state.UnifiedThrough = end.Unix()
	c.state.UnifiedRecord += uint64(len(entries))
	return c.save()
}

// readUnified reads the faults from start up to end, oldest first. Of faults
// that differ only in numbers it keeps the first: a faulty program can write
// the same one hundreds of times a minute.
func (c *FileCollector) readUnified(ctx context.Context, start, end time.Time) ([]client.EventLogEntry, error) {
	ctx, cancel := context.WithTimeout(ctx, unifiedTimeout)
	defer cancel()
	const argument = "2006-01-02 15:04:05-0700"
	cmd := exec.CommandContext(ctx, unifiedCommand, "show", "--style", "ndjson", "--predicate", unifiedFaults,
		"--start", start.UTC().Format(argument), "--end", end.Add(time.Second).UTC().Format(argument))
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	hostname, _ := os.Hostname()
	seen := map[string]bool{}
	var entries []client.EventLogEntry
	reader := bufio.NewReader(stdout)
	var readErr error
	for readErr == nil {
		var line []byte
		line, readErr = reader.ReadBytes('\n')
		var raw unifiedEntry
		// Besides entries the output has notes and a closing summary.
		if json.Unmarshal(line, &raw) != nil || raw.Message == "" || len(entries) >= maxUnifiedEntries {
			continue
		}
		created, err := time.Parse(unifiedTime, raw.Timestamp)
		if err != nil || created.Before(start) || !created.Before(end) {
			continue
		}
		program := path.Base(raw.Process)
		message := truncate(strings.TrimSpace(cleanLine([]byte(raw.Message))), maxMessageRunes)
		kind := program + "\n" + changingPart.ReplaceAllString(message, "#")
		if message == "" || seen[kind] {
			continue
		}
		seen[kind] = true
		entries = append(entries, client.EventLogEntry{
			LogName:     UnifiedLog,
			RecordID:    c.state.UnifiedRecord + uint64(len(entries)) + 1,
			Level:       levelError,
			Provider:    truncate(program, maxNameRunes),
			Computer:    truncate(hostname, maxNameRunes),
			Message:     message,
			TimeCreated: created.UTC(),
		})
	}
	if readErr != io.EOF {
		cancel()
	}
	if err := cmd.Wait(); err != nil {
		return nil, fmt.Errorf("log show: %w: %s", err, truncate(strings.TrimSpace(stderr.String()), 300))
	}
	return entries, nil
}
