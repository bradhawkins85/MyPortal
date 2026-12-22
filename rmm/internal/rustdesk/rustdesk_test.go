package rustdesk

import (
	"testing"
	"time"
)

func TestConnectedSeesConnectionManagerOrRelay(t *testing.T) {
	idle := Probe{Running: true, CommandLines: []string{
		`"C:\Program Files\RustDesk\rustdesk.exe" --service`,
		`"C:\Program Files\RustDesk\rustdesk.exe" --server`,
		`"C:\Program Files\RustDesk\rustdesk.exe" --tray`,
	}}
	if idle.Connected() {
		t.Fatal("a service, server and tray alone are not a connection")
	}
	cm := idle
	cm.CommandLines = append(cm.CommandLines, `"C:\Program Files\RustDesk\rustdesk.exe" --cm`)
	if !cm.Connected() {
		t.Fatal("a connection manager means someone is connected")
	}
	headless := Probe{Running: true, CommandLines: []string{"/usr/bin/rustdesk --cm-no-ui"}}
	if !headless.Connected() {
		t.Fatal("--cm-no-ui is a connection manager")
	}
	if (Probe{Running: true, CommandLines: []string{"/usr/bin/rustdesk --cmd"}}).Connected() {
		t.Fatal("--cmd is not --cm")
	}
	if !(Probe{Running: true, RelayConnections: 1}).Connected() {
		t.Fatal("a relay connection means a session")
	}
}

func TestWatchCountsOnlyRunningIdleTime(t *testing.T) {
	var w Watch
	start := time.Date(2026, 12, 22, 9, 0, 0, 0, time.UTC)
	running := Probe{Running: true}
	connected := Probe{Running: true, CommandLines: []string{"rustdesk --cm"}}

	if got := w.Observe(start, running); got != 0 {
		t.Fatalf("first idle look = %s, want 0", got)
	}
	if got := w.Observe(start.Add(30*time.Minute), running); got != 30*time.Minute {
		t.Fatalf("idle = %s, want 30m", got)
	}
	if got := w.Observe(start.Add(40*time.Minute), connected); got != 0 {
		t.Fatalf("connected idle = %s, want 0", got)
	}
	if got := w.Observe(start.Add(50*time.Minute), running); got != 0 {
		t.Fatalf("idle clock did not restart after a session: %s", got)
	}
	if got := w.Observe(start.Add(110*time.Minute), running); got != time.Hour {
		t.Fatalf("idle = %s, want 1h", got)
	}
	if got := w.Observe(start.Add(111*time.Minute), Probe{}); got != 0 {
		t.Fatalf("stopped service idle = %s, want 0", got)
	}
	w.Observe(start.Add(120*time.Minute), running)
	w.Reset()
	if got := w.Observe(start.Add(130*time.Minute), running); got != 0 {
		t.Fatalf("after Reset idle = %s, want 0", got)
	}
}

func TestParseWindowsProbe(t *testing.T) {
	probe, err := parseWindowsProbe([]byte(`{"command_lines":["rustdesk.exe --service","rustdesk.exe --cm"],"relay":0}` + "\r\n"))
	if err != nil || !probe.Running || len(probe.CommandLines) != 2 || !probe.Connected() {
		t.Fatalf("probe = %+v, %v", probe, err)
	}
	single, err := parseWindowsProbe([]byte(`{"command_lines":"rustdesk.exe --service","relay":0}`))
	if err != nil || len(single.CommandLines) != 1 || single.Connected() {
		t.Fatalf("single = %+v, %v", single, err)
	}
	empty, err := parseWindowsProbe([]byte(`{"command_lines":null,"relay":2}`))
	if err != nil || len(empty.CommandLines) != 0 || !empty.Connected() {
		t.Fatalf("empty = %+v, %v", empty, err)
	}
	if _, err := parseWindowsProbe([]byte("not json")); err == nil {
		t.Fatal("bad output should fail")
	}
}

func TestEstablishedSockets(t *testing.T) {
	content := `  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 0100007F:0CEA 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 1111 1 0000000000000000 100 0 0 10 0
   1: 0A00000F:D2F0 C0A80001:527D 01 00000000:00000000 00:00000000 00000000     0        0 2222 1 0000000000000000 20 4 30 10 -1
   2: 0A00000F:D2F1 C0A80001:527C 01 00000000:00000000 00:00000000 00000000     0        0 3333 1 0000000000000000 20 4 30 10 -1
   3: 0A00000F:D2F2 C0A80001:527D 06 00000000:00000000 00:00000000 00000000     0        0 0 1 0000000000000000 20 4 30 10 -1
`
	got := establishedSockets(content, RelayPort)
	if len(got) != 1 || !got["2222"] {
		t.Fatalf("sockets = %v, want only 2222 (established to port 21117)", got)
	}
}

func TestMacOutputParsing(t *testing.T) {
	ps := "/sbin/launchd\n/Applications/RustDesk.app/Contents/MacOS/RustDesk --service\n" +
		"/Applications/RustDesk.app/Contents/MacOS/RustDesk --cm\n/usr/bin/rustdesk-not-really\n/usr/bin/ssh host\n"
	lines := rustDeskCommandLines(ps)
	if len(lines) != 3 {
		t.Fatalf("lines = %q", lines)
	}
	if n := parseLsof("p100\ncRustDesk\np200\ncssh\n"); n != 1 {
		t.Fatalf("lsof count = %d, want 1", n)
	}
}

func TestNewPasswordIsRandom(t *testing.T) {
	a, err := newPassword()
	if err != nil {
		t.Fatal(err)
	}
	b, _ := newPassword()
	if len(a) != 24 || a == b {
		t.Fatalf("passwords %q and %q", a, b)
	}
}
