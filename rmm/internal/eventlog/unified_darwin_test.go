package eventlog

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// TestUnifiedOnAMac reads a fault written to the real unified log by a program
// with the name of one that is collected. It needs a C compiler, so it runs
// only where RMM_UNIFIED_LOG_TEST is set.
func TestUnifiedOnAMac(t *testing.T) {
	if os.Getenv("RMM_UNIFIED_LOG_TEST") == "" {
		t.Skip("RMM_UNIFIED_LOG_TEST is not set")
	}
	marker := "MyPortal test fault " + strings.ReplaceAll(t.TempDir(), "/", "_")
	program := filepath.Join(t.TempDir(), "fsck_apfs")
	source := `#include <os/log.h>
int main(void) {
	os_log_fault(OS_LOG_DEFAULT, "` + marker + `");
	os_log(OS_LOG_DEFAULT, "` + marker + ` less severe");
	return 0;
}
`
	if err := os.WriteFile(program+".c", []byte(source), 0o600); err != nil {
		t.Fatal(err)
	}
	if out, err := exec.Command("clang", "-o", program, program+".c").CombinedOutput(); err != nil {
		t.Fatalf("%v: %s", err, out)
	}
	d := newDevice(t)
	d.clock = time.Now().Add(-unifiedEvery)
	d.expect(UnifiedLog, "")
	if out, err := exec.Command(program).CombinedOutput(); err != nil {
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
			if entry.Message != marker || entry.Level != levelError || entry.Provider != "fsck_apfs" ||
				time.Since(entry.TimeCreated) > 5*time.Minute {
				t.Errorf("%+v", entry)
			}
		}
	}
	if found != 1 {
		t.Fatalf("the fault was found %d times in %q", found, got)
	}
}
