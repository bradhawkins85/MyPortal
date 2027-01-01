//go:build !windows

package eventlog

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"time"

	"github.com/bradhawkins85/myportal-rmm/internal/client"
)

// systemLogs are where a syslog service writes what is in the journal too.
// While one of them is in use the journal is left alone, so no line is stored
// twice.
var systemLogs = []string{"/var/log/syslog", "/var/log/messages"}

const systemLogInUse = 7 * 24 * time.Hour

func (c *FileCollector) syslogInUse() bool {
	for _, path := range systemLogs {
		info, err := os.Stat(path)
		if err == nil && info.Mode().IsRegular() && info.Size() > 0 && c.now().Sub(info.ModTime()) < systemLogInUse {
			return true
		}
	}
	return false
}

// syncJournal sends new system journal entries. Devices without a journal, and
// ones that write syslog files, are skipped.
func (c *FileCollector) syncJournal(ctx context.Context, maxBatch int) error {
	command, err := exec.LookPath("journalctl")
	if err != nil || c.syslogInUse() {
		return nil
	}
	if c.state.JournalCursor == "" {
		// Start from the newest entry.
		_, cursor, _, err := c.readJournal(ctx, 1, command, "-n", "1")
		if err != nil || cursor == "" {
			return err
		}
		c.state.JournalCursor, c.state.JournalRecord = cursor, c.firstRecord()
		return c.save()
	}
	for i := 0; i < batchesPerCycle && ctx.Err() == nil; i++ {
		entries, cursor, count, err := c.readJournal(ctx, maxBatch, command, "--after-cursor="+c.state.JournalCursor)
		if err != nil {
			if ctx.Err() == nil {
				// The journal no longer knows the place: start again from its end.
				c.state.JournalCursor = ""
				err = errors.Join(err, c.save())
			}
			return err
		}
		if count == 0 {
			return nil
		}
		if len(entries) > 0 {
			if err := c.Send(ctx, entries); err != nil {
				return err
			}
		}
		c.state.JournalCursor = cursor
		c.state.JournalRecord += uint64(count)
		if err := c.save(); err != nil {
			return err
		}
		if count < maxBatch {
			return nil
		}
	}
	return nil
}

// readJournal reads up to max entries, the last one's cursor and how many were read.
func (c *FileCollector) readJournal(ctx context.Context, max int, command string, args ...string) (entries []client.EventLogEntry, cursor string, count int, err error) {
	ctx, cancel := context.WithTimeout(ctx, 2*time.Minute)
	defer cancel()
	cmd := exec.CommandContext(ctx, command, append([]string{"--no-pager", "--quiet", "--all", "--output=json"}, args...)...)
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return nil, "", 0, err
	}
	if err := cmd.Start(); err != nil {
		return nil, "", 0, err
	}
	decoder := json.NewDecoder(stdout)
	var readErr error
	for count < max {
		var fields map[string]json.RawMessage
		if readErr = decoder.Decode(&fields); readErr != nil {
			break
		}
		count++
		cursor = journalText(fields["__CURSOR"])
		entry := journalEntry(fields, c.now())
		entry.RecordID = c.state.JournalRecord + uint64(count)
		if entry.Message != "" && Keep(entry.Level, c.MaxLevel) {
			entries = append(entries, entry)
		}
	}
	// Enough read: journalctl may have more to say.
	stopped := count >= max
	if stopped || !errors.Is(readErr, io.EOF) {
		cancel()
	}
	waitErr := cmd.Wait()
	if stopped || (count > 0 && cursor != "") {
		return entries, cursor, count, nil
	}
	if waitErr != nil {
		return nil, "", 0, fmt.Errorf("journalctl: %w: %s", waitErr, truncate(strings.TrimSpace(stderr.String()), 300))
	}
	if readErr != nil && !errors.Is(readErr, io.EOF) {
		return nil, "", 0, fmt.Errorf("journalctl: %w", readErr)
	}
	return entries, cursor, count, nil
}

// journalText reads a field: text, or a list of bytes when it is not plain
// text, or a list of either when the entry has the field more than once.
func journalText(raw json.RawMessage) string {
	var text string
	if json.Unmarshal(raw, &text) == nil {
		return text
	}
	var numbers []int
	if json.Unmarshal(raw, &numbers) == nil {
		data := make([]byte, len(numbers))
		for i, number := range numbers {
			data[i] = byte(number)
		}
		return string(data)
	}
	var values []json.RawMessage
	if json.Unmarshal(raw, &values) == nil && len(values) > 0 {
		return journalText(values[0])
	}
	return ""
}

func journalEntry(fields map[string]json.RawMessage, now time.Time) client.EventLogEntry {
	created := now
	if micros, err := strconv.ParseInt(journalText(fields["__REALTIME_TIMESTAMP"]), 10, 64); err == nil && micros > 0 {
		created = time.UnixMicro(micros)
	}
	program := journalText(fields["SYSLOG_IDENTIFIER"])
	if program == "" {
		program = journalText(fields["_COMM"])
	}
	return client.EventLogEntry{
		LogName:     JournalLog,
		Level:       journalLevel(journalText(fields["PRIORITY"])),
		Provider:    truncate(cleanLine([]byte(program)), maxNameRunes),
		Computer:    truncate(cleanLine([]byte(journalText(fields["_HOSTNAME"]))), maxNameRunes),
		Message:     truncate(strings.TrimSpace(cleanLine([]byte(journalText(fields["MESSAGE"])))), maxMessageRunes),
		TimeCreated: created.UTC(),
	}
}

// journalLevel turns a syslog priority into a level: 0 to 2 (emergency, alert,
// critical) are critical, 5 and 6 (notice, info) information.
func journalLevel(priority string) int {
	switch priority {
	case "0", "1", "2":
		return levelCritical
	case "3":
		return levelError
	case "4":
		return levelWarning
	case "7":
		return levelVerbose
	}
	return levelInformation
}
