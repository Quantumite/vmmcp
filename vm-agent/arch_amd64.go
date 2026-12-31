package main

import (
	"encoding/binary"
	"strings"
)

type amd64Arch struct{ portableArch } //nolint:unused // defaults for methods amd64 does not override

var hostArch Arch = amd64Arch{}

// cpuid runs the CPUID instruction. Implemented in arch_amd64.s.
func cpuid(leaf, subleaf uint32) (eax, ebx, ecx, edx uint32)

// Hypervisor reads the vendor name that x86 hypervisors publish, such as
// KVMKVMKVM, "Microsoft Hv", VMwareVMware, VBoxVBoxVBox or TCGTCGTCGTCG.
func (amd64Arch) Hypervisor() string {
	if _, _, ecx, _ := cpuid(1, 0); ecx&(1<<31) == 0 {
		return "" // not in a VM, or the hypervisor hides
	}
	_, b, c, d := cpuid(0x40000000, 0)
	var name []byte
	for _, r := range []uint32{b, c, d} {
		name = binary.LittleEndian.AppendUint32(name, r)
	}
	return strings.TrimRight(string(name), "\x00")
}
