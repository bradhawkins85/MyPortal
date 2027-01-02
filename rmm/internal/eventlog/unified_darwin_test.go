package eventlog

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// TestUnifiedOnAMac makes a Mac write what is collected, and reads it from the
// real unified log. It needs a C compiler and tries a wrong password, so it
// runs only where RMM_UNIFIED_LOG_TEST is set.
func TestUnifiedOnAMac(t *testing.T) {
	if os.Getenv("RMM_UNIFIED_LOG_TEST") == "" {
		t.Skip("RMM_UNIFIED_LOG_TEST is not set")
	}
	compile := func(name, source string) string {
		program := filepath.Join(t.TempDir(), name)
		if err := os.WriteFile(program+".c", []byte(source), 0o600); err != nil {
			t.Fatal(err)
		}
		if out, err := exec.Command("clang", "-w", "-o", program, program+".c").CombinedOutput(); err != nil {
			t.Fatalf("%v: %s", err, out)
		}
		return program
	}
	check := compile("fsck_apfs", `#include <os/log.h>
int main(void) {
	os_log_fault(OS_LOG_DEFAULT, "MyPortal test fault");
	os_log(OS_LOG_DEFAULT, "MyPortal test note");
	return 0;
}
`)
	crash := compile("portalcrash", "int main(void) { __builtin_trap(); }\n")
	began := time.Now()
	d := newDevice(t)
	d.clock = began.Add(-unifiedEvery)
	d.expect(UnifiedLog, "")
	if out, err := exec.Command(check).CombinedOutput(); err != nil {
		t.Fatalf("%v: %s", err, out)
	}
	if exec.Command(crash).Run() == nil {
		t.Fatal("the program did not crash")
	}
	if exec.Command("dscl", ".", "-authonly", os.Getenv("USER"), "not the password").Run() == nil {
		t.Fatal("the wrong password worked")
	}
	time.Sleep(4 * unifiedSettle)
	d.clock = time.Now()
	reading := time.Now()
	if _, err := d.sync(UnifiedLog); err != nil {
		t.Fatal(err)
	}
	t.Logf("read ten minutes in %s: %d entries", time.Since(reading), len(d.sent))
	found := map[string]int{}
	for _, entry := range d.sent {
		t.Logf("%s %s: %.200s", entry.TimeCreated.Format(time.RFC3339), entry.Provider, entry.Message)
		if entry.Level != levelError || entry.TimeCreated.Before(began.Add(-unifiedEvery-time.Minute)) {
			t.Errorf("%+v", entry)
		}
		switch {
		case entry.Provider == "fsck_apfs" && entry.Message == "MyPortal test fault",
			entry.Provider == "ReportCrash" && strings.HasSuffix(entry.Message, " portalcrash"),
			entry.Provider == "opendirectoryd":
			found[entry.Provider]++
		case strings.Contains(entry.Message, "MyPortal test note"):
			t.Error("an unimportant entry was sent")
		}
	}
	for _, program := range []string{"fsck_apfs", "ReportCrash", "opendirectoryd"} {
		if found[program] == 0 {
			t.Errorf("nothing from %s", program)
		}
	}
}
