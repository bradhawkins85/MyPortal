//go:build !windows

package eventlog

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"syscall"
	"time"

	"github.com/bradhawkins85/myportal-rmm/internal/client"
)

const (
	// JournalLog is the name of the Linux system journal among the logs.
	JournalLog = "journal"

	maxLineBytes  = 64 << 10
	maxBatchBytes = 2 << 20
	// maxFilesPerPattern caps the files one "*" pattern collects.
	maxFilesPerPattern = 50
	// maxNewFileBytes is the largest file read from its start when it
	// appears in a folder already collected.
	maxNewFileBytes = 64 << 20
	maxSavedFiles   = 500
)

// rotatedName matches names log rotation gives old files, which a "*" pattern
// leaves out: their lines were sent before they were renamed.
var rotatedName = regexp.MustCompile(`(?i)(\.\d+|\.old|\.gz|\.bz2|\.xz|\.zst|\.zip|-\d{8}(-\d+)?)$`)

// refusedFolders are kernel interfaces, not logs.
var refusedFolders = []string{"/proc/", "/sys/", "/dev/"}

// filePlace is how far into a file the agent has sent.
type filePlace struct {
	Inode  uint64 `json:"inode"`
	Offset int64  `json:"offset"`
	// Record is the last record ID used. IDs count up from the clock, so an
	// agent that loses its state never reuses one.
	Record uint64 `json:"record"`
}

type fileState struct {
	Files map[string]*filePlace `json:"files"`
	// Started holds the logs collected before: a file that appears in one
	// later is new, so it is read from its start.
	Started       map[string]bool `json:"started"`
	JournalCursor string          `json:"journal_cursor,omitempty"`
	JournalRecord uint64          `json:"journal_record,omitempty"`
	// UnifiedThrough is the Unix time the macOS unified log was read up to.
	UnifiedThrough int64  `json:"unified_through,omitempty"`
	UnifiedRecord  uint64 `json:"unified_record,omitempty"`
}

// FileCollector sends new lines from log files and new entries from the
// system journal or macOS unified log. A log never collected before starts from its end.
type FileCollector struct {
	Send     SendFunc
	Path     string
	Now      func() time.Time
	MaxLevel int

	state fileState
	// unifiedRetry holds the unified log back after a failed read.
	unifiedRetry time.Time
}

// Reload implements Syncer.
func (c *FileCollector) Reload(maxLevel int) {
	c.MaxLevel = maxLevel
	c.state = fileState{}
	if data, err := os.ReadFile(c.Path); err == nil {
		if json.Unmarshal(data, &c.state) != nil {
			c.state = fileState{}
		}
	}
	if c.state.Files == nil {
		c.state.Files = map[string]*filePlace{}
	}
	for path, place := range c.state.Files {
		if place == nil || place.Offset < 0 {
			delete(c.state.Files, path)
		}
	}
	if c.state.Started == nil {
		c.state.Started = map[string]bool{}
	}
}

func (c *FileCollector) save() error {
	if len(c.state.Files) > maxSavedFiles {
		for path := range c.state.Files {
			if _, err := os.Stat(path); errors.Is(err, fs.ErrNotExist) {
				delete(c.state.Files, path)
			}
		}
	}
	data, err := json.Marshal(c.state)
	if err != nil {
		return err
	}
	tmp := c.Path + ".tmp"
	if err := os.WriteFile(tmp, data, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, c.Path)
}

func (c *FileCollector) now() time.Time {
	if c.Now != nil {
		return c.Now()
	}
	return time.Now()
}

func (c *FileCollector) firstRecord() uint64 { return uint64(c.now().UnixMilli()) * 1000 }

// SyncLog implements Syncer for a file path, a path with "*" in its file name,
// the journal or the unified log. Logs the device does not have are skipped without an error.
func (c *FileCollector) SyncLog(ctx context.Context, log string, maxBatch int, lookback time.Duration) error {
	if maxBatch <= 0 {
		maxBatch = 500
	}
	if log == JournalLog {
		return c.syncJournal(ctx, maxBatch)
	}
	if log == UnifiedLog {
		return c.syncUnified(ctx, maxBatch, lookback)
	}
	if !filepath.IsAbs(log) {
		return nil
	}
	var failures []error
	for _, path := range expand(log) {
		if err := c.syncFile(ctx, path, c.state.Started[log], maxBatch); err != nil && !errors.Is(err, fs.ErrNotExist) && !errors.Is(err, syscall.ENOTDIR) {
			failures = append(failures, fmt.Errorf("%s: %w", path, err))
			if errors.Is(err, client.ErrUnavailable) {
				break
			}
		}
	}
	if !c.state.Started[log] && len(failures) == 0 {
		c.state.Started[log] = true
		if err := c.save(); err != nil {
			failures = append(failures, err)
		}
	}
	return errors.Join(failures...)
}

// expand lists the files a log name stands for.
func expand(log string) []string {
	folder, name := filepath.Split(log)
	if !strings.Contains(name, "*") {
		return []string{log}
	}
	listed, err := os.ReadDir(folder)
	if err != nil {
		return nil
	}
	var paths []string
	for _, entry := range listed {
		path := filepath.Join(folder, entry.Name())
		if matched, _ := filepath.Match(name, entry.Name()); !matched || rotatedName.MatchString(entry.Name()) || len(path) > maxNameRunes {
			continue
		}
		if info, err := os.Stat(path); err == nil && info.Mode().IsRegular() {
			paths = append(paths, path)
		}
	}
	sort.Strings(paths)
	if len(paths) > maxFilesPerPattern {
		paths = paths[:maxFilesPerPattern]
	}
	return paths
}

func inode(info os.FileInfo) uint64 {
	if stat, ok := info.Sys().(*syscall.Stat_t); ok {
		return uint64(stat.Ino)
	}
	return 0
}

// openLog opens a regular file, following links but never into /proc, /sys or
// /dev. Anything else there counts as a log the device does not have.
func openLog(path string) (*os.File, os.FileInfo, error) {
	real, err := filepath.EvalSymlinks(path)
	if err != nil {
		return nil, nil, err
	}
	for _, folder := range refusedFolders {
		if strings.HasPrefix(real, folder) {
			return nil, nil, fs.ErrNotExist
		}
	}
	// O_NONBLOCK: opening a named pipe would otherwise wait for its writer.
	file, err := os.OpenFile(real, os.O_RDONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, nil, err
	}
	info, err := file.Stat()
	if err == nil && !info.Mode().IsRegular() {
		err = fs.ErrNotExist
	}
	if err != nil {
		file.Close()
		return nil, nil, err
	}
	return file, info, nil
}

// syncFile sends a file's new lines. started says its log was collected before.
func (c *FileCollector) syncFile(ctx context.Context, path string, started bool, maxBatch int) error {
	file, info, err := openLog(path)
	if err != nil {
		return err
	}
	defer file.Close()
	place := c.state.Files[path]
	if place == nil {
		place = &filePlace{Inode: inode(info), Offset: info.Size(), Record: c.firstRecord()}
		if started && info.Size() <= maxNewFileBytes {
			place.Offset = 0
		}
		c.state.Files[path] = place
		if err := c.save(); err != nil {
			return err
		}
	}
	batches := batchesPerCycle
	if place.Inode != inode(info) {
		// Rotated: first the end of the old file, where it still is.
		if old := findRotated(path, place.Inode); old != nil {
			done, err := c.sendLines(ctx, path, old, place, maxBatch, &batches, true)
			old.Close()
			if err != nil || !done {
				return err
			}
		}
		place.Inode, place.Offset = inode(info), 0
	} else if info.Size() < place.Offset {
		place.Offset = 0 // emptied in place
	}
	_, err = c.sendLines(ctx, path, file, place, maxBatch, &batches, false)
	return err
}

// findRotated opens the file that was path, now renamed beside it.
func findRotated(path string, id uint64) *os.File {
	folder, name := filepath.Split(path)
	listed, err := os.ReadDir(folder)
	if err != nil {
		return nil
	}
	stem := strings.TrimSuffix(name, filepath.Ext(name))
	for _, entry := range listed {
		if entry.Name() == name || !strings.HasPrefix(entry.Name(), stem) {
			continue
		}
		info, err := entry.Info()
		if err != nil || !info.Mode().IsRegular() || inode(info) != id {
			continue
		}
		if file, _, err := openLog(filepath.Join(folder, entry.Name())); err == nil {
			return file
		}
	}
	return nil
}

// sendLines sends a file's lines after place, a batch at a time. done is false
// when there are more than this cycle's batches. last takes an unfinished last
// line too, from a file nothing writes to any more.
func (c *FileCollector) sendLines(ctx context.Context, path string, file *os.File, place *filePlace, maxBatch int, batches *int, last bool) (done bool, err error) {
	for ; *batches > 0 && ctx.Err() == nil; *batches-- {
		lines, size, err := readLines(file, place.Offset, maxBatch, last)
		if err != nil {
			return false, err
		}
		if size == 0 {
			return true, nil
		}
		if entries := c.entries(path, lines, place.Record); len(entries) > 0 {
			if err := c.Send(ctx, entries); err != nil {
				return false, err
			}
		}
		place.Offset += size
		place.Record += uint64(len(lines))
		if err := c.save(); err != nil {
			return false, err
		}
	}
	return false, ctx.Err()
}

// readLines reads up to max whole lines from offset, and how many bytes they
// take. The rest of a line over maxLineBytes is left out.
func readLines(file io.ReaderAt, offset int64, max int, last bool) (lines []string, size int64, err error) {
	reader := bufio.NewReaderSize(io.NewSectionReader(file, offset, 1<<62), maxLineBytes)
	for len(lines) < max && size < maxBatchBytes {
		data, err := reader.ReadSlice('\n')
		text := ""
		if err == nil || err == bufio.ErrBufferFull || last {
			text = cleanLine(data)
		}
		used := int64(len(data))
		long := err == bufio.ErrBufferFull
		for err == bufio.ErrBufferFull {
			data, err = reader.ReadSlice('\n')
			used += int64(len(data))
		}
		if err != nil && err != io.EOF {
			return nil, 0, err
		}
		if err == io.EOF && (used == 0 || (!last && !long)) {
			break // the end, or a line still being written
		}
		lines = append(lines, text)
		size += used
		if err == io.EOF {
			break
		}
	}
	return lines, size, nil
}

// entries turns lines into what MyPortal stores. Each line has its own record
// ID, so sending a batch again is harmless. Indented lines, such as a stack
// trace, join the line before them.
func (c *FileCollector) entries(path string, lines []string, record uint64) []client.EventLogEntry {
	now := c.now()
	hostname, _ := os.Hostname()
	program := strings.TrimSuffix(filepath.Base(path), filepath.Ext(path))
	var entries []client.EventLogEntry
	for i, text := range lines {
		if strings.TrimSpace(text) == "" {
			continue
		}
		if count := len(entries); count > 0 && (text[0] == ' ' || text[0] == '\t') {
			entries[count-1].Message += "\n" + text
			continue
		}
		line := parseLine(text, now)
		if line.program == "" {
			line.program = program
		}
		if line.host == "" {
			line.host = hostname
		}
		entries = append(entries, client.EventLogEntry{
			LogName:     path,
			RecordID:    record + uint64(i) + 1,
			Level:       line.level,
			Provider:    truncate(line.program, maxNameRunes),
			Computer:    truncate(line.host, maxNameRunes),
			Message:     line.message,
			TimeCreated: line.created.UTC(),
		})
	}
	kept := entries[:0]
	for _, entry := range entries {
		if Keep(entry.Level, c.MaxLevel) {
			entry.Message = truncate(entry.Message, maxMessageRunes)
			kept = append(kept, entry)
		}
	}
	return kept
}
