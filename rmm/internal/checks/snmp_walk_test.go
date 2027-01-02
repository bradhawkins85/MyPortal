package checks

import (
	"context"
	"net"
	"strings"
	"testing"
	"time"

	"github.com/gosnmp/gosnmp"

	"github.com/bradhawkins85/myportal-rmm/internal/client"
)

// fakeDevice answers SNMP v1 and v2c GETNEXT and GETBULK requests from pdus,
// which are in MIB order. answer may change a response, or return false to
// stay silent.
func fakeDevice(t *testing.T, pdus []gosnmp.SnmpPDU, answer func(request int, response *gosnmp.SnmpPacket) bool) int {
	t.Helper()
	listener, err := net.ListenPacket("udp", "127.0.0.1:0")
	if err != nil {
		t.Skip("no UDP socket:", err)
	}
	t.Cleanup(func() { listener.Close() })
	go func() {
		decoder := &gosnmp.GoSNMP{}
		buffer := make([]byte, 65535)
		for request := 1; ; request++ {
			size, from, err := listener.ReadFrom(buffer)
			if err != nil {
				return
			}
			packet, err := decoder.SnmpDecodePacket(buffer[:size])
			if err != nil || len(packet.Variables) != 1 {
				continue
			}
			// The first variable after the one asked for, by position.
			next := 0
			for next < len(pdus) && !oidAfter(pdus[next].Name, packet.Variables[0].Name) {
				next++
			}
			count := 1
			if packet.PDUType == gosnmp.GetBulkRequest {
				count = int(packet.MaxRepetitions)
			}
			response := &gosnmp.SnmpPacket{
				Version: packet.Version, Community: packet.Community, PDUType: gosnmp.GetResponse,
				RequestID: packet.RequestID, Variables: append([]gosnmp.SnmpPDU{}, pdus[next:min(next+count, len(pdus))]...),
			}
			if len(response.Variables) == 0 {
				response.Variables = []gosnmp.SnmpPDU{{Name: packet.Variables[0].Name, Type: gosnmp.Null}}
				if packet.Version == gosnmp.Version1 {
					response.Error, response.ErrorIndex = gosnmp.NoSuchName, 1
				} else {
					response.Variables[0].Type = gosnmp.EndOfMibView
				}
			}
			if answer != nil && !answer(request, response) {
				continue
			}
			if raw, err := response.MarshalMsg(); err == nil {
				_, _ = listener.WriteTo(raw, from)
			}
		}
	}()
	return listener.LocalAddr().(*net.UDPAddr).Port
}

// oidAfter compares two OIDs number by number.
func oidAfter(a, b string) bool {
	left, right := strings.Split(strings.Trim(a, "."), "."), strings.Split(strings.Trim(b, "."), ".")
	for i := 0; i < len(left) && i < len(right); i++ {
		if left[i] != right[i] {
			if len(left[i]) != len(right[i]) {
				return len(left[i]) > len(right[i])
			}
			return left[i] > right[i]
		}
	}
	return len(left) > len(right)
}

func shortTimeout(t *testing.T) {
	previous := snmpTimeout
	snmpTimeout = 100 * time.Millisecond
	t.Cleanup(func() { snmpTimeout = previous })
}

func walkTarget(port int, version string, roots ...string) client.SNMPWalkTarget {
	return client.SNMPWalkTarget{
		SNMPTarget: client.SNMPTarget{Host: "127.0.0.1", Port: port, Version: version, Community: "s3cret"},
		Checks:     []int64{7, 9}, Roots: roots,
	}
}

var nas = []gosnmp.SnmpPDU{
	{Name: ".1.3.6.1.4.1.6574.1.1.0", Type: gosnmp.Integer, Value: 1},
	{Name: ".1.3.6.1.4.1.6574.3.1.1.2.0", Type: gosnmp.OctetString, Value: []byte("Volume 1")},
	{Name: ".1.3.6.1.4.1.6574.3.1.1.2.1", Type: gosnmp.OctetString, Value: []byte("Storage Pool 1")},
	{Name: ".1.3.6.1.4.1.6574.3.1.1.4.0", Type: gosnmp.Integer, Value: 42},
	{Name: ".1.3.6.1.4.1.6574.30.1.0", Type: gosnmp.Integer, Value: 5},
}

func TestWalkSNMPReadsEachRootAndNothingBesideIt(t *testing.T) {
	shortTimeout(t)
	for _, version := range []string{"v1", "v2c"} {
		port := fakeDevice(t, nas, nil)
		result := WalkSNMP(context.Background(), walkTarget(port, version,
			"1.3.6.1.4.1.6574.3.1.1.2", "1.3.6.1.4.1.6574.3.1.1.4", "1.3.6.1.4.1.6574.3.1.1.13", "1.3.6.1.4.1.9999"))
		if result.Error != "" {
			t.Fatalf("%s: %s", version, result.Error)
		}
		want := []client.SNMPWalkValue{
			{OID: "1.3.6.1.4.1.6574.3.1.1.2.0", Value: "Volume 1"},
			{OID: "1.3.6.1.4.1.6574.3.1.1.2.1", Value: "Storage Pool 1"},
			{OID: "1.3.6.1.4.1.6574.3.1.1.4.0", Value: "42"},
		}
		if len(result.Values) != len(want) {
			t.Fatalf("%s: values = %+v, want %+v", version, result.Values, want)
		}
		for i := range want {
			if result.Values[i] != want[i] {
				t.Errorf("%s: value %d = %+v, want %+v", version, i, result.Values[i], want[i])
			}
		}
		if len(result.Checks) != 2 || result.Checks[0] != 7 || result.Host != "127.0.0.1" || result.Port != port {
			t.Errorf("%s: result = %+v, want the target's checks, host and port", version, result)
		}
	}
}

func TestWalkSNMPFailsWholeWhenTheDeviceStopsPartWay(t *testing.T) {
	shortTimeout(t)
	port := fakeDevice(t, nas, func(request int, _ *gosnmp.SnmpPacket) bool { return request == 1 })
	result := WalkSNMP(context.Background(), walkTarget(port, "v2c", "1.3.6.1.4.1.6574.1", "1.3.6.1.4.1.6574.3.1.1.2"))
	if result.Error == "" || len(result.Values) != 0 {
		t.Fatalf("result = %+v, want an error and no values", result)
	}
	if strings.Contains(result.Error, "s3cret") {
		t.Errorf("error leaks the community string: %q", result.Error)
	}
}

func TestWalkSNMPReportsAnErrorAnswer(t *testing.T) {
	shortTimeout(t)
	port := fakeDevice(t, nas, func(_ int, response *gosnmp.SnmpPacket) bool {
		response.Error, response.ErrorIndex = gosnmp.GenErr, 1
		return true
	})
	if result := WalkSNMP(context.Background(), walkTarget(port, "v2c", "1.3.6.1.4.1.6574.1")); result.Error == "" {
		t.Fatalf("result = %+v, want an error", result)
	}
}

// A device that keeps answering with the same variable must not hold the report up.
func TestWalkSNMPStopsWhenTheDeviceLoops(t *testing.T) {
	shortTimeout(t)
	port := fakeDevice(t, nas, func(_ int, response *gosnmp.SnmpPacket) bool {
		response.Variables = nas[1:3]
		return true
	})
	result := WalkSNMP(context.Background(), walkTarget(port, "v2c", "1.3.6.1.4.1.6574.3.1.1.2"))
	if result.Error == "" || len(result.Values) != 0 {
		t.Fatalf("result = %+v, want an error", result)
	}
}

func TestCollectWalksDevices(t *testing.T) {
	shortTimeout(t)
	port := fakeDevice(t, nas, nil)
	report := NewCollector().Collect(context.Background(), client.CheckConfig{
		SNMPWalks: []client.SNMPWalkTarget{walkTarget(port, "v2c", "1.3.6.1.4.1.6574.1")},
	})
	if len(report.SNMPWalks) != 1 || len(report.SNMPWalks[0].Values) != 1 {
		t.Fatalf("snmp walks = %+v", report.SNMPWalks)
	}
}
