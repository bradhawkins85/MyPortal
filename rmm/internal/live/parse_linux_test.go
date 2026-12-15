package live

import (
	"encoding/binary"
	"testing"
	"time"
)

func TestParseProcStatCPUs(t *testing.T) {
	cpus, err := parseProcStatCPUs("cpu  100 0 50 800 50 0 0 0 10 0\ncpu0 50 0 25 400 25 0 0 0 0 0\nintr 1\n")
	if err != nil || len(cpus) != 2 {
		t.Fatalf("cpus = %v, %v", cpus, err)
	}
	if cpus[0].total != 1000 || cpus[0].busy != 150 {
		t.Fatalf("aggregate = %+v", cpus[0])
	}
}

func TestParseMeminfoAll(t *testing.T) {
	info, err := parseMeminfoAll("MemTotal: 1000 kB\nMemAvailable: 250 kB\nSwapTotal: 100 kB\nSwapFree: 40 kB\n")
	if err != nil || info.total != 1000*1024 || info.used != 750*1024 || info.swapUsed != 60*1024 {
		t.Fatalf("meminfo = %+v, %v", info, err)
	}
}

func TestParseNetDevTotals(t *testing.T) {
	rx, tx := parseNetDevTotals("Inter-|\n face |bytes\n    lo: 999 1 0 0 0 0 0 0 999 1 0 0 0 0 0 0\n  eth0: 100 1 0 0 0 0 0 0 200 1 0 0 0 0 0 0\n")
	if rx != 100 || tx != 200 {
		t.Fatalf("rx=%d tx=%d", rx, tx)
	}
}

func TestParseProcPIDStat(t *testing.T) {
	boot := time.Unix(1000, 0)
	line := "42 (my (odd) name) S 7 42 42 0 -1 4194560 100 0 0 0 250 50 0 0 20 0 3 0 500 1000 10 18446744073709551615"
	proc, err := parseProcPIDStat(line, 4096, boot)
	if err != nil {
		t.Fatal(err)
	}
	if proc.Name != "my (odd) name" || proc.PPID != 7 || proc.Threads != 3 || proc.MemoryBytes != 40960 {
		t.Fatalf("proc = %+v", proc)
	}
	if proc.cpuTime != 3*time.Second || proc.Started.Unix() != 1005 {
		t.Fatalf("cpu = %v started = %v", proc.cpuTime, proc.Started)
	}
}

func TestMergeSystemdServices(t *testing.T) {
	units := "ssh.service loaded active running OpenBSD Secure Shell server\n● bad.service not-found inactive dead bad.service\n"
	files := "ssh.service enabled enabled\nidle.service disabled enabled\ngetty@.service enabled enabled\n"
	services := mergeSystemdServices(units, files)
	if len(services) != 3 {
		t.Fatalf("services = %+v", services)
	}
	if services[0].Status != "running" || services[0].StartType != "enabled" || services[0].Description != "OpenBSD Secure Shell server" {
		t.Fatalf("ssh = %+v", services[0])
	}
	if services[1].Status != "missing" || services[2].Name != "idle.service" || services[2].Status != "stopped" {
		t.Fatalf("services = %+v", services)
	}
	if checkUnit("--force") == nil || checkUnit("a b") == nil || checkUnit("ssh.service") != nil {
		t.Fatal("unit name validation")
	}
}

func TestParseMountsKeepsOneEntryPerBlockDevice(t *testing.T) {
	mounts := parseMounts(`/dev/sda2 / ext4 rw 0 0
proc /proc proc rw 0 0
tmpfs /run tmpfs rw 0 0
/dev/sda1 /boot/efi vfat rw 0 0
/dev/sda2 /var/lib/docker ext4 rw 0 0
/dev/loop0 /snap/core/1 squashfs ro 0 0
/dev/sr0 /media/cd iso9660 ro 0 0
/dev/sdb1 /mnt/My\040Data xfs rw 0 0
`)
	want := []mountEntry{
		{device: "/dev/sda2", mount: "/", fsType: "ext4"},
		{device: "/dev/sda1", mount: "/boot/efi", fsType: "vfat"},
		{device: "/dev/sdb1", mount: "/mnt/My Data", fsType: "xfs"},
	}
	if len(mounts) != len(want) {
		t.Fatalf("mounts = %+v", mounts)
	}
	for i := range want {
		if mounts[i] != want[i] {
			t.Fatalf("mounts[%d] = %+v, want %+v", i, mounts[i], want[i])
		}
	}
}

func TestDiskSpaceCountsReservedAsUsed(t *testing.T) {
	if disk := diskSpace("/", "", "ext4", 1000, 250); disk.Used != 750 {
		t.Fatalf("used = %d", disk.Used)
	}
	if disk := diskSpace("/", "", "ext4", 100, 200); disk.Used != 0 {
		t.Fatalf("used = %d", disk.Used)
	}
}

func TestReadDisksReportsConsistentSizes(t *testing.T) {
	disks, err := readDisks()
	if err != nil {
		t.Fatal(err)
	}
	for _, disk := range disks {
		if disk.Total == 0 || disk.Used > disk.Total {
			t.Fatalf("disk = %+v", disk)
		}
	}
}

func TestParseProcPIDIO(t *testing.T) {
	text := "rchar: 900\nwchar: 800\nsyscr: 3\nsyscw: 2\nread_bytes: 4096\nwrite_bytes: 8192\ncancelled_write_bytes: 0\n"
	io, ok := parseProcPIDIO(text)
	if !ok || io.read != 4096 || io.write != 8192 {
		t.Fatalf("io = %+v ok=%v", io, ok)
	}
	if _, ok := parseProcPIDIO("rchar: 1\n"); ok {
		t.Fatal("a file without read_bytes and write_bytes should be unknown")
	}
}

func TestParseInetDiagMsg(t *testing.T) {
	msg := make([]byte, inetDiagMsgLen+4+tcpInfoBytesReceived+8)
	binary.NativeEndian.PutUint32(msg[68:72], 4242)
	attr := msg[inetDiagMsgLen:]
	binary.NativeEndian.PutUint16(attr[0:2], uint16(len(attr)))
	binary.NativeEndian.PutUint16(attr[2:4], inetDiagInfo)
	binary.NativeEndian.PutUint64(attr[4+tcpInfoBytesAcked:], 1500)
	binary.NativeEndian.PutUint64(attr[4+tcpInfoBytesReceived:], 64000)
	inode, sock, ok := parseInetDiagMsg(msg)
	if !ok || inode != 4242 || sock.TX != 1500 || sock.RX != 64000 {
		t.Fatalf("inode=%d sock=%+v ok=%v", inode, sock, ok)
	}
	binary.NativeEndian.PutUint32(msg[68:72], 0)
	if _, _, ok := parseInetDiagMsg(msg); ok {
		t.Fatal("a socket without an inode has no owner to credit")
	}
}

func TestSocketInode(t *testing.T) {
	if inode, ok := socketInode("socket:[123456]"); !ok || inode != 123456 {
		t.Fatalf("inode = %d ok=%v", inode, ok)
	}
	if _, ok := socketInode("/dev/null"); ok {
		t.Fatal("a file is not a socket")
	}
}
