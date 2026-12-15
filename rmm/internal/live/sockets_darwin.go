package live

import "errors"

// nettop reports each process's bytes in and out over its open flows
// (TCP and UDP), so totals are kept per process.
func readSocketTraffic() (map[string]socketTraffic, error) {
	out, err := command("/usr/bin/nettop", "-P", "-L", "1", "-x", "-J", "bytes_in,bytes_out")
	if err != nil {
		return nil, err
	}
	traffic := parseNettop(out)
	if traffic == nil {
		return nil, errors.New("nettop listed no processes")
	}
	return traffic, nil
}
