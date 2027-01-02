package eventlog

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// TestUnifiedOnAMac reads a fault written to the real unified log. It needs
// Swift, so it runs only where RMM_UNIFIED_LOG_TEST is set.
func TestUnifiedOnAMac(t *testing.T) {
	if os.Getenv("RMM_UNIFIED_LOG_TEST") == "" {
		t.Skip("RMM_UNIFIED_LOG_TEST is not set")
	}
	marker := "MyPortal test fault " + strings.ReplaceAll(t.TempDir(), "/", "_")
	script := filepath.Join(t.TempDir(), "fault.swift")
	source := `import os
let logger = Logger(subsystem: "io.myportal.test", category: "test")
logger.fault("` + marker + `")
logger.error("` + marker + ` error")
`
	if err := os.WriteFile(script, []byte(source), 0o600); err != nil {
		t.Fatal(err)
	}
	d := newDevice(t)
	d.clock = time.Now().Add(-unifiedEvery)
	d.expect(UnifiedLog, "")
	if out, err := exec.Command("swift", script).CombinedOutput(); err != nil {
		t.Fatalf("%v: %s", err, out)
	}
	time.Sleep(3 * unifiedSettle)
	d.clock = time.Now()
	began := time.Now()
	got, err := d.sync(UnifiedLog)
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("read ten minutes in %s: %d entries", time.Since(began), len(d.sent))
	found := 0
	for _, entry := range d.sent {
		t.Logf("%s %s: %.160s", entry.TimeCreated.Format(time.RFC3339), entry.Provider, entry.Message)
		if strings.Contains(entry.Message, marker) {
			found++
			if entry.Message != marker || entry.Level != levelError || entry.Provider == "" ||
				time.Since(entry.TimeCreated) > 5*time.Minute {
				t.Errorf("%+v", entry)
			}
		}
	}
	if found != 1 {
		t.Fatalf("the fault was found %d times in %q", found, got)
	}
}
