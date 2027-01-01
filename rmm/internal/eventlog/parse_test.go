package eventlog

import (
	"testing"
	"time"
)

func TestParseLine(t *testing.T) {
	zone := time.FixedZone("AEST", 10*3600)
	now := time.Date(2027, 1, 1, 12, 0, 0, 0, zone)
	tests := []struct {
		text    string
		created time.Time
		host    string
		program string
		message string
		level   int
	}{
		{"Jan  1 11:59:01 web01 sshd[812]: Failed password for root from 203.0.113.9 port 22 ssh2",
			time.Date(2027, 1, 1, 11, 59, 1, 0, zone), "web01", "sshd", "Failed password for root from 203.0.113.9 port 22 ssh2", 2},
		// December read in January belongs to last year.
		{"Dec 31 23:59:01 web01 kernel: EXT4-fs (sda1): mounted", time.Date(2026, 12, 31, 23, 59, 1, 0, zone), "web01", "kernel", "EXT4-fs (sda1): mounted", 4},
		{"2027-01-01T01:30:00.123456+00:00 db01 systemd[1]: Failed to start x.service.", time.Date(2027, 1, 1, 1, 30, 0, 0, time.UTC), "db01", "systemd", "Failed to start x.service.", 2},
		{"2027-01-01 11:30:00+10 Mac softwareupdated[310]: No errors found", time.Date(2027, 1, 1, 11, 30, 0, 0, zone), "Mac", "softwareupdated", "No errors found", 4},
		{"Jan  1 11:30:00 Mac com.apple.xpc.launchd[1] (com.apple.x[5]) <Warning>: exited", time.Date(2027, 1, 1, 11, 30, 0, 0, zone), "Mac", "com.apple.xpc.launchd", "exited", 3},
		{"Jan  1 11:30:00 Mac Installer Progress[55]: done", time.Date(2027, 1, 1, 11, 30, 0, 0, zone), "Mac", "Installer Progress", "done", 4},
		{"Fri Jan  1 11:30:00.512 <kernel> link up", time.Date(2027, 1, 1, 11, 30, 0, 0, zone), "", "", "<kernel> link up", 4},
		// No zone, so "Ban" and the like are not read as a host.
		{"2027-01-01 11:30:00,123 fail2ban.actions        [99]: NOTICE  [sshd] Ban 203.0.113.9", time.Date(2027, 1, 1, 11, 30, 0, 0, zone), "", "", "fail2ban.actions        [99]: NOTICE  [sshd] Ban 203.0.113.9", 4},
		{"2027/01/01 11:30:00 [error] 12#12: *1 open() failed", time.Date(2027, 1, 1, 11, 30, 0, 0, zone), "", "", "[error] 12#12: *1 open() failed", 2},
		{"2027-01-01 11:30:00 WARNING low disk", time.Date(2027, 1, 1, 11, 30, 0, 0, zone), "", "", "WARNING low disk", 3},
		{`time="x" level=debug msg="error path"`, now, "", "", `time="x" level=debug msg="error path"`, 5},
		{"just text", now, "", "", "just text", 4},
		{"Kernel panic - not syncing", now, "", "", "Kernel panic - not syncing", 1},
		// Impossible and future times fall back to now.
		{"2027-19-45 99:99:99 odd", now, "", "", "2027-19-45 99:99:99 odd", 4},
		{"2031-01-01T00:00:00Z h p: later", now, "h", "p", "later", 4},
		{"2027-01-01 11:30:00", time.Date(2027, 1, 1, 11, 30, 0, 0, zone), "", "", "", 4},
	}
	for _, test := range tests {
		got := parseLine(test.text, now)
		if !got.created.Equal(test.created) || got.host != test.host || got.program != test.program ||
			got.message != test.message || got.level != test.level {
			t.Errorf("%q\n got %+v", test.text, got)
		}
	}
}

func TestCleanLine(t *testing.T) {
	for in, want := range map[string]string{
		"\x1b[31mred\x1b[0m\r\n":  "red",
		"\x00\x00\x00after empty": "after empty",
		"bin\x00ary":              "",
		"bad \xff byte\x07":       "bad \uFFFD byte",
		"\tindented":              "\tindented",
	} {
		if got := cleanLine([]byte(in)); got != want {
			t.Errorf("%q: got %q, want %q", in, got, want)
		}
	}
}
