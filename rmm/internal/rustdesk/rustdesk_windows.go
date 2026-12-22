//go:build windows

package rustdesk

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"time"
	"unicode/utf16"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/svc"
	"golang.org/x/sys/windows/svc/mgr"
)

// Supported is whether this operating system has a RustDesk watch.
const Supported = true

const windowsService = "RustDesk"

const probeScript = `$ErrorActionPreference = 'SilentlyContinue'
$processes = @(Get-CimInstance Win32_Process -Filter "Name = 'rustdesk.exe'")
$ids = @($processes | ForEach-Object { [int]$_.ProcessId })
$relay = @(Get-NetTCPConnection -State Established -RemotePort 21117 | Where-Object { $ids -contains [int]$_.OwningProcess }).Count
$lines = @($processes | ForEach-Object { [string]$_.CommandLine })
ConvertTo-Json -Compress -InputObject ([pscustomobject]@{ command_lines = $lines; relay = $relay })`

// stopScript replaces the session password while the service still runs
// (RustDesk sets it through the service), sets the service to start manually
// and stops it, then ends any RustDesk server or connection manager left in a
// user's session. The next session's activation script sets it back to
// Automatic and starts it.
const stopScript = `$ErrorActionPreference = 'Stop'
$replaced = $false
$service = Get-CimInstance Win32_Service -Filter "Name = 'RustDesk'"
if ($service -and $service.PathName -match '^"?(.+?\.exe)(?:"|\s|$)' -and $env:MYPORTAL_RUSTDESK_PASSWORD) {
  $exe = $Matches[1]
  if (Test-Path -LiteralPath $exe) {
    $process = Start-Process -FilePath $exe -ArgumentList @('--password', $env:MYPORTAL_RUSTDESK_PASSWORD) -WindowStyle Hidden -PassThru
    if ($process.WaitForExit(20000)) { $replaced = $true } else { try { $process.Kill() } catch {} }
  }
}
Set-Service -Name 'RustDesk' -StartupType Manual
Stop-Service -Name 'RustDesk' -Force
Get-CimInstance Win32_Process -Filter "Name = 'rustdesk.exe'" | Where-Object { $_.CommandLine -match '\s--(server|cm)\b' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
ConvertTo-Json -Compress -InputObject ([pscustomobject]@{ password_replaced = $replaced })`

func powershell(ctx context.Context, timeout time.Duration, env []string, script string) ([]byte, error) {
	units := utf16.Encode([]rune(script))
	raw := make([]byte, len(units)*2)
	for i, unit := range units {
		raw[i*2] = byte(unit)
		raw[i*2+1] = byte(unit >> 8)
	}
	return run(ctx, timeout, env, "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
		"-EncodedCommand", base64.StdEncoding.EncodeToString(raw))
}

func serviceRunning() (bool, error) {
	h, err := windows.OpenSCManager(nil, nil, windows.SC_MANAGER_CONNECT)
	if err != nil {
		return false, err
	}
	m := &mgr.Mgr{Handle: h}
	defer m.Disconnect()
	name, _ := windows.UTF16PtrFromString(windowsService)
	sh, err := windows.OpenService(h, name, windows.SERVICE_QUERY_STATUS)
	if errors.Is(err, windows.ERROR_SERVICE_DOES_NOT_EXIST) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	s := &mgr.Service{Name: windowsService, Handle: sh}
	defer s.Close()
	status, err := s.Query()
	if err != nil {
		return false, err
	}
	return status.State == svc.Running, nil
}

// Inspect looks at the RustDesk service and, only while it runs, at
// RustDesk's processes and relay connections.
func Inspect(ctx context.Context) (Probe, error) {
	running, err := serviceRunning()
	if err != nil || !running {
		return Probe{}, err
	}
	out, err := powershell(ctx, time.Minute, nil, probeScript)
	if err != nil {
		return Probe{}, err
	}
	return parseWindowsProbe(out)
}

// Stop replaces the password, sets the service to start manually and stops it.
func Stop(ctx context.Context) (StopResult, error) {
	var env []string
	if password, err := newPassword(); err == nil {
		env = []string{"MYPORTAL_RUSTDESK_PASSWORD=" + password}
	}
	out, err := powershell(ctx, 2*time.Minute, env, stopScript)
	var result struct {
		PasswordReplaced bool `json:"password_replaced"`
	}
	_ = json.Unmarshal(out, &result)
	return StopResult{PasswordReplaced: result.PasswordReplaced}, err
}
