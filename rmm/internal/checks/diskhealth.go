package checks

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os/exec"
	"strings"
	"time"

	"github.com/bradhawkins85/myportal-rmm/internal/client"
)

// diskHealthEvery is how often disks are asked for their health. SMART
// readings change slowly and reading them can wake sleeping disks.
const diskHealthEvery = 30 * time.Minute

// maxDisks caps how many physical disks one report lists.
const maxDisks = 32

// diskHealth returns the cached disk health, reading it again once it is
// older than diskHealthEvery.
func (c *Collector) diskHealth(ctx context.Context) []client.DiskHealth {
	if c.diskHealthCache != nil && time.Since(c.diskHealthAt) < diskHealthEvery {
		return c.diskHealthCache
	}
	disks := readDiskHealth(ctx)
	if disks == nil {
		disks = []client.DiskHealth{}
	}
	if len(disks) > maxDisks {
		disks = disks[:maxDisks]
	}
	c.diskHealthCache, c.diskHealthAt = disks, time.Now()
	return disks
}

// output runs a command and returns what it wrote to stdout. A non-zero exit
// is only an error when nothing was written: smartctl sets exit bits for
// failing disks while still printing their details.
func output(ctx context.Context, timeout time.Duration, name string, args ...string) ([]byte, error) {
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, name, args...)
	hideWindow(cmd)
	var stdout, stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	err := cmd.Run()
	if err != nil && stdout.Len() == 0 {
		detail := strings.TrimSpace(stderr.String())
		if len(detail) > 300 {
			detail = detail[:300]
		}
		if detail != "" {
			return nil, fmt.Errorf("%v: %s", err, detail)
		}
		return nil, err
	}
	return bytes.TrimPrefix(stdout.Bytes(), []byte("\xef\xbb\xbf")), nil
}

// errNoSmartctl is reported when smartmontools is not installed.
var errNoSmartctl = errors.New("smartctl is not installed; install smartmontools to read disk health")

// smartctlDisks reads every disk smartctl can find.
func smartctlDisks(ctx context.Context) []client.DiskHealth {
	path, err := exec.LookPath("smartctl")
	if err != nil {
		return []client.DiskHealth{{Name: "smartctl", Error: errNoSmartctl.Error()}}
	}
	raw, err := output(ctx, 30*time.Second, path, "--scan", "-j")
	if err != nil {
		return []client.DiskHealth{{Name: "smartctl", Error: "could not list disks: " + err.Error()}}
	}
	var scan struct {
		Devices []struct {
			Name string `json:"name"`
			Type string `json:"type"`
		} `json:"devices"`
	}
	if err := json.Unmarshal(raw, &scan); err != nil {
		return []client.DiskHealth{{Name: "smartctl", Error: "could not read the disk list"}}
	}
	disks := []client.DiskHealth{}
	for _, device := range scan.Devices {
		if len(disks) >= maxDisks {
			break
		}
		if !validDevice(device.Name) || (device.Type != "" && !validName(device.Type)) {
			continue
		}
		args := []string{"-a", "-j"}
		if device.Type != "" {
			args = append(args, "-d", device.Type)
		}
		args = append(args, device.Name)
		raw, err := output(ctx, 60*time.Second, path, args...)
		if err != nil {
			disks = append(disks, client.DiskHealth{Name: device.Name, Error: err.Error()})
			continue
		}
		disks = append(disks, ParseSmartctl(device.Name, raw))
	}
	return disks
}

// validDevice accepts the device paths smartctl prints, such as /dev/sda,
// /dev/nvme0 or /dev/disk0, and nothing that could be read as an option.
func validDevice(name string) bool {
	if !strings.HasPrefix(name, "/dev/") || len(name) > 128 {
		return false
	}
	for _, r := range name[5:] {
		if !(r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r >= '0' && r <= '9' || r == '/' || r == '_' || r == '-' || r == '.') {
			return false
		}
	}
	return true
}

// ParseSmartctl reads `smartctl -a -j` output for one disk.
func ParseSmartctl(name string, raw []byte) client.DiskHealth {
	var data struct {
		ModelName   string `json:"model_name"`
		Serial      string `json:"serial_number"`
		SmartStatus *struct {
			Passed bool `json:"passed"`
		} `json:"smart_status"`
		Temperature *struct {
			Current *float64 `json:"current"`
		} `json:"temperature"`
		PowerOnTime *struct {
			Hours *int64 `json:"hours"`
		} `json:"power_on_time"`
		Attributes *struct {
			Table []struct {
				ID    int `json:"id"`
				Value int `json:"value"`
				Raw   struct {
					Value int64 `json:"value"`
				} `json:"raw"`
			} `json:"table"`
		} `json:"ata_smart_attributes"`
		NVMe *struct {
			CriticalWarning *int64   `json:"critical_warning"`
			PercentageUsed  *float64 `json:"percentage_used"`
			MediaErrors     *int64   `json:"media_errors"`
		} `json:"nvme_smart_health_information_log"`
		Messages struct {
			Messages []struct {
				String   string `json:"string"`
				Severity string `json:"severity"`
			} `json:"messages"`
		} `json:"smartctl"`
	}
	disk := client.DiskHealth{Name: name}
	if err := json.Unmarshal(raw, &data); err != nil {
		disk.Error = "could not read smartctl's output"
		return disk
	}
	disk.Model = strings.TrimSpace(data.ModelName)
	disk.Serial = strings.TrimSpace(data.Serial)
	if data.SmartStatus != nil {
		passed := data.SmartStatus.Passed
		disk.Healthy = &passed
		disk.Status = map[bool]string{true: "SMART passed", false: "SMART predicts failure"}[passed]
	}
	if data.Temperature != nil {
		disk.TemperatureC = data.Temperature.Current
	}
	if data.PowerOnTime != nil {
		disk.PowerOnHours = data.PowerOnTime.Hours
	}
	if data.Attributes != nil {
		for _, attribute := range data.Attributes.Table {
			value := attribute.Raw.Value
			switch attribute.ID {
			case 5:
				disk.ReallocatedSectors = &value
			case 197:
				disk.PendingSectors = &value
			case 177, 202, 231, 233:
				// Wear levelling and life-left attributes count down from 100.
				if disk.WearPercent == nil && attribute.Value > 0 && attribute.Value <= 100 {
					wear := float64(100 - attribute.Value)
					disk.WearPercent = &wear
				}
			}
		}
	}
	if data.NVMe != nil {
		if data.NVMe.PercentageUsed != nil {
			disk.WearPercent = data.NVMe.PercentageUsed
		}
		if data.NVMe.CriticalWarning != nil && *data.NVMe.CriticalWarning != 0 {
			unhealthy := false
			disk.Healthy = &unhealthy
			disk.Status = fmt.Sprintf("NVMe critical warning %d", *data.NVMe.CriticalWarning)
		}
	}
	if disk.Healthy == nil {
		for _, message := range data.Messages.Messages {
			if message.Severity == "error" {
				disk.Error = message.String
				break
			}
		}
	}
	return disk
}

// ParseWindowsDisks reads the JSON the Windows storage cmdlets produce.
func ParseWindowsDisks(raw []byte) ([]client.DiskHealth, error) {
	var items []struct {
		Name   string   `json:"name"`
		Serial string   `json:"serial"`
		Health string   `json:"health"`
		Status string   `json:"status"`
		Wear   *float64 `json:"wear"`
		Temp   *float64 `json:"temp"`
		Hours  *int64   `json:"hours"`
	}
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return []client.DiskHealth{}, nil
	}
	if trimmed[0] == '{' {
		trimmed = append(append([]byte{'['}, trimmed...), ']')
	}
	if err := json.Unmarshal(trimmed, &items); err != nil {
		return nil, errors.New("could not read the disk list")
	}
	disks := make([]client.DiskHealth, 0, len(items))
	for _, item := range items {
		disk := client.DiskHealth{Name: strings.TrimSpace(item.Name), Serial: strings.TrimSpace(item.Serial),
			Model: strings.TrimSpace(item.Name), WearPercent: item.Wear, PowerOnHours: item.Hours}
		if item.Temp != nil && *item.Temp > 0 {
			disk.TemperatureC = item.Temp
		}
		switch strings.ToLower(strings.TrimSpace(item.Health)) {
		case "healthy":
			healthy := true
			disk.Healthy = &healthy
		case "warning", "unhealthy":
			healthy := false
			disk.Healthy = &healthy
		}
		disk.Status = strings.TrimSpace(strings.Join([]string{item.Health, item.Status}, " "))
		disks = append(disks, disk)
	}
	return disks, nil
}
