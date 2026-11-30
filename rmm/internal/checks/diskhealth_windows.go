//go:build windows

package checks

import (
	"context"
	"encoding/base64"
	"os/exec"
	"time"
	"unicode/utf16"

	"github.com/bradhawkins85/myportal-rmm/internal/client"
)

const diskHealthScript = `$ErrorActionPreference = 'SilentlyContinue'
$disks = @(foreach ($disk in Get-PhysicalDisk) {
  $counter = $disk | Get-StorageReliabilityCounter
  [pscustomobject]@{
    name = [string]$disk.FriendlyName
    serial = ([string]$disk.SerialNumber).Trim()
    health = [string]$disk.HealthStatus
    status = (@($disk.OperationalStatus) -join ', ')
    wear = $counter.Wear
    temp = $counter.Temperature
    hours = $counter.PowerOnHours
  }
})
ConvertTo-Json -InputObject $disks -Compress -Depth 3`

// powershell runs a fixed script with -EncodedCommand (UTF-16LE base64),
// which avoids quoting and the execution policy for script files.
func powershell(ctx context.Context, timeout time.Duration, script string) ([]byte, error) {
	units := utf16.Encode([]rune(script))
	raw := make([]byte, len(units)*2)
	for i, unit := range units {
		raw[i*2] = byte(unit)
		raw[i*2+1] = byte(unit >> 8)
	}
	return output(ctx, timeout, "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
		"-EncodedCommand", base64.StdEncoding.EncodeToString(raw))
}

func readDiskHealth(ctx context.Context) []client.DiskHealth {
	// smartmontools, when installed, reads more than the storage cmdlets.
	if _, err := exec.LookPath("smartctl"); err == nil {
		return smartctlDisks(ctx)
	}
	raw, err := powershell(ctx, 2*time.Minute, diskHealthScript)
	if err != nil {
		return []client.DiskHealth{{Name: "Get-PhysicalDisk", Error: err.Error()}}
	}
	disks, err := ParseWindowsDisks(raw)
	if err != nil {
		return []client.DiskHealth{{Name: "Get-PhysicalDisk", Error: err.Error()}}
	}
	return disks
}
