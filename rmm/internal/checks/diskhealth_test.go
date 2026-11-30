package checks

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"math/big"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/bradhawkins85/myportal-rmm/internal/client"
)

func TestParseSmartctlATA(t *testing.T) {
	raw := []byte(`{"model_name":"Samsung SSD 860","serial_number":"S3Z1","smart_status":{"passed":true},
	"temperature":{"current":34},"power_on_time":{"hours":12000},
	"ata_smart_attributes":{"table":[{"id":5,"value":100,"raw":{"value":8}},{"id":197,"value":100,"raw":{"value":1}},
	{"id":177,"value":92,"raw":{"value":40}}]}}`)
	disk := ParseSmartctl("/dev/sda", raw)
	if disk.Model != "Samsung SSD 860" || disk.Healthy == nil || !*disk.Healthy {
		t.Fatalf("got %+v", disk)
	}
	if *disk.ReallocatedSectors != 8 || *disk.PendingSectors != 1 || *disk.WearPercent != 8 || *disk.TemperatureC != 34 || *disk.PowerOnHours != 12000 {
		t.Fatalf("got %+v", disk)
	}
}

func TestParseSmartctlNVMeCriticalWarning(t *testing.T) {
	raw := []byte(`{"model_name":"WD SN770","smart_status":{"passed":true},
	"nvme_smart_health_information_log":{"critical_warning":4,"percentage_used":97}}`)
	disk := ParseSmartctl("/dev/nvme0", raw)
	if disk.Healthy == nil || *disk.Healthy || *disk.WearPercent != 97 || disk.Status != "NVMe critical warning 4" {
		t.Fatalf("got %+v", disk)
	}
	if bad := ParseSmartctl("/dev/sdb", []byte("not json")); bad.Error == "" {
		t.Fatalf("got %+v", bad)
	}
}

func TestParseWindowsDisks(t *testing.T) {
	disks, err := ParseWindowsDisks([]byte(`{"name":"KINGSTON","serial":" 123 ","health":"Warning","status":"Predictive Failure","wear":12,"temp":0,"hours":5}`))
	if err != nil || len(disks) != 1 {
		t.Fatalf("got %v %v", disks, err)
	}
	disk := disks[0]
	if disk.Healthy == nil || *disk.Healthy || disk.Serial != "123" || disk.TemperatureC != nil || *disk.WearPercent != 12 {
		t.Fatalf("got %+v", disk)
	}
	if disks, err := ParseWindowsDisks([]byte(" ")); err != nil || len(disks) != 0 {
		t.Fatalf("empty: %v %v", disks, err)
	}
}

func TestValidDevice(t *testing.T) {
	for _, name := range []string{"/dev/sda", "/dev/nvme0", "/dev/disk0", "/dev/bus/0"} {
		if !validDevice(name) {
			t.Fatalf("%s should be valid", name)
		}
	}
	for _, name := range []string{"-a", "/dev/sda;rm", "/etc/passwd", "/dev/ sda"} {
		if validDevice(name) {
			t.Fatalf("%s should be rejected", name)
		}
	}
}

func testCertificatePEM(t *testing.T, notAfter time.Time) []byte {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	template := &x509.Certificate{SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "intranet.example"},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: notAfter}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	return pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
}

func TestParseCertificates(t *testing.T) {
	expiry := time.Date(2030, 1, 2, 3, 4, 5, 0, time.UTC)
	raw := append([]byte("-----BEGIN PRIVATE KEY-----\nAA==\n-----END PRIVATE KEY-----\n"), testCertificatePEM(t, expiry)...)
	certs, err := ParseCertificates(raw)
	if err != nil || len(certs) != 1 {
		t.Fatalf("got %v %v", certs, err)
	}
	if certs[0].Subject != "CN=intranet.example" || certs[0].NotAfterUTC != "2030-01-02T03:04:05Z" || len(certs[0].Thumbprint) != 40 {
		t.Fatalf("got %+v", certs[0])
	}
	if _, err := ParseCertificates([]byte("hello")); err == nil {
		t.Fatal("expected an error")
	}
}

func TestFilterBySubject(t *testing.T) {
	certs := []client.CertificateInfo{{Subject: "CN=rdp.contoso.local"}, {Subject: "CN=Backup"}}
	if got := FilterBySubject(certs, "CONTOSO"); len(got) != 1 || got[0].Subject != "CN=rdp.contoso.local" {
		t.Fatalf("got %v", got)
	}
	if got := FilterBySubject(certs, "*"); len(got) != 2 {
		t.Fatalf("got %v", got)
	}
}

func TestCheckCertificatesReportsBadTargets(t *testing.T) {
	results := CheckCertificates(t.Context(), []client.CertificateTarget{
		{Source: "endpoint", Target: "no-port"}, {Source: "file", Target: "/does/not/exist.pem"}, {Source: "other"},
	})
	for _, result := range results {
		if result.Error == "" || result.Certificates == nil {
			t.Fatalf("got %+v", result)
		}
	}
}

func TestEndpointCertificateReadsUntrustedCertificate(t *testing.T) {
	server := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	defer server.Close()
	cert, err := endpointCertificate(t.Context(), strings.TrimPrefix(server.URL, "https://"))
	if err != nil || cert.NotAfterUTC == "" {
		t.Fatalf("got %+v %v", cert, err)
	}
}
