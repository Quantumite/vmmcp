package main

import "errors"

// ListenVsock is the place for Hyper-V sockets (AF_HYPERV) in Windows guests.
// A vsock port maps to the service GUID XXXXXXXX-facb-11e6-bd58-64006a7986d3,
// where XXXXXXXX is the port in hex.
func (windowsPlatform) ListenVsock(uint32) (VsockListener, error) {
	return nil, errors.New("vsock is not supported on Windows yet")
}
