//go:build !windows

package eventlog

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/bradhawkins85/myportal-rmm/internal/client"
)

type device struct {
	t     *testing.T
	dir   string
	state string
	sent  []client.EventLogEntry
	fail  error
	level int
	clock time.Time
}

func newDevice(t *testing.T) *device {
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	return &device{t: t, dir: dir, state: filepath.Join(t.TempDir(), "logfile-cursors.json"), clock: time.Now()}
}

func (d *device) path(name string) string { return filepath.Join(d.dir, name) }

func (d *device) append(name, text string) {
	d.t.Helper()
	file, err := os.OpenFile(d.path(name), os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o600)
	if err != nil {
		d.t.Fatal(err)
	}
	defer file.Close()
	if _, err := file.WriteString(text); err != nil {
		d.t.Fatal(err)
	}
}

// sync runs one cycle as a freshly started agent and returns the messages sent.
func (d *device) sync(log string) (string, error) {
	d.t.Helper()
	d.sent = nil
	collector := &FileCollector{Path: d.state, Now: func() time.Time { return d.clock },
		Send: func(_ context.Context, entries []client.EventLogEntry) error {
			d.sent = append(d.sent, entries...)
			return d.fail
		}}
	collector.Reload(d.level)
	err := collector.SyncLog(context.Background(), log, 3, time.Hour)
	var messages []string
	for _, entry := range d.sent {
		messages = append(messages, entry.Message)
	}
	return strings.Join(messages, "|"), err
}

func (d *device) expect(log, want string) {
	d.t.Helper()
	if got, err := d.sync(log); err != nil || got != want {
		d.t.Fatalf("sent %q, err %v; want %q", got, err, want)
	}
}

func TestFilesSendOnlyNewWholeLines(t *testing.T) {
	d := newDevice(t)
	log := d.path("app.log")
	d.append("app.log", "before\n")
	d.expect(log, "")
	d.append("app.log", "one\ntwo\n\nthree\n  at line 3\nfour\nfi")
	d.expect(log, "one|two|three\n  at line 3|four")
	first := d.sent[0]
	if first.LogName != log || first.Provider != "app" || first.EventID != 0 || first.Level != 4 || first.Computer == "" {
		t.Fatalf("%+v", first)
	}
	for i := 1; i < len(d.sent); i++ {
		if d.sent[i].RecordID <= d.sent[i-1].RecordID {
			t.Fatal("record IDs do not count up")
		}
	}
	d.append("app.log", "ve\n")
	d.expect(log, "five")
	d.expect(log, "")
}

func TestFilesMissingLogsAreNotErrors(t *testing.T) {
	d := newDevice(t)
	d.append("plain", "x\n")
	if err := syscall.Mkfifo(d.path("pipe"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("/proc/self/status", d.path("linked")); err != nil {
		t.Fatal(err)
	}
	for _, log := range []string{d.path("none.log"), d.path("none/*.log"), d.path("plain/x.log"), d.path("pipe"), d.path("linked"), d.dir, "System"} {
		d.expect(log, "")
		d.expect(log, "")
	}
	// A log that appears later is new from its first line.
	d.append("none.log", "first\n")
	d.expect(d.path("none.log"), "first")
}

func TestFilesFollowRotation(t *testing.T) {
	d := newDevice(t)
	log := d.path("app.log")
	d.append("app.log", "before\n")
	d.expect(log, "")
	d.append("app.log", "one\ntwo")
	if err := os.Rename(log, d.path("app.log.1")); err != nil {
		t.Fatal(err)
	}
	d.append("app.log", "three\n")
	d.expect(log, "one|two|three")

	// The old file is gone: carry on with the new one.
	if err := os.Rename(log, filepath.Join(filepath.Dir(d.state), "elsewhere")); err != nil {
		t.Fatal(err)
	}
	d.append("app.log", "four\n")
	d.expect(log, "four")
}

func TestFilesEmptiedInPlaceStartOver(t *testing.T) {
	d := newDevice(t)
	log := d.path("app.log")
	d.append("app.log", "a long line before\n")
	d.expect(log, "")
	if err := os.Truncate(log, 0); err != nil {
		t.Fatal(err)
	}
	d.append("app.log", "new\n")
	d.expect(log, "new")
}

func TestFilesKeepTheirPlaceWhenSendingFails(t *testing.T) {
	d := newDevice(t)
	log := d.path("app.log")
	d.append("app.log", "")
	d.expect(log, "")
	d.append("app.log", "one\ntwo\n")
	d.fail = client.ErrUnavailable
	if _, err := d.sync(log); !errors.Is(err, client.ErrUnavailable) {
		t.Fatal(err)
	}
	record := d.sent[0].RecordID
	d.fail = nil
	d.clock = d.clock.Add(time.Hour)
	d.expect(log, "one|two")
	if d.sent[0].RecordID != record {
		t.Fatal("the same line got another record ID")
	}
}

func TestFilesNeverReuseRecordIDsAfterLosingTheirState(t *testing.T) {
	d := newDevice(t)
	log := d.path("app.log")
	d.append("app.log", "")
	d.expect(log, "")
	d.append("app.log", "one\ntwo\n")
	d.expect(log, "one|two")
	last := d.sent[1].RecordID
	for _, damaged := range []string{"", "{", `{"files":{"` + log + `":null}}`} {
		if err := os.WriteFile(d.state, []byte(damaged), 0o600); err != nil {
			t.Fatal(err)
		}
		d.clock = d.clock.Add(time.Minute)
		d.expect(log, "")
		d.append("app.log", "three\n")
		d.expect(log, "three")
		if d.sent[0].RecordID <= last {
			t.Fatal("record ID used again")
		}
		last = d.sent[0].RecordID
	}
}

func TestFilesPatternsLeaveOutRotatedFiles(t *testing.T) {
	d := newDevice(t)
	pattern := d.path("*")
	d.append("a.log", "old\n")
	d.expect(pattern, "")
	d.append("a.log", "a\n")
	for _, name := range []string{"b.log", "a.log.1", "a.log.2.gz", "c-20270101", "d.old"} {
		d.append(name, name+"\n")
	}
	d.expect(pattern, "a|b.log")
	if d.sent[1].LogName != d.path("b.log") {
		t.Fatal(d.sent[1].LogName)
	}
}

func TestFilesLevelsAndLongLines(t *testing.T) {
	d := newDevice(t)
	d.level = 3
	log := d.path("app.log")
	d.append("app.log", "")
	d.expect(log, "")
	d.append("app.log", "fine\nERROR "+strings.Repeat("x", 200<<10)+"\nWARNING low\nfine\n")
	if _, err := d.sync(log); err != nil || len(d.sent) != 2 {
		t.Fatalf("%d entries, err %v", len(d.sent), err)
	}
	if size := len(d.sent[0].Message); size != maxMessageRunes || d.sent[1].Message != "WARNING low" {
		t.Fatal(size, d.sent[1].Message)
	}
	d.expect(log, "") // the lines left out are not read again
}

func TestFilesSendAtMostSomeBatchesACycle(t *testing.T) {
	d := newDevice(t)
	log := d.path("app.log")
	d.append("app.log", "")
	d.expect(log, "")
	var text strings.Builder
	for i := 0; i < 3*batchesPerCycle+2; i++ {
		fmt.Fprintf(&text, "line %d\n", i)
	}
	d.append("app.log", text.String())
	if _, err := d.sync(log); err != nil || len(d.sent) != 3*batchesPerCycle {
		t.Fatal(len(d.sent), err)
	}
	d.expect(log, "line 60|line 61")
}

// fakeJournal stands in for journalctl: it numbers the lines of a file as
// cursors and knows no others.
const fakeJournal = `#!/bin/sh
after=
for arg in "$@"; do case "$arg" in --after-cursor=*) after="${arg#--after-cursor=}";; 1) tail -n 1 "$JOURNAL"; exit;; esac; done
grep -q "\"__CURSOR\":\"$after\"" "$JOURNAL" || { echo "Failed to seek to cursor" >&2; exit 1; }
awk -v cursor="\"__CURSOR\":\"$after\"" 'found; index($0, cursor) { found = 1 }' "$JOURNAL"
`

func TestJournal(t *testing.T) {
	d := newDevice(t)
	bin := t.TempDir()
	if err := os.WriteFile(filepath.Join(bin, "journalctl"), []byte(fakeJournal), 0o700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", bin+":"+os.Getenv("PATH"))
	t.Setenv("JOURNAL", d.path("journal.json"))
	saved := systemLogs
	systemLogs = []string{d.path("syslog")}
	defer func() { systemLogs = saved }()

	entry := func(cursor, priority, message string) {
		d.append("journal.json", fmt.Sprintf(`{"__CURSOR":"%s","__REALTIME_TIMESTAMP":"1798761600000000","PRIORITY":"%s","SYSLOG_IDENTIFIER":"sshd","_HOSTNAME":"web01","MESSAGE":%s}`+"\n", cursor, priority, message))
	}
	entry("c1", "6", `"before"`)
	d.expect(JournalLog, "")
	entry("c2", "3", `"boom"`)
	entry("c3", "4", `[104,105]`)
	entry("c4", "6", `null`)
	entry("c5", "6", `["first","second"]`)
	d.expect(JournalLog, "boom|hi|first")
	first := d.sent[0]
	if first.LogName != "journal" || first.Level != 2 || first.Provider != "sshd" || first.Computer != "web01" ||
		!first.TimeCreated.Equal(time.Unix(1798761600, 0)) || d.sent[1].RecordID != first.RecordID+1 || d.sent[1].Level != 3 {
		t.Fatalf("%+v", d.sent)
	}
	d.expect(JournalLog, "")

	// Syslog files already have the journal's lines.
	entry("c6", "6", `"in both"`)
	d.append("syslog", "x\n")
	d.expect(JournalLog, "")
	// One nothing has written to for a while does not count.
	d.clock = d.clock.Add(systemLogInUse + time.Hour)
	d.expect(JournalLog, "in both")

	// A place the journal no longer has is reported once, then starts from the end.
	if err := os.Remove(d.path("journal.json")); err != nil {
		t.Fatal(err)
	}
	entry("z1", "6", `"fresh"`)
	if _, err := d.sync(JournalLog); err == nil || !strings.Contains(err.Error(), "Failed to seek") {
		t.Fatal(err)
	}
	d.expect(JournalLog, "")
	entry("z2", "6", `"after"`)
	d.expect(JournalLog, "after")

	t.Setenv("PATH", t.TempDir())
	d.expect(JournalLog, "") // no journal on this device
}
