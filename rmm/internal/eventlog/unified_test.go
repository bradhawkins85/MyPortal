//go:build !windows

package eventlog

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// fakeUnified stands in for macOS's log tool: it prints a file and notes how
// it was called.
const fakeUnified = `#!/bin/sh
echo "$@" >> "$UNIFIED.calls"
[ -e "$UNIFIED.broken" ] && { echo "log: cannot open" >&2; exit 64; }
echo 'Filtering the log data using "messageType == 17"'
cat "$UNIFIED"
echo '{"count":1,"finished":1}'
`

func TestUnified(t *testing.T) {
	d := newDevice(t)
	d.clock = time.Date(2027, 1, 2, 3, 0, 5, 0, time.UTC)
	started := d.clock.Add(-unifiedSettle)
	saved := unifiedCommand
	defer func() { unifiedCommand = saved }()
	unifiedCommand = d.path("log")
	d.expect(UnifiedLog, "") // not a Mac
	if _, err := os.Stat(d.state); err == nil {
		t.Fatal("state saved without the tool")
	}
	if err := os.WriteFile(unifiedCommand, []byte(fakeUnified), 0o700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("UNIFIED", d.path("entries"))
	calls := func() int {
		data, _ := os.ReadFile(d.path("entries.calls"))
		return strings.Count(string(data), "\n")
	}
	fault := func(after time.Duration, process, message string) {
		at := started.Add(after).In(time.FixedZone("", 10*3600)).Format("2006-01-02 15:04:05.000000-0700")
		d.append("entries", fmt.Sprintf(`{"timestamp":"%s","messageType":"Fault","eventMessage":"%s","processImagePath":"%s","backtrace":{"frames":[{"imageOffset":1}]}}`+"\n", at, message, process))
	}

	d.append("entries", "")
	d.expect(UnifiedLog, "") // starts from now
	fault(-time.Second, "/kernel", "before")
	fault(0, "/kernel", "disk0 gone")
	fault(time.Minute, "/usr/libexec/syncd", "pid 12 lost 0x7f0a")
	fault(2*time.Minute, "/usr/libexec/syncd", "pid 345 lost 0x1b")
	fault(2*time.Minute, "", "<compose failure [missing precomposed log]>")
	fault(3*time.Minute, "/usr/libexec/otherd", "pid 345 lost 0x1b")
	fault(10*time.Minute, "/kernel", "next time")
	d.clock = d.clock.Add(9 * time.Minute)
	d.expect(UnifiedLog, "")
	if calls() != 0 {
		t.Fatal("read before it was due")
	}

	d.clock = d.clock.Add(time.Minute)
	d.fail = errors.New("offline")
	if got, err := d.sync(UnifiedLog); !errors.Is(err, d.fail) || got != "disk0 gone|pid 12 lost 0x7f0a (2 similar entries)|pid 345 lost 0x1b" {
		t.Fatal(got, err)
	}
	record := d.sent[0].RecordID
	d.fail = nil
	d.expect(UnifiedLog, "disk0 gone|pid 12 lost 0x7f0a (2 similar entries)|pid 345 lost 0x1b")
	first := d.sent[0]
	if first.RecordID != record || d.sent[2].RecordID != record+2 || first.LogName != "unified" || first.Level != levelError ||
		first.Provider != "kernel" || d.sent[1].Provider != "syncd" || first.Computer == "" || !first.TimeCreated.Equal(started) {
		t.Fatalf("%+v", d.sent)
	}
	data, _ := os.ReadFile(d.path("entries.calls"))
	for _, want := range []string{"Previous shutdown cause", "--start 2027-01-02 03:00:00+0000", "--end 2027-01-02 03:10:01+0000"} {
		if !strings.Contains(string(data), want) {
			t.Fatalf("%q not in %q", want, data)
		}
	}
	d.clock = d.clock.Add(10 * time.Minute)
	d.expect(UnifiedLog, "next time")
	if d.sent[0].RecordID != record+3 {
		t.Fatal("record IDs do not count up")
	}

	// A failed read is tried again from the same place.
	fault(21*time.Minute, "/kernel", "later")
	d.clock = d.clock.Add(10 * time.Minute)
	d.append("entries.broken", "")
	if _, err := d.sync(UnifiedLog); err == nil || !strings.Contains(err.Error(), "cannot open") {
		t.Fatal(err)
	}
	if err := os.Remove(d.path("entries.broken")); err != nil {
		t.Fatal(err)
	}
	d.expect(UnifiedLog, "later")

	// After time offline it catches up an hour at a time, one day back at most
	// (d.sync asks for an hour).
	fault(5*time.Hour+30*time.Minute, "/kernel", "missed")
	d.clock = started.Add(6*time.Hour + unifiedSettle)
	d.expect(UnifiedLog, "missed")
	d.expect(UnifiedLog, "")

	// Critical only leaves faults out without reading the log.
	before := calls()
	fault(6*time.Hour+time.Minute, "/kernel", "left out")
	d.clock, d.level = d.clock.Add(20*time.Minute), levelCritical
	d.expect(UnifiedLog, "")
	d.level = 0
	d.expect(UnifiedLog, "")
	if calls() != before {
		t.Fatal("read the log for nothing")
	}
}

func TestUnifiedCapsDifferentFaults(t *testing.T) {
	d := newDevice(t)
	saved := unifiedCommand
	defer func() { unifiedCommand = saved }()
	unifiedCommand = filepath.Join(d.dir, "log")
	if err := os.WriteFile(unifiedCommand, []byte(fakeUnified), 0o700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("UNIFIED", d.path("entries"))
	d.expect(UnifiedLog, "")
	var text strings.Builder
	at := d.clock.Add(time.Minute).Format("2006-01-02 15:04:05.000000-0700")
	for i := 0; i < maxUnifiedEntries+50; i++ {
		name := strings.Repeat("g", i/26+1) + string(rune('a'+i%26))
		fmt.Fprintf(&text, `{"timestamp":"%s","eventMessage":"%s","processImagePath":"/p"}`+"\n", at, name)
	}
	d.append("entries", text.String())
	d.clock = d.clock.Add(11 * time.Minute)
	if _, err := d.sync(UnifiedLog); err != nil || len(d.sent) != maxUnifiedEntries {
		t.Fatal(len(d.sent), err)
	}
}
