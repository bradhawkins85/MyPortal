package live

import (
	"encoding/binary"
	"errors"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"unsafe"

	"golang.org/x/sys/unix"
)

// Linux keeps byte counters for TCP sockets only, so network use per process
// is the TCP traffic of the sockets it holds open. The kernel's socket
// diagnostics report each socket's counters and inode; /proc/<pid>/fd links
// each inode to the processes that hold it.

const (
	sockDiagByFamily = 20 // SOCK_DIAG_BY_FAMILY
	inetDiagInfo     = 2  // INET_DIAG_INFO
	inetDiagReqLen   = 56 // sizeof(struct inet_diag_req_v2)
	inetDiagMsgLen   = 72 // sizeof(struct inet_diag_msg)
	// Offsets of tcpi_bytes_acked and tcpi_bytes_received in struct
	// tcp_info (Linux 4.1+).
	tcpInfoBytesAcked    = 120
	tcpInfoBytesReceived = 128
)

func readSocketTraffic() (map[string]socketTraffic, error) {
	byInode := map[uint64]socketTraffic{}
	for _, family := range []uint8{unix.AF_INET, unix.AF_INET6} {
		if err := dumpTCPSockets(family, byInode); err != nil {
			return nil, err
		}
	}
	out := map[string]socketTraffic{}
	if len(byInode) == 0 {
		return out, nil
	}
	owners := socketOwners(byInode)
	for inode, sock := range byInode {
		pid, ok := owners[inode]
		if !ok {
			continue
		}
		sock.PID = pid
		out[strconv.FormatUint(inode, 10)] = sock
	}
	return out, nil
}

func dumpTCPSockets(family uint8, into map[uint64]socketTraffic) error {
	fd, err := unix.Socket(unix.AF_NETLINK, unix.SOCK_DGRAM|unix.SOCK_CLOEXEC, unix.NETLINK_SOCK_DIAG)
	if err != nil {
		return err
	}
	defer unix.Close(fd)
	if err := unix.Bind(fd, &unix.SockaddrNetlink{Family: unix.AF_NETLINK}); err != nil {
		return err
	}
	tv := unix.Timeval{Sec: 5}
	_ = unix.SetsockoptTimeval(fd, unix.SOL_SOCKET, unix.SO_RCVTIMEO, &tv)

	msg := make([]byte, unix.NLMSG_HDRLEN+inetDiagReqLen)
	hdr := (*unix.NlMsghdr)(unsafe.Pointer(&msg[0]))
	hdr.Len = uint32(len(msg))
	hdr.Type = sockDiagByFamily
	hdr.Flags = unix.NLM_F_REQUEST | unix.NLM_F_DUMP
	hdr.Seq = 1
	req := msg[unix.NLMSG_HDRLEN:]
	req[0] = family
	req[1] = unix.IPPROTO_TCP
	req[2] = 1 << (inetDiagInfo - 1)
	binary.NativeEndian.PutUint32(req[4:8], 0xffffffff) // every state
	if err := unix.Sendto(fd, msg, 0, &unix.SockaddrNetlink{Family: unix.AF_NETLINK}); err != nil {
		return err
	}

	buf := make([]byte, 64*1024)
	for {
		n, _, err := unix.Recvfrom(fd, buf, 0)
		if err != nil {
			return err
		}
		msgs, err := syscall.ParseNetlinkMessage(buf[:n])
		if err != nil {
			return err
		}
		for _, m := range msgs {
			switch m.Header.Type {
			case unix.NLMSG_DONE:
				return nil
			case unix.NLMSG_ERROR:
				if len(m.Data) >= 4 {
					if code := int32(binary.NativeEndian.Uint32(m.Data[:4])); code != 0 {
						return unix.Errno(-code)
					}
				}
				return errors.New("socket diagnostics failed")
			case sockDiagByFamily:
				if inode, sock, ok := parseInetDiagMsg(m.Data); ok {
					into[inode] = sock
				}
			}
		}
	}
}

// parseInetDiagMsg reads one inet_diag_msg and its tcp_info attribute.
func parseInetDiagMsg(data []byte) (uint64, socketTraffic, bool) {
	if len(data) < inetDiagMsgLen {
		return 0, socketTraffic{}, false
	}
	inode := uint64(binary.NativeEndian.Uint32(data[68:72]))
	if inode == 0 {
		return 0, socketTraffic{}, false
	}
	attrs := data[inetDiagMsgLen:]
	for len(attrs) >= unix.SizeofRtAttr {
		length := int(binary.NativeEndian.Uint16(attrs[0:2]))
		kind := binary.NativeEndian.Uint16(attrs[2:4])
		if length < unix.SizeofRtAttr || length > len(attrs) {
			break
		}
		value := attrs[unix.SizeofRtAttr:length]
		if kind == inetDiagInfo && len(value) >= tcpInfoBytesReceived+8 {
			return inode, socketTraffic{
				TX: binary.NativeEndian.Uint64(value[tcpInfoBytesAcked:]),
				RX: binary.NativeEndian.Uint64(value[tcpInfoBytesReceived:]),
			}, true
		}
		step := (length + unix.RTA_ALIGNTO - 1) &^ (unix.RTA_ALIGNTO - 1)
		if step > len(attrs) {
			break
		}
		attrs = attrs[step:]
	}
	return 0, socketTraffic{}, false
}

// socketOwners finds the process holding each wanted socket inode. A socket
// shared by several processes is credited to the lowest PID, usually the
// parent that opened it.
func socketOwners(wanted map[uint64]socketTraffic) map[uint64]int {
	owners := map[uint64]int{}
	entries, err := os.ReadDir("/proc")
	if err != nil {
		return owners
	}
	for _, entry := range entries {
		pid, err := strconv.Atoi(entry.Name())
		if err != nil {
			continue
		}
		dir := filepath.Join("/proc", entry.Name(), "fd")
		fds, err := os.ReadDir(dir)
		if err != nil {
			continue
		}
		for _, fd := range fds {
			link, err := os.Readlink(filepath.Join(dir, fd.Name()))
			if err != nil {
				continue
			}
			inode, ok := socketInode(link)
			if !ok {
				continue
			}
			if _, want := wanted[inode]; !want {
				continue
			}
			if current, seen := owners[inode]; !seen || pid < current {
				owners[inode] = pid
			}
		}
	}
	return owners
}

func socketInode(link string) (uint64, bool) {
	value, ok := strings.CutPrefix(link, "socket:[")
	if !ok {
		return 0, false
	}
	inode, err := strconv.ParseUint(strings.TrimSuffix(value, "]"), 10, 64)
	return inode, err == nil
}
