#!/usr/bin/env python3

#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""Pack OpenSBI, an S-mode payload, a DTB, and an optional initramfs for FROST.

The low-BRAM shim consumes a fresh-load marker, sets a0 to hart 0 and a1 to the DTB address, then jumps to
fw_jump, built to pass a1 through. DDR offsets from 0x8000_0000 are:

  +0          OpenSBI fw_jump.bin (FW_TEXT_START), at most FW_MAX_BYTES
  +2 MiB      Linux Image or raw S-mode payload (rv64 PMD alignment)
  +D          DTB in a 64 KiB slot, with room for OpenSBI's in-place fixups
  +D+64K      Optional initramfs cpio, bounded by linux,initrd-* properties

  D = align_up(max(16 MiB, 2 MiB + footprint), 2 MiB)

Each supplied binary must be nonempty. Omit --initrd for a boot without one.
The footprint is the Image header's image_size (including bss), or the raw
payload's length unless --payload-footprint specifies a larger runtime span.
With STRICT_KERNEL_RWX, Linux reserves through the next
2 MiB boundary and rejects an overlapping initramfs. The 16 MiB floor preserves
the layout for payloads up to 14 MiB. The DTB slot and initramfs must fit inside
--mem-size (default 64 MiB). One Layout supplies every output address.

--dtb-address places the DTB at a given address instead of D, for a payload
that keeps data of its own at +16 MiB: U-Boot's pre-console buffer is at
0x8100_0000 (CONFIG_PRE_CON_BUF_ADDR), so a U-Boot image takes the board FSBL's
0x8220_0000.

Outputs in --out:
  sw.{mem,txt}      Low-BRAM shim
  sw_ddr.{mem,txt}  Sparse readmemh image and dense JTAG word stream
  frost.{dts,dtb}   Device tree

--nfsroot selects an NFS export (nfsroot_bootargs). With --initrd, use
initramfs-tools' NFS boot, required when the kernel lacks NFS-root support.
--mac replaces local-mac-address; boards on one network need distinct values.
A generated vector tree advertises Zvdot4a8i unless --no-zvdot4a8i or
FROST_VECTOR_DOT4=0 is given.
"""

import argparse
import importlib.util
import os
import re
import struct
import subprocess
import sys
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "sw/common"))
sys.path.insert(1, str(Path(__file__).resolve().parents[4] / "fpga/common"))
from ddr_layout import ddr_data_bytes  # noqa: E402
from zvvm import (
    EXTENSIONS as ZVVM_EXTENSIONS,
    Profile as MatrixProfile,
    publication_policy,
)  # noqa: E402
from bf16 import EXTENSIONS as BF16_EXTENSIONS, Profile as Bf16Profile  # noqa: E402
from vcu118_metadata import (  # noqa: E402
    VCU118_CPU_CLOCK_HZ_CHOICES,
    VCU118_RVY_SCALAR_DEFAULT_CLOCK_FREQ,
    VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES,
    VCU118_RVY_VECTOR_DEFAULT_CLOCK_FREQ,
    VCU118_SCALAR_CLOCK_FREQ,
    VCU118_VECTOR_CLOCK_FREQ as VCU118_VECTOR_CLK_HZ,
    fdt_cpu_isa_info as fdt_cpu_isa_info,
    fdt_node_enabled,
    fdt_nodes,
    verify_dtb_rvy_hybrid,
    verify_dtb_vector_config as verify_dtb_vector_config,
    verify_dtb_vector_properties,
)

# One call each: tests/ci_landing_guard.py refuses a host test that loads a
# file which deletes from sys.path.
sys.path.pop(0)
sys.path.pop(0)

# The scalar build's rated clock; the loader and the tests take it from here.
VCU118_CLK_HZ = VCU118_SCALAR_CLOCK_FREQ

DDR_BASE = 0x8000_0000
FW_OFFSET = 0x0
PAYLOAD_OFFSET = 0x20_0000
# The rv64 kernel's PMD: the Image loads on a PMD boundary, and Linux (with
# STRICT_KERNEL_RWX) reserves it up to the next boundary past its end.
PMD_BYTES = 0x20_0000
# Layout floor for payloads up to 14 MiB, not a Linux or OpenSBI requirement.
DTB_MIN_OFFSET = 0x100_0000
DTB_SLOT_BYTES = 0x1_0000
# The /memory node's size unless --mem-size gives a board's: 64 MiB, the
# simulation DDR model's default size (tests/Makefile DDR_MODEL_BYTES).
MEM_SIZE = 0x400_0000
# Maximum configurable DDR aperture. The board supplies its populated size
# with --mem-size; the selected RTL capacity must be at least that large.
CACHED_REGION_BYTES = 1 << 37

# Leave room after fw_jump.bin for OpenSBI's runtime data, heap, and scratch
# below the payload (the banner's "Firmware Size").
FW_MAX_BYTES = 0x10_0000
# OpenSBI's fdt fixups each open the tree with +1 KiB of headroom; keep the
# slot roomy beyond that.
DTB_GROWTH_BYTES = 0x2000

# Each board's DDR (2 GiB, 1 GiB) less the capability tag table of an RVY
# build, where every access faults (sw/common/ddr_layout.mk).
RVY_MEM_LIMITS = {"vcu118": ddr_data_bytes(2 << 30), "x3": ddr_data_bytes(1 << 30)}

LINUX_IMAGE_MAGIC = b"RISCV\x00\x00\x00"  # header offset 0x30
LINUX_IMAGE_SIZE_OFFSET = 0x10  # u64 image_size (text + bss)

# What the DT advertises: the ISA the core implements, in the spelling both
# OpenSBI and Linux parse. FROST_MARCH_EXTENSIONS in sw/common/common.mk
# selects a subset for bare-metal applications; misa lists single-letter
# extensions in csr_file.sv.
# linux/README.md documents the privileged extensions too.
ISA_BASE = "rv64i"
ISA_EXTENSIONS = (
    "i", "m", "a", "f", "d", "c",
    "zfa", "zfbfmin", "zfh", "zfhmin", "zic64b", "zicbom", "zicbop", "zicboz", "ziccamoa",
    "ziccif", "zicclsm", "ziccrse", "zicntr", "zicond", "zicsr", "zifencei",
    "zihintntl", "zihintpause", "zihpm", "zimop", "za64rs", "zawrs", "zba", "zbb",
    "zbc", "zbkb", "zbkc", "zbkx", "zbs", "zcb", "zcmop", "zkt", "smaia", "smstateen",
    "ssaia", "ssccptr", "sscofpmf", "sscounterenw", "ssnpm", "ssstateen", "sstc", "sstvala",
    "sstvecd", "ssu64xl", "svade", "svinval", "svnapot", "svpbmt", "svvptc",
)  # fmt: skip
# Zicbom block size: cbo.clean, cbo.flush and cbo.inval act on the same
# 64-byte L2 line (riscv_pkg::CboMgmtBlockBytes).
CBOM_BLOCK_BYTES = 64
# Zicboz block size: cbo.zero zeroes one 64-byte L2 line
# (riscv_pkg::CboZeroBlockBytes).
CBOZ_BLOCK_BYTES = 64
# Zicbop block size: the prefetch hints name the same 64-byte block (they
# execute as no-ops).
CBOP_BLOCK_BYTES = 64
# Zvdot4a8i (formerly `Zvqdotq`) covers the packed byte dot products
# (riscv_pkg::VectorDot4). List both names for software that checks either.
DOT4_EXTENSIONS = ("zvdot4a8i", "zvqdotq")
ISA_STRING = "rv64imafdc_zfa_zfbfmin_zfh_zfhmin_zic64b_zicbom_zicbop_zicboz_ziccamoa_ziccif_zicclsm_ziccrse_zicntr_zicond_zicsr_zifencei_zihintntl_zihintpause_zihpm_zimop_za64rs_zawrs_zba_zbb_zbc_zbkb_zbkc_zbkx_zbs_zcb_zcmop_zkt_smaia_smstateen_ssaia_ssccptr_sscofpmf_sscounterenw_ssnpm_ssstateen_sstc_sstvala_sstvecd_ssu64xl_svade_svinval_svnapot_svpbmt_svvptc"

# X3 (VLEN 256) and opt-in VCU118 --vector builds (default VLEN 256, or 128/512
# with --vlen) implement V with ELEN 64 and the same vector sub-extensions
# (Zvfbfmin, Zvfbfwma, Zvfhmin, Zvfh, Zvbb/Zvkb, Zvbc, Zvkned, Zvknha, Zvknhb,
# Zvkg, Zvkt, the NIST aggregates Zvkn, Zvknc and Zvkng, and the
# DOT4_EXTENSIONS names). All supported vector widths implement the Zvvm groups.
# Default VCU118 builds are scalar. Both boards' DDR maps carry an uncached
# alias for Svpbmt, so the boards share the scalar and the vector extension
# lists.
X3_VECTOR_EXTENSIONS = (
    "zvbb", "zvbc", "zvdot4a8i",
    "zve32f", "zve32x", "zve64d", "zve64f", "zve64x",
    "zvfbfmin", "zvfbfwma",
    "zvfh", "zvfhmin",
    "zvkb", "zvkg", "zvkn", "zvknc", "zvkned", "zvkng", "zvknha", "zvknhb",
    "zvkt", "zvqdotq", *ZVVM_EXTENSIONS,
    "zvl32b", "zvl64b", "zvl128b", "zvl256b",
)  # fmt: skip
# VLEN 256 and 512 default to rolling BF16. Select discovery independently of
# the scalar extension list and of any environment overrides at import.
X3_ISA_EXTENSIONS = Bf16Profile.from_env({}, True).device_tree(
    (
        *ISA_EXTENSIONS[:6],
        "v",
        *ISA_EXTENSIONS[6 : ISA_EXTENSIONS.index("smaia")],
        *X3_VECTOR_EXTENSIONS,
        *ISA_EXTENSIONS[ISA_EXTENSIONS.index("smaia") :],
    )
)
X3_ISA_STRING = "rv64imafdcv_" + "_".join(X3_ISA_EXTENSIONS[7:])


def vector_length_extensions(extensions: tuple[str, ...], vlen: int) -> tuple[str, ...]:
    """Name Zvl32b up to Zvl<vlen>b, in place of the VLEN 256 list's Zvl*b names."""
    zvl = [f"zvl{bits}b" for bits in (32, 64, 128, 256, 512, 1024) if bits <= vlen]
    plain = [
        ext for ext in extensions if not (ext.startswith("zvl") and ext.endswith("b"))
    ]
    at = plain.index("smaia")
    return (*plain[:at], *zvl, *plain[at:])


def dot4_built(environ: Mapping[str, str]) -> bool:
    """Read the RTL's FROST_VECTOR_DOT4 build switch, which defaults to 1."""
    value = environ.get("FROST_VECTOR_DOT4", "1")
    if value not in ("0", "1"):
        raise ValueError("FROST_VECTOR_DOT4 must be 0 or 1")
    return value == "1"


def dts_isa_properties(
    vector: bool,
    vlen: int,
    dot4: bool | None = None,
    zvvm: bool | None = None,
    rvy_hybrid: bool = False,
) -> str:
    """Render both ISA properties for the same hardware profile."""
    if dot4 and not vector:
        raise ValueError("--zvdot4a8i requires a vector device tree (--vector)")
    built = dot4_built(os.environ)
    if dot4 and not built:
        raise ValueError("--zvdot4a8i contradicts FROST_VECTOR_DOT4=0")
    extensions = X3_ISA_EXTENSIONS if vector else ISA_EXTENSIONS
    if vector and vlen != 256:
        extensions = vector_length_extensions(extensions, vlen)
    if not (built if dot4 is None else dot4):
        extensions = tuple(ext for ext in extensions if ext not in DOT4_EXTENSIONS)
    matrix = MatrixProfile.from_env(os.environ, vector, vlen)
    published = matrix.advertised(publication_policy(os.environ, zvvm))
    extensions = tuple(
        name for name in extensions if name not in ZVVM_EXTENSIONS or name in published
    )
    extensions = Bf16Profile.from_env(os.environ, vector, vlen=vlen).device_tree(
        extensions
    )
    if rvy_hybrid:
        extensions = rvy_hybrid_extensions(extensions)
        letters = "".join(ext for ext in extensions[1:] if len(ext) == 1)
        names = [ext for ext in extensions if len(ext) > 1]
        isa = "_".join([ISA_BASE + letters, *names])
    else:
        base = 7 if vector else 6
        isa = "rv64" + "".join(extensions[:base]) + "_" + "_".join(extensions[base:])
    extension_list = ",\n\t\t\t\t".join(
        ", ".join(f'"{ext}"' for ext in extensions[i : i + 6])
        for i in range(0, len(extensions), 6)
    )
    return f'\t\t\triscv,isa = "{isa}";\n\t\t\triscv,isa-extensions = {extension_list};'


# Disable IPv6 autoconfiguration traffic, which returns through NIC loopback
# and fails frost_nettest's idle checks. The initramfs needs no IPv6.
DEFAULT_BOOTARGS = "earlycon console=ttyS0 rdinit=/sbin/init ipv6.disable=1"
# The ip= for an NFS root when --ip is not given.
DEFAULT_NFSROOT_IP = "dhcp"
# The NFS root's mount options: NFSv3 over TCP, a hard mount. The kernel's NFS
# root and the klibc nfsmount that initramfs-tools' NFS boot runs both accept
# these names; klibc rejects many of nfs(5)'s (proto=, for one) and any version
# but 2 and 3.
NFSROOT_OPTIONS = "vers=3,tcp,hard"
DEFAULT_MODEL = "FROST RV64 (Sv39, OpenSBI)"
X3_CLK_HZ = 322_265_625
DEFAULT_SHIM_MARCH = "rv64i_zicsr"
DEFAULT_SHIM_MABI = "lp64"

UART_BASE = 0x4000_1000
UART_BAUD = 115200
CLINT_BASE = 0x4001_0000
CLINT_SIZE = 0xC000
APLIC_M_BASE = 0x4400_0000
APLIC_S_BASE = 0x4400_8000
APLIC_DOMAIN_SIZE = 0x8000
# 1 = ns16550, 2 = board pin, 3 = DMA test engine, 4 = NIC, 5 = memory errors
APLIC_NUM_SOURCES = 5
IMSIC_M_BASE = 0x4800_0000
IMSIC_S_BASE = 0x4810_0000
IMSIC_FILE_SIZE = 0x1000
IMSIC_NUM_IDS = 63
# SYSRESET: a 32-bit store of SYSRESET_VALUE (the sifive_test reset code)
# resets the core domain and restarts the boot ROM. OpenSBI serves SBI
# system reset from it through syscon-reboot (soc_top.sv SysResetAddr).
SYSRESET_BASE = 0x4002_F000
SYSRESET_SIZE = 0x1000
SYSRESET_VALUE = 0x7777
# The DMA test engine's register window; no Linux driver binds to it, the
# node only records the device and its APLIC source.
DMA_ENGINE_BASE = 0x4002_0000
DMA_ENGINE_SIZE = 0x100
DMA_ENGINE_APLIC_SOURCE = 3
# The memory error unit's register window: DDR ECC and AXI error reports
# (hw/rtl/cpu_and_mem/memory_error_unit.sv). See frost,memory-error.yaml for
# the binding and linux/frost-memerr for the driver.
MEMORY_ERROR_BASE = 0x4002_1000
MEMORY_ERROR_SIZE = 0x100
MEMORY_ERROR_APLIC_SOURCE = 5
# NIC register window at the end of strongly ordered MMIO (soc_top.sv,
# MmioSizeBytes). See frost,net10g.yaml for the binding, linux/frost-net10g for
# the driver, and hw/rtl/peripherals/nic for the RTL.
NIC_BASE = 0x4003_0000
NIC_SIZE = 0x1000
NIC_APLIC_SOURCE = 4
# Secondary 1G SGMII NIC @ 0x4002_2000, included only in the VCU118 tree.
NIC_1G_BASE = 0x4002_2000
NIC_1G_SIZE = 0x1000
NIC_1G_APLIC_SOURCE = 2
# The default local-mac-address, as DT bytes: locally administered; the driver
# honors it. --mac replaces it.
NIC_MAC_ADDRESS = "02 11 22 33 44 55"
UART_APLIC_SOURCE = 1


def to_words(data: bytes) -> list[str]:
    """Convert bytes to 8-hex-digit little-endian word values (xxd -e style)."""
    if len(data) % 4:
        data += b"\x00" * (4 - len(data) % 4)
    return [
        "{:08x}".format(struct.unpack_from("<I", data, i)[0])
        for i in range(0, len(data), 4)
    ]


def linux_image_size(payload: bytes) -> int | None:
    """Return a Linux Image's header image_size, or None for a raw payload."""
    if len(payload) >= 0x40 and payload[0x30:0x38] == LINUX_IMAGE_MAGIC:
        return struct.unpack_from("<Q", payload, LINUX_IMAGE_SIZE_OFFSET)[0]
    return None


class Layout(NamedTuple):
    """Where the DTB and the initramfs go, as offsets from DDR_BASE."""

    footprint: int  # the payload's size in memory (payload_footprint)
    dtb_offset: int
    initrd_offset: int


def payload_footprint(payload: bytes) -> int:
    """Return the payload's size in memory.

    A Linux Image occupies its header's image_size (text plus bss); a raw
    payload defaults to its length. The caller can increase this bound with
    --payload-footprint to account for non-file-backed runtime state.
    """
    image_size = linux_image_size(payload)
    if image_size is None:
        return len(payload)
    if image_size < len(payload):
        raise ValueError("Linux Image header image_size below the file size")
    return image_size


def plan_layout(footprint: int, dtb_offset: int | None = None) -> Layout:
    """Place the DTB at the first PMD boundary at or above the payload and DTB_MIN_OFFSET.

    dtb_offset (from --dtb-address) places it there instead; check_layout
    still requires it above the payload. The initramfs follows the DTB slot,
    clear of Linux's PMD-rounded reservation.
    """
    if dtb_offset is None:
        lowest = max(DTB_MIN_OFFSET, PAYLOAD_OFFSET + footprint)
        dtb_offset = (lowest + PMD_BYTES - 1) // PMD_BYTES * PMD_BYTES
    return Layout(footprint, dtb_offset, dtb_offset + DTB_SLOT_BYTES)


COMMAND_LINE_SIZE = 1024


def append_bootargs(base: str, extra: str) -> str:
    """Append extra kernel command-line words, rejecting unsafe or oversized lines."""
    if not extra:
        return base
    if any(ch in '"\\' or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in extra):
        raise ValueError(
            "--extra-bootargs contains characters invalid in a device tree string"
        )
    stripped = extra.strip()
    if not stripped:
        return base
    combined = f"{base} {stripped}" if base else stripped
    size = len(combined.encode("utf-8"))
    if size >= COMMAND_LINE_SIZE:
        raise ValueError(
            f"bootargs length {size} reaches COMMAND_LINE_SIZE ({COMMAND_LINE_SIZE})"
        )
    return combined


def nfsroot_bootargs(
    export: str, ip: str | None = None, initramfs: bool = False
) -> str:
    """Return bootargs that mount an NFS export (<server-ip>:/<path>) as root.

    The interface is configured from ip= (dhcp unless given), the export is
    mounted read-write over NFSv3/TCP, and its /sbin/init runs. Without an
    initramfs the kernel does this itself (CONFIG_IP_PNP, CONFIG_ROOT_NFS). With
    one, boot=nfs selects initramfs-tools' NFS boot, whose klibc ipconfig reads
    ip= in the kernel's syntax and whose nfsmount takes the same options.
    """
    boot = "boot=nfs " if initramfs else ""
    return (
        f"earlycon console=ttyS0 {boot}root=/dev/nfs "
        f"nfsroot={export},{NFSROOT_OPTIONS} rw ip={ip or DEFAULT_NFSROOT_IP}"
    )


def mac_address(text: str) -> str:
    """Return a unicast MAC address, aa:bb:cc:dd:ee:ff, as DT bytes.

    The --mac argument type. A multicast or all-zero address is rejected like
    a malformed one: the driver would replace it with a random address.
    """
    octets = text.split(":")
    if len(octets) != 6 or not all(re.fullmatch(r"[0-9A-Fa-f]{2}", o) for o in octets):
        raise argparse.ArgumentTypeError(f"{text!r} is not aa:bb:cc:dd:ee:ff")
    if int(octets[0], 16) & 1:
        raise argparse.ArgumentTypeError(
            f"{text} is a multicast address (low bit of the first octet set)"
        )
    if not any(int(octet, 16) for octet in octets):
        raise argparse.ArgumentTypeError(f"{text} is the all-zero address")
    return " ".join(octets).lower()


def memory_size(text: str) -> int:
    """Return a memory size in bytes: a multiple of 2 MiB within the cached region.

    The --mem-size argument type. check_layout then requires the packed
    regions to fit inside it.
    """
    try:
        size = int(text, 0)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a byte count") from None
    if size <= 0 or size % PMD_BYTES or size > CACHED_REGION_BYTES:
        raise argparse.ArgumentTypeError(
            f"{text} is not a multiple of 2 MiB between 2 MiB and the "
            f"0x{CACHED_REGION_BYTES:x}-byte cached region"
        )
    return size


def dtb_address(text: str) -> int:
    """Return a DTB address: 8-byte aligned, above the payload slot, in DDR.

    The --dtb-address argument type. check_layout then requires the DTB to sit
    above the payload's footprint and inside --mem-size.
    """
    try:
        address = int(text, 0)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not an address") from None
    if (
        address % 8
        or address <= DDR_BASE + PAYLOAD_OFFSET
        or address >= DDR_BASE + CACHED_REGION_BYTES
    ):
        raise argparse.ArgumentTypeError(
            f"{text} is not an 8-byte aligned address above the payload slot at "
            f"0x{DDR_BASE + PAYLOAD_OFFSET:x}"
        )
    return address


def rvy_hybrid_extensions(
    extensions: Sequence[str] = ISA_EXTENSIONS,
) -> tuple[str, ...]:
    """Return the extensions of a board's hybrid build, base extensions first.

    ``extensions`` are those of the integer build with the same vector unit or
    without one. boards/vcu118/dts/gen_device_tree.py describes how the hybrid
    build differs from the integer one.
    """
    path = Path(__file__).resolve().parents[4] / "boards/vcu118/dts/gen_device_tree.py"
    spec = importlib.util.spec_from_file_location("gen_device_tree", path)
    if spec is None or spec.loader is None:
        raise ValueError(f"{path} is missing")
    trees = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = trees
    spec.loader.exec_module(trees)
    (hybrid,) = trees.variant_extension_lines(
        [list(extensions)], trees.VARIANTS["hybrid-linux"]
    )
    return tuple(hybrid)


def extra_image(text: str) -> tuple[Path, int]:
    """Parse the --extra argument, FILE@ADDRESS with a word-aligned DDR address."""
    name, separator, address_text = text.rpartition("@")
    try:
        address = int(address_text, 0)
    except ValueError:
        address = -1
    if not separator or not name or address < DDR_BASE or address % 4:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not FILE@ADDRESS with a word-aligned DDR address"
        )
    return Path(name), address - DDR_BASE


def check_extras(
    layout: Layout, extras: list[tuple[int, bytes]], initrd: bytes | None, mem_size: int
) -> None:
    """Check the --extra images lie above the other images, apart, in memory."""
    end = layout.dtb_offset + DTB_SLOT_BYTES
    if initrd is not None:
        end = layout.initrd_offset + len(initrd)
    for offset, data in extras:
        if offset < end:
            raise ValueError(
                f"--extra image at 0x{DDR_BASE + offset:08x} overlaps the images "
                f"below it, which end at 0x{DDR_BASE + end:08x}"
            )
        end = offset + len(data)
    if extras and end > mem_size:
        raise ValueError(f"--extra images overrun the 0x{mem_size:x} memory node")


def gen_dts(
    *,
    clk_hz: int,
    initrd_range: tuple[int, int] | None,
    bootargs: str,
    model: str,
    mac: str = NIC_MAC_ADDRESS,
    mem_size: int = MEM_SIZE,
    board: str = "x3",
    vector: bool | None = None,
    vlen: int = 256,
    dot4: bool | None = None,
    zvvm: bool | None = None,
    rvy_hybrid: bool = False,
) -> str:
    """Return the FROST device tree source for the OpenSBI + Sv39 boot.

    mac is the NIC's local-mac-address as DT bytes ("02 11 22 33 44 55");
    mem_size is the size of the memory node at DDR_BASE; vector overrides
    whether the CPU node advertises V (default: True for x3, False for vcu118);
    vlen is the vector register length, which bounds the Zvl*b names.
    dot4 selects the DOT4_EXTENSIONS names; None lists them with V unless
    FROST_VECTOR_DOT4=0. The zvvm option selects all or no matrix names.
    With neither override the tree follows the hardware switches. rvy_hybrid
    names the extensions of the RVY hybrid build.
    """
    has_vector = (board == "x3") if vector is None else vector
    if vlen not in (128, 256, 512):
        raise ValueError(f"vlen must be 128, 256 or 512 (got {vlen})")
    if not has_vector and vlen != 256:
        raise ValueError("--vlen requires a vector device tree (--vector)")
    if board == "x3" and vlen != 256:
        raise ValueError("X3 vector device trees require VLEN 256.")
    isa_properties = dts_isa_properties(
        has_vector, vlen, dot4, zvvm, rvy_hybrid=rvy_hybrid
    )
    chosen = [f'\t\tstdout-path = "/soc@0/serial@{UART_BASE:x}:{UART_BAUD}n8";']
    if bootargs:
        chosen.append(f'\t\tbootargs = "{bootargs}";')
    if initrd_range is not None:
        start, end = initrd_range
        chosen.append(
            f"\t\tlinux,initrd-start = <0x{start >> 32:08x} 0x{start & 0xFFFFFFFF:08x}>;"
        )
        chosen.append(
            f"\t\tlinux,initrd-end = <0x{end >> 32:08x} 0x{end & 0xFFFFFFFF:08x}>;"
        )
    chosen_body = "\n".join(chosen)
    mac_octets = mac.split()
    mac_1g_last = (int(mac_octets[-1], 16) + 1) & 0xFF
    if mac_1g_last == 0 and all(int(o, 16) == 0 for o in mac_octets[:-1]):
        mac_1g_last = 1
    mac_1g = " ".join([*mac_octets[:-1], f"{mac_1g_last:02x}"])
    secondary_nic = (
        f"""\t\tethernet@{NIC_1G_BASE:x} {{
\t\t\tcompatible = "frost,net10g";
\t\t\treg = <0x{NIC_1G_BASE:08x} 0x{NIC_1G_SIZE:x}>;
\t\t\tinterrupt-parent = <&aplic_s>;
\t\t\tinterrupts = <{NIC_1G_APLIC_SOURCE} 4>;
\t\t\tdma-coherent;
\t\t\tlocal-mac-address = [{mac_1g}];
\t\t\tclock-frequency = <{clk_hz}>;
\t\t}};
"""
        if board == "vcu118"
        else ""
    )
    vector_pmu = (
        "\t\t\t\t        <0x0 0x20 0xffffffff 0xfffffff0 0x7f8>,\n"
        if has_vector
        else ""
    )
    return f"""/dts-v1/;

/ {{
\t#address-cells = <0x02>;
\t#size-cells = <0x02>;
\tcompatible = "frost,{board}", "frost,rv64", "frost";
\tmodel = "{model}";

\tchosen {{
{chosen_body}
\t}};

\tcpus {{
\t\t#address-cells = <0x01>;
\t\t#size-cells = <0x00>;
\t\ttimebase-frequency = <{clk_hz}>;

\t\tcpu@0 {{
\t\t\tdevice_type = "cpu";
\t\t\treg = <0x00>;
\t\t\tstatus = "okay";
\t\t\tcompatible = "riscv";
\t\t\tmmu-type = "riscv,sv39";
\t\t\triscv,isa-base = "{ISA_BASE}";
{isa_properties}
\t\t\triscv,cbom-block-size = <{CBOM_BLOCK_BYTES}>;
\t\t\triscv,cboz-block-size = <{CBOZ_BLOCK_BYTES}>;
\t\t\triscv,cbop-block-size = <{CBOP_BLOCK_BYTES}>;

\t\t\tcpu0_intc: interrupt-controller {{
\t\t\t\t#interrupt-cells = <0x01>;
\t\t\t\tinterrupt-controller;
\t\t\t\tcompatible = "riscv,cpu-intc";
\t\t\t\tphandle = <0x01>;
\t\t\t}};
\t\t}};
\t}};

\tmemory@{DDR_BASE:x} {{
\t\tdevice_type = "memory";
\t\treg = <0x{DDR_BASE >> 32:08x} 0x{DDR_BASE & 0xFFFFFFFF:08x}
\t\t       0x{mem_size >> 32:08x} 0x{mem_size & 0xFFFFFFFF:08x}>;
\t}};

\tpmu {{
\t\tcompatible = "riscv,pmu";
\t\t/* Fixed events: retired branches, branch mispredictions, L1 ITLB
\t\t * misses, DMMU walk requests, L1D permission misses, SQ capacity
\t\t * stalls, cycles, and retired instructions on counters 3..10.
\t\t * Both translation events include L2 TLB hits. DMMU walk requests
\t\t * miss both the DTLB and its S1 4 KiB cache. Counter N selects its
\t\t * event with mhpmeventN=N, and zero disables it. With Sscofpmf,
\t\t * OpenSBI places cycles and instructions on counters 9 and 10,
\t\t * which overflow and filter by privilege. The fixed counters 0
\t\t * and 2 do neither.
\t\t * Raw translation events: 16 = page-walker busy cycles (counter 8),
\t\t * 17 = SFENCE.VMA and SINVAL.VMA TLB invalidates (counter 7), 18 = CSR-requested TLB
\t\t * invalidates (counter 4). Raw cache refill events: 19 = L1I refills
\t\t * (counter 3), 20 = L2 demand misses, the home's demand line reads
\t\t * from memory (counter 6), 21 = L2 prefetch misses (counter 5); the
\t\t * generic L1-icache-load-misses, LLC-load-misses and
\t\t * LLC-prefetch-misses map to them. They sit above the counter
\t\t * numbers, so no raw selector names two events.
\t\t * Profiling events (PERF_COUNTERS builds; zero otherwise): raw
\t\t * selector 0x100 + i selects profiling counter i's per-cycle event
\t\t * on any counter 3..10 (cpu_ooo/perf/README.md). The generic
\t\t * stalled-cycles-frontend maps to the front-end bubble (0x102) and
\t\t * stalled-cycles-backend to the dispatch stall (0x101);
\t\t * L1-icache-loads to L1I accesses (0x16a), LLC-loads to L2
\t\t * accesses (0x172), and L1-dcache-load-misses to the L1D
\t\t * permission misses of counter 7, which include stores. */
\t\triscv,event-to-mhpmcounters = <0x00000001 0x00000001 0x00000200>,
\t\t\t\t      <0x00000002 0x00000002 0x00000400>,
\t\t\t\t      <0x00000004 0x00000004 0x00000080>,
\t\t\t\t      <0x00000005 0x00000005 0x00000008>,
\t\t\t\t      <0x00000006 0x00000006 0x00000010>,
\t\t\t\t      <0x00010021 0x00010021 0x00000020>,
\t\t\t\t      <0x00010009 0x00010009 0x00000008>,
\t\t\t\t      <0x00010011 0x00010011 0x00000040>,
\t\t\t\t      <0x00010015 0x00010015 0x00000020>,
\t\t\t\t      <0x00000008 0x00000008 0x000007f8>,
\t\t\t\t      <0x00000009 0x00000009 0x000007f8>,
\t\t\t\t      <0x00010001 0x00010001 0x00000080>,
\t\t\t\t      <0x00010008 0x00010008 0x000007f8>,
\t\t\t\t      <0x00010010 0x00010010 0x000007f8>;
\t\triscv,event-to-mhpmevent = <0x00000001 0x00000000 0x00000009>,
\t\t\t\t    <0x00000002 0x00000000 0x0000000a>,
\t\t\t\t    <0x00000004 0x00000000 0x00000007>,
\t\t\t\t    <0x00000005 0x00000000 0x00000003>,
\t\t\t\t    <0x00000006 0x00000000 0x00000004>,
\t\t\t\t    <0x00010021 0x00000000 0x00000005>,
\t\t\t\t    <0x00010009 0x00000000 0x00000013>,
\t\t\t\t    <0x00010011 0x00000000 0x00000014>,
\t\t\t\t    <0x00010015 0x00000000 0x00000015>,
\t\t\t\t    <0x00000008 0x00000000 0x00000102>,
\t\t\t\t    <0x00000009 0x00000000 0x00000101>,
\t\t\t\t    <0x00010001 0x00000000 0x00000007>,
\t\t\t\t    <0x00010008 0x00000000 0x0000016a>,
\t\t\t\t    <0x00010010 0x00000000 0x00000172>;
\t\triscv,raw-event-to-mhpmcounters = <0x0 0x3 0xffffffff 0xffffffff 0x08>,
\t\t\t\t        <0x0 0x4 0xffffffff 0xffffffff 0x10>,
\t\t\t\t        <0x0 0x5 0xffffffff 0xffffffff 0x20>,
\t\t\t\t        <0x0 0x6 0xffffffff 0xffffffff 0x40>,
\t\t\t\t        <0x0 0x7 0xffffffff 0xffffffff 0x80>,
\t\t\t\t        <0x0 0x8 0xffffffff 0xffffffff 0x100>,
\t\t\t\t        <0x0 0x9 0xffffffff 0xffffffff 0x200>,
\t\t\t\t        <0x0 0xa 0xffffffff 0xffffffff 0x400>,
\t\t\t\t        <0x0 0x10 0xffffffff 0xffffffff 0x100>,
\t\t\t\t        <0x0 0x11 0xffffffff 0xffffffff 0x80>,
\t\t\t\t        <0x0 0x12 0xffffffff 0xffffffff 0x10>,
\t\t\t\t        <0x0 0x13 0xffffffff 0xffffffff 0x08>,
\t\t\t\t        <0x0 0x14 0xffffffff 0xffffffff 0x40>,
\t\t\t\t        <0x0 0x15 0xffffffff 0xffffffff 0x20>,
{vector_pmu}\t\t\t\t        <0x0 0x100 0xffffffff 0xffffff00 0x7f8>;
\t}};

\tsoc@0 {{
\t\t#address-cells = <0x01>;
\t\t#size-cells = <0x01>;
\t\tcompatible = "simple-bus";
\t\tranges = <0x00000000 0x00000000 0x00000000 0x80000000>;

\t\tserial@{UART_BASE:x} {{
\t\t\tcompatible = "ns16550a";
\t\t\treg = <0x{UART_BASE:08x} 0x100>;
\t\t\treg-shift = <0x02>;
\t\t\treg-io-width = <0x04>;
\t\t\tclock-frequency = <{clk_hz}>;
\t\t\tcurrent-speed = <{UART_BAUD}>;
\t\t\tinterrupt-parent = <&aplic_s>;
\t\t\tinterrupts = <{UART_APLIC_SOURCE} 4>;
\t\t}};

\t\tclint@{CLINT_BASE:x} {{
\t\t\tcompatible = "sifive,clint0", "riscv,clint0";
\t\t\treg = <0x{CLINT_BASE:08x} 0x{CLINT_SIZE:x}>;
\t\t\tinterrupts-extended = <&cpu0_intc 3 &cpu0_intc 7>;
\t\t}};

\t\timsic_m: interrupt-controller@{IMSIC_M_BASE:x} {{
\t\t\tcompatible = "frost,imsics", "riscv,imsics";
\t\t\treg = <0x{IMSIC_M_BASE:08x} 0x{IMSIC_FILE_SIZE:08x}>;
\t\t\tinterrupt-controller;
\t\t\t#interrupt-cells = <0>;
\t\t\tmsi-controller;
\t\t\t#msi-cells = <0>;
\t\t\tinterrupts-extended = <&cpu0_intc 11>;
\t\t\triscv,num-ids = <{IMSIC_NUM_IDS}>;
\t\t}};

\t\timsic_s: interrupt-controller@{IMSIC_S_BASE:x} {{
\t\t\tcompatible = "frost,imsics", "riscv,imsics";
\t\t\treg = <0x{IMSIC_S_BASE:08x} 0x{IMSIC_FILE_SIZE:08x}>;
\t\t\tinterrupt-controller;
\t\t\t#interrupt-cells = <0>;
\t\t\tmsi-controller;
\t\t\t#msi-cells = <0>;
\t\t\tinterrupts-extended = <&cpu0_intc 9>;
\t\t\triscv,num-ids = <{IMSIC_NUM_IDS}>;
\t\t}};

\t\taplic_m: interrupt-controller@{APLIC_M_BASE:x} {{
\t\t\tcompatible = "frost,aplic", "riscv,aplic";
\t\t\treg = <0x{APLIC_M_BASE:08x} 0x{APLIC_DOMAIN_SIZE:08x}>;
\t\t\t#interrupt-cells = <0x02>;
\t\t\t#address-cells = <0x00>;
\t\t\tinterrupt-controller;
\t\t\triscv,num-sources = <{APLIC_NUM_SOURCES}>;
\t\t\tmsi-parent = <&imsic_m>;
\t\t\triscv,children = <&aplic_s>;
\t\t\triscv,delegation = <&aplic_s 1 {APLIC_NUM_SOURCES}>;
\t\t}};
\t\taplic_s: interrupt-controller@{APLIC_S_BASE:x} {{
\t\t\tcompatible = "frost,aplic", "riscv,aplic";
\t\t\treg = <0x{APLIC_S_BASE:08x} 0x{APLIC_DOMAIN_SIZE:08x}>;
\t\t\t#interrupt-cells = <0x02>;
\t\t\t#address-cells = <0x00>;
\t\t\tinterrupt-controller;
\t\t\triscv,num-sources = <{APLIC_NUM_SOURCES}>;
\t\t\tmsi-parent = <&imsic_s>;
\t\t}};
\t\tdma-test-engine@{DMA_ENGINE_BASE:x} {{
\t\t\tcompatible = "frost,dma-test-engine";
\t\t\treg = <0x{DMA_ENGINE_BASE:08x} 0x{DMA_ENGINE_SIZE:x}>;
\t\t\tinterrupt-parent = <&aplic_s>;
\t\t\tinterrupts = <{DMA_ENGINE_APLIC_SOURCE} 4>;
\t\t}};
\t\tsysreset: syscon@{SYSRESET_BASE:x} {{
\t\t\tcompatible = "frost,sysreset", "syscon";
\t\t\treg = <0x{SYSRESET_BASE:08x} 0x{SYSRESET_SIZE:x}>;
\t\t\treg-io-width = <4>;

\t\t\treboot {{
\t\t\t\tcompatible = "syscon-reboot";
\t\t\t\tregmap = <&sysreset>;
\t\t\t\toffset = <0x0>;
\t\t\t\tvalue = <0x{SYSRESET_VALUE:x}>;
\t\t\t}};
\t\t}};
\t\tmemory-controller@{MEMORY_ERROR_BASE:x} {{
\t\t\tcompatible = "frost,memory-error";
\t\t\treg = <0x{MEMORY_ERROR_BASE:08x} 0x{MEMORY_ERROR_SIZE:x}>;
\t\t\tinterrupt-parent = <&aplic_s>;
\t\t\tinterrupts = <{MEMORY_ERROR_APLIC_SOURCE} 4>;
\t\t}};
\t\tethernet@{NIC_BASE:x} {{
\t\t\tcompatible = "frost,net10g";
\t\t\treg = <0x{NIC_BASE:08x} 0x{NIC_SIZE:x}>;
\t\t\tinterrupt-parent = <&aplic_s>;
\t\t\tinterrupts = <{NIC_APLIC_SOURCE} 4>;
\t\t\tdma-coherent;
\t\t\tlocal-mac-address = [{mac}];
\t\t\tclock-frequency = <{clk_hz}>;
\t\t}};
{secondary_nic}\t}};
}};
"""


def _fdt_uint(data: bytes) -> int | None:
    """Decode a big-endian 32-bit or 64-bit FDT integer property."""
    if len(data) == 4:
        return struct.unpack(">I", data)[0]
    if len(data) == 8:
        return struct.unpack(">Q", data)[0]
    return None


def dtb_memory_size(dtb: bytes, limit: int) -> int:
    """Validate the single contiguous FROST DDR bank and return its usable size."""
    nodes = fdt_nodes(dtb)

    # The firmware layout reserves the pinned one-hart OpenSBI defaults.
    # An arbitrary heap override can grow past the fixed S-mode entry.
    for props in nodes.values():
        if "heap-size" in props and b"opensbi,config" in props.get(
            "compatible", b""
        ).split(b"\0"):
            raise ValueError("unsupported OpenSBI heap-size override in DTB")

    banks = [
        props
        for path, props in nodes.items()
        if len(path) == 2
        and (
            path[1].split("@")[0] == "memory" or props.get("device_type") == b"memory\0"
        )
    ]
    if (
        len(banks) != 1
        or banks[0].get("device_type") != b"memory\0"
        or not fdt_node_enabled(banks[0])
    ):
        raise ValueError("DTB must describe one enabled memory bank")
    root = nodes.get(("",), {})
    address_cells = int.from_bytes(root.get("#address-cells", b"\x02"), "big")
    size_cells = int.from_bytes(root.get("#size-cells", b"\x01"), "big")
    reg = banks[0].get("reg", b"")
    if (
        address_cells not in (1, 2)
        or size_cells not in (1, 2)
        or len(reg) != 4 * (address_cells + size_cells)
    ):
        raise ValueError("DTB memory reg must describe one address/size pair")
    base = int.from_bytes(reg[: 4 * address_cells], "big")
    size = int.from_bytes(reg[4 * address_cells :], "big")
    if base != DDR_BASE or not 0 < size <= limit:
        raise ValueError(
            f"DTB memory {base:#x}+{size:#x} outside DDR {DDR_BASE:#x}+{limit:#x}"
        )
    initrd = fdt_chosen_initrd_range(dtb)
    if initrd is not None and not base <= initrd[0] < initrd[1] <= base + size:
        raise ValueError("DTB initrd range outside memory bank")
    return size


def verify_dtb_below_tag_table(
    dtb: bytes, isa: set[str], board: str, source: str
) -> None:
    """Refuse a capability design's tree whose memory reaches the tag table.

    ``isa`` holds the tree's extensions: a tree naming "y" or "zyhybrid" is for
    a design with RVY, which keeps its capability tags at the top of DDR.
    """
    if not isa & {"y", "zyhybrid"}:
        return
    try:
        dtb_memory_size(dtb, RVY_MEM_LIMITS[board])
    except ValueError as error:
        raise ValueError(
            f"{source}: a design with RVY keeps its capability tags at the top "
            f"of DDR: {error}"
        ) from error


def check_prebuilt_memory(path: Path, dtb: bytes, limit: int) -> int:
    """Check the preloaded words and initrd and return the usable DDR size."""
    size = dtb_memory_size(dtb, limit)
    end = 0
    # The archive is the last packed region. Track the start of the final
    # contiguous run of words, allowing holes before the archive.
    run_start = 0
    for offset, words in _image_lines(path):
        if offset > end:
            run_start = offset
        end = offset + 4 * len(words)
        if end > size:
            break
    if end > size:
        raise ValueError(f"{path}: preloaded image exceeds the DTB memory bank")
    initrd = fdt_chosen_initrd_range(dtb)
    if initrd and ((initrd[1] - DDR_BASE + 3) & ~3) != end:
        raise ValueError(f"{path}: preloaded image disagrees with the DTB initrd end")
    if initrd and DDR_BASE + run_start > initrd[0]:
        raise ValueError(f"{path}: missing preloaded words in the DTB initrd range")
    return size


def _image_lines(path: Path) -> Iterator[tuple[int, list[str]]]:
    """Yield byte offsets and words from either packed image format."""
    offset = 0
    with path.open(encoding="ascii") as stream:
        for line in stream:
            words = line.split()
            if not words:
                continue
            if words[0].startswith("@") and path.suffix == ".mem":
                base = int(words[0][1:], 16) * 4
                if base < offset or len(words) != 1:
                    raise ValueError(f"{path}: invalid or overlapping word address")
                offset = base
            else:
                if path.suffix == ".txt" and len(words) != 1:
                    raise ValueError(f"{path}: expected one JTAG word per line")
                yield offset, words
                offset += 4 * len(words)


def _signed(value: int, bits: int) -> int:
    sign = 1 << (bits - 1)
    return (value & (sign - 1)) - (value & sign)


def _word_bytes(word: str, path: Path) -> bytes:
    try:
        return int(word, 16).to_bytes(4, "little")
    except (ValueError, OverflowError) as error:
        raise ValueError(f"{path}: invalid 32-bit word {word!r}") from error


def _shim_immediate(insns: list[int], index: int, rd: int) -> tuple[int, int]:
    """Decode the assembler's `li` expansion for one register."""
    value = None
    while index < len(insns):
        insn = insns[index]
        if (insn >> 7) & 31 != rd:
            break
        if insn & 3 != 3:
            op = insn & 0xE003
            imm = ((insn >> 2) & 31) | ((insn >> 7) & 32)
            if op == 0x4001:  # c.li
                value = _signed(imm, 6)
            elif op == 0x6001:  # c.lui
                value = _signed(imm, 6) << 12
            elif value is not None and op == 0x0002:  # c.slli
                value <<= imm
            elif value is not None and op in (0x0001, 0x2001):  # c.addi / c.addiw
                value += _signed(imm, 6)
                if op == 0x2001:
                    value = _signed(value, 32)
            else:
                break
        else:
            op = insn & 0x707F
            rs1 = (insn >> 15) & 31
            if insn & 0x7F == 0x37:  # lui
                value = _signed(insn & 0xFFFFF000, 32)
            elif op in (0x13, 0x1B) and (rs1 == 0 or (rs1 == rd and value is not None)):
                value = ((value or 0) if rs1 == rd else 0) + _signed(insn >> 20, 12)
                if op == 0x1B:  # addiw
                    value = _signed(value, 32)
            elif op == 0x1013 and rs1 == rd and value is not None and insn >> 26 == 0:
                value <<= (insn >> 20) & 63  # slli
            else:
                break
        index += 1
    if value is None:
        raise ValueError("missing immediate in boot shim")
    return value & ((1 << 64) - 1), index


def _shim_dtb_offset(shim_path: Path) -> int:
    """Read a1 from the packer's RV64 shim, including older shims without a reload guard."""
    code = bytearray()
    for offset, words in _image_lines(shim_path):
        if offset != len(code):
            break
        code.extend(b"".join(_word_bytes(word, shim_path) for word in words))
        if len(code) >= 128:
            break
    insns = []
    pos = 0
    while pos + 2 <= len(code):
        width = 4 if code[pos] & 3 == 3 else 2
        if pos + width > len(code):
            break
        insns.append(int.from_bytes(code[pos : pos + width], "little"))
        pos += width

    # lla t1, fresh_load; lw t2, 0(t1); beqz t2, reload_required;
    # sw zero, 0(t1); fence rw,rw. The address and branch displacements vary.
    guard = (
        (0x00000FFF, 0x00000317),
        (0x000FFFFF, 0x00030313),
        (0xFFFFFFFF, 0x00032383),
        (0x01FFF07F, 0x00038063),
        (0xFFFFFFFF, 0x00032023),
        (0xFFFFFFFF, 0x0330000F),
    )
    index = 0
    if len(insns) > len(guard) and all(
        word & mask == opcode
        for word, (mask, opcode) in zip(insns, guard, strict=False)
    ):
        index = len(guard)
    try:
        if insns[index] not in (0x00000513, 0x4501):  # li a0, 0
            raise ValueError("missing hart ID")
        address, index = _shim_immediate(insns, index + 1, 11)  # a1
        entry, index = _shim_immediate(insns, index, 5)  # t0
        if entry != DDR_BASE + FW_OFFSET or insns[index] not in (0x00028067, 0x8282):
            raise ValueError("missing jump to OpenSBI")
    except (IndexError, ValueError) as error:
        raise ValueError(
            f"{shim_path}: unrecognized FROST boot shim: {error}"
        ) from error
    offset = address - DDR_BASE
    if offset < DTB_MIN_OFFSET or offset % PMD_BYTES:
        raise ValueError(f"{shim_path}: invalid DTB address {address:#x}")
    return offset


def read_prebuilt_dtb(path: Path, mem_limit: int) -> bytes:
    """Read and validate the DTB at the address passed by the matching BRAM shim."""
    shim_path = path.with_name(f"sw{path.suffix}")
    if not shim_path.is_file():
        raise ValueError(f"{path}: missing BRAM shim {shim_path}")
    start = _shim_dtb_offset(shim_path)
    if start + DTB_SLOT_BYTES > mem_limit:
        raise ValueError(f"{path}: shim DTB slot exceeds DDR")
    data = bytearray()
    length = None
    # The shim jumps to firmware and OpenSBI jumps to the payload. A
    # sparse image can hold the correct DTB while skipping either entry.
    end = 0
    for offset, words in _image_lines(path):
        if offset > end:
            for name, entry in (("firmware", FW_OFFSET), ("payload", PAYLOAD_OFFSET)):
                if end <= entry < offset:
                    raise ValueError(f"{path}: missing {name} entry word")
        end = offset + 4 * len(words)
        if end <= start:
            continue
        if offset > start + len(data):
            break
        for word in words[max((start - offset) // 4, 0) :]:
            data.extend(_word_bytes(word, path))
            if len(data) == 8:
                magic, length = struct.unpack(">II", data)
                if (
                    magic != 0xD00DFEED
                    or not 40 <= length <= DTB_SLOT_BYTES - DTB_GROWTH_BYTES
                ):
                    raise ValueError(
                        f"{path}: no valid DTB at shim address {DDR_BASE + start:#x}"
                    )
            if length is not None and len(data) >= length:
                dtb = bytes(data[:length])
                if start + DTB_SLOT_BYTES > check_prebuilt_memory(path, dtb, mem_limit):
                    raise ValueError(
                        f"{path}: shim DTB slot exceeds the DTB memory bank"
                    )
                initrd = fdt_chosen_initrd_range(dtb)
                if initrd and initrd[0] != DDR_BASE + start + DTB_SLOT_BYTES:
                    raise ValueError(f"{path}: initrd must start after the DTB slot")
                return dtb
    raise ValueError(
        f"{path}: missing or truncated DTB at shim address {DDR_BASE + start:#x}"
    )


def fdt_chosen_initrd_range(dtb: bytes) -> tuple[int, int] | None:
    """Return ``(start, end)`` from ``/chosen`` initrd properties, or None.

    Validates the FDT header and bounds before walking the structure block.
    """
    chosen = fdt_nodes(dtb).get(("", "chosen"), {})
    bounds = {
        name: _fdt_uint(chosen[name])
        for name in ("linux,initrd-start", "linux,initrd-end")
        if name in chosen
    }
    if not bounds:
        return None
    if len(bounds) != 2:
        raise ValueError("incomplete DTB linux,initrd range")
    start, end = bounds["linux,initrd-start"], bounds["linux,initrd-end"]
    if start is None or end is None:
        raise ValueError("invalid DTB linux,initrd range")
    return start, end


def validate_platform_dtb(
    dtb: bytes,
    *,
    board: str,
    vector: bool,
    vlen: int,
    clk_hz: int,
    mem_limit: int,
    source: str,
    dot4: bool | None = None,
    zvvm: bool | None = None,
    matrix: MatrixProfile | None = None,
    rvy_hybrid: bool = False,
    rvy_purecap: bool = False,
) -> int:
    """Check the platform, DDR limit and vector extension claims.

    The design is one of three: rvy_hybrid requires the extensions of the RVY
    hybrid design ("y" with "zyhybrid"), rvy_purecap those of the purecap-only
    RVY design ("y" without "zyhybrid"), and with neither the tree must be that
    of a design without capabilities (neither name).

    dot4 True requires a DOT4_EXTENSIONS name in each ISA property present
    and False requires neither name. None accepts both outcomes, except that
    FROST_VECTOR_DOT4=0 requires neither name. Each present ISA property must
    also match the qualified BF16 extensions and omit disabled Zvfh.
    When Svpbmt identifies an unnamed platform, the ISA properties must agree.
    """
    if rvy_hybrid and rvy_purecap:
        raise ValueError("rvy_hybrid and rvy_purecap name two different designs")
    isa_properties = verify_dtb_vector_properties(
        dtb,
        expected_vector=vector,
        expected_vlen=vlen,
        source=source,
        matrix=matrix
        or MatrixProfile.from_env(os.environ, vector, vlen if vector else 256),
        zvvm_policy=publication_policy(os.environ, zvvm),
    )
    built = dot4_built(os.environ)
    if dot4 and not built:
        raise ValueError("--zvdot4a8i contradicts FROST_VECTOR_DOT4=0")
    claim = dot4 if built else False
    if claim is not None:
        for name, tokens in isa_properties.items():
            if any(ext in tokens for ext in DOT4_EXTENSIONS) != claim:
                if dot4 is None:
                    raise ValueError(
                        f"{source}: DTB {name} advertises disabled Zvdot4a8i"
                    )
                flag = "--zvdot4a8i" if dot4 else "--no-zvdot4a8i"
                raise ValueError(f"{source}: DTB {name} does not match {flag}")
    profile = Bf16Profile.from_env(os.environ, vector, vlen=vlen)
    expected_bf16 = set(profile.published)
    for name, tokens in isa_properties.items():
        if tokens.intersection(BF16_EXTENSIONS) != expected_bf16:
            raise ValueError(
                f"{source}: DTB {name} BF16 extensions disagree with the qualified build"
            )
        if not profile.half and "zvfh" in tokens:
            raise ValueError(f"{source}: DTB {name} advertises disabled Zvfh")
    # Before the clocks: a tree of another design also has that design's clock.
    for tokens in isa_properties.values():
        verify_dtb_rvy_hybrid(tokens, rvy_hybrid, source, rvy=rvy_hybrid or rvy_purecap)
    nodes = fdt_nodes(dtb)
    compatibles = nodes[("",)].get("compatible", b"").split(b"\0")
    targets = {name for name in (b"frost,x3", b"frost,vcu118") if name in compatibles}
    vcu118_devices = False
    clocked = {}
    for path, props in nodes.items():
        if not all(
            fdt_node_enabled(nodes[path[:depth]]) for depth in range(1, len(path) + 1)
        ):
            continue
        names = props.get("compatible", b"").split(b"\0")
        if b"frost,boot-spi" in names:
            vcu118_devices = True
        if b"frost,net10g" in names and len(path) > 1:
            parent = nodes[path[:-1]]
            cells = int.from_bytes(parent.get("#address-cells", b"\0\0\0\2"), "big")
            if cells in (1, 2):
                address = props.get("reg", b"")[: 4 * cells]
                vcu118_devices |= int.from_bytes(address, "big") == NIC_1G_BASE
        if any(
            name in names for name in (b"ns16550a", b"frost,net10g", b"frost,boot-spi")
        ):
            clocked["/".join(path)] = props.get("clock-frequency")

    # Trees released before the board-specific compatible identify their
    # platform through either an enabled RJ45 NIC or an enabled boot SPI
    # (VCU118), or through Svpbmt without those devices (X3).
    target = f"frost,{board}".encode()
    if targets:
        matches_board = targets == {target}
    elif vcu118_devices:
        matches_board = board == "vcu118"
    else:
        svpbmt_claims = {"svpbmt" in tokens for tokens in isa_properties.values()}
        if len(svpbmt_claims) > 1:
            raise ValueError(f"{source}: DTB ISA properties disagree on Svpbmt")
        matches_board = board == "x3" and any(svpbmt_claims)
    if not matches_board or (board == "x3" and vcu118_devices):
        label = "VCU118" if board == "vcu118" else "X3"
        raise ValueError(f"{source}: DTB platform does not match {label}")
    timebase = nodes.get(("", "cpus"), {}).get("timebase-frequency", b"")
    if len(timebase) != 4 or _fdt_uint(timebase) != clk_hz:
        raise ValueError(f"{source}: /cpus timebase-frequency must be {clk_hz} Hz")
    for path, clock in clocked.items():
        if clock is None or len(clock) != 4 or _fdt_uint(clock) != clk_hz:
            raise ValueError(f"{source}: {path} clock-frequency must be {clk_hz} Hz")
    return dtb_memory_size(dtb, mem_limit)


def load_dtb(
    dtb_path: Path,
    initrd_range: tuple[int, int] | None,
) -> bytes:
    """Load a supplied DTB and check its chosen initrd range."""
    dtb = dtb_path.read_bytes()
    chosen_initrd = fdt_chosen_initrd_range(dtb)
    if chosen_initrd != initrd_range:
        raise ValueError(
            f"{dtb_path}: /chosen linux,initrd range {chosen_initrd} does not match "
            f"packed initrd range {initrd_range}"
        )
    return dtb


def compile_dtb(dts: str, out_dir: Path, dtc: str) -> bytes:
    """Write frost.dts, compile it with dtc, and return the DTB bytes."""
    dts_path = out_dir / "frost.dts"
    dtb_path = out_dir / "frost.dtb"
    dts_path.write_text(dts)
    subprocess.run(
        [dtc, "-I", "dts", "-O", "dtb", "-o", str(dtb_path), str(dts_path)], check=True
    )
    return dtb_path.read_bytes()


def build_shim(
    out_dir: Path, layout: Layout, cross: str, march: str, mabi: str
) -> bytes:
    """Assemble the low-BRAM boot shim and return its raw bytes."""
    src = out_dir / "frost_boot_shim.S"
    src.write_text(
        ".section .text\n.globl _start\n_start:\n"
        # BRAM stores survive SYSRESET and ndmreset. Consume this word in
        # data BRAM before firmware can modify its in-place DDR image.
        "    lla  t1, fresh_load\n"
        "    lw   t2, 0(t1)\n"
        "    beqz t2, reload_required\n"
        "    sw   zero, 0(t1)\n"
        "    fence rw, rw\n"
        "    li   a0, 0\n"  # boot hart id (FROST is single-hart)
        f"    li   a1, 0x{DDR_BASE + layout.dtb_offset:08x}\n"  # a1 = DTB physical address
        f"    li   t0, 0x{DDR_BASE + FW_OFFSET:08x}\n"  # OpenSBI fw_jump entry
        "    jr   t0\n"
        "reload_required:\n"
        "    li   t0, 0x40000000\n"
        "    lla  t1, message\n"
        "1:  lbu  t2, 0(t1)\n"
        "    beqz t2, 3f\n"
        "2:  lw   t3, 40(t0)\n"
        "    andi t3, t3, 1\n"
        "    beqz t3, 2b\n"
        "    sb   t2, 0(t0)\n"
        "    addi t1, t1, 1\n"
        "    j    1b\n"
        "3:  j    3b\n"
        "    .balign 4\n"
        "fresh_load: .word 1\n"
        'message: .asciz "Reload BRAM and DDR\\n"\n'
        "    .balign 4\n"
    )
    elf = out_dir / "shim.elf"
    binf = out_dir / "shim.bin"
    cmd = [cross + "gcc"]
    if march:
        cmd.append("-march=" + march)
    if mabi:
        cmd.append("-mabi=" + mabi)
    # -static -no-pie: a Linux-targeted toolchain (Buildroot's, for one)
    # defaults to a dynamic PIE link; the shim is a bare binary linked at 0.
    cmd += ["-nostdlib", "-static", "-no-pie", "-Wl,-Ttext=0", "-o", str(elf), str(src)]
    subprocess.run(cmd, check=True)
    subprocess.run([cross + "objcopy", "-O", "binary", str(elf), str(binf)], check=True)
    return binf.read_bytes()


def check_layout(
    layout: Layout,
    firmware: bytes,
    dtb: bytes,
    initrd: bytes | None,
    mem_size: int = MEM_SIZE,
    board: str = "x3",
) -> None:
    """Check every region is ordered, fits its slot and ends inside memory.

    mem_size is the memory node's size, the bound for the DTB slot and the
    initramfs.
    """
    if not firmware or not layout.footprint:
        raise ValueError("firmware and payload must be nonempty")
    if len(firmware) > FW_MAX_BYTES:
        raise ValueError(
            f"firmware is 0x{len(firmware):x} bytes; the slot below the payload holds "
            f"0x{FW_MAX_BYTES:x} plus OpenSBI's runtime regions"
        )
    if PAYLOAD_OFFSET + layout.footprint > layout.dtb_offset:
        raise ValueError(
            f"payload footprint 0x{layout.footprint:x} at +0x{PAYLOAD_OFFSET:x} overruns "
            f"the DTB slot at +0x{layout.dtb_offset:x}"
        )
    if len(dtb) + DTB_GROWTH_BYTES > DTB_SLOT_BYTES:
        raise ValueError(
            f"DTB is 0x{len(dtb):x} bytes; the slot holds 0x{DTB_SLOT_BYTES:x} minus "
            f"0x{DTB_GROWTH_BYTES:x} of fixup growth"
        )
    if layout.dtb_offset + DTB_SLOT_BYTES > mem_size:
        raise ValueError(
            f"DTB slot at +0x{layout.dtb_offset:x}, above a payload footprint of "
            f"0x{layout.footprint:x}, overruns the 0x{mem_size:x} memory node (its "
            "size is --mem-size)"
        )
    if initrd is not None:
        if layout.initrd_offset + len(initrd) > mem_size:
            raise ValueError(
                f"initramfs 0x{len(initrd):x} bytes at +0x{layout.initrd_offset:x} "
                f"overruns the 0x{mem_size:x} memory node (its size is --mem-size)"
            )


def write_images(
    out_dir: Path,
    layout: Layout,
    shim: bytes,
    firmware: bytes,
    payload: bytes,
    dtb: bytes,
    initrd: bytes | None,
    extras: Sequence[tuple[int, bytes]] = (),
) -> int:
    """Write sw.{mem,txt} and sw_ddr.{mem,txt}; return the dense word count."""
    sw = to_words(shim)
    (out_dir / "sw.mem").write_text("@00000000\n" + "\n".join(sw) + "\n")
    (out_dir / "sw.txt").write_text("\n".join(sw) + "\n")

    regions = [(FW_OFFSET, to_words(firmware)), (PAYLOAD_OFFSET, to_words(payload)),
               (layout.dtb_offset, to_words(dtb))]  # fmt: skip
    if initrd is not None:
        regions.append((layout.initrd_offset, to_words(initrd)))
    regions.extend((offset, to_words(data)) for offset, data in extras)

    with (out_dir / "sw_ddr.mem").open("w") as f:
        for offset, words in regions:
            f.write(f"@{offset // 4:08x}\n" + "\n".join(words) + "\n")

    dense: list[str] = []
    for offset, words in regions:
        if offset // 4 < len(dense):
            raise ValueError("regions must not overlap")
        dense.extend(["00000000"] * (offset // 4 - len(dense)))
        dense.extend(words)
    (out_dir / "sw_ddr.txt").write_text("\n".join(dense) + "\n")
    return len(dense)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse options, using environment defaults for the Buildroot post-image hook."""
    env = os.environ.get
    parser = argparse.ArgumentParser(description="Pack a FROST OpenSBI boot image.")
    parser.add_argument("--firmware", default=env("FROST_FIRMWARE"), help="fw_jump.bin")
    parser.add_argument(
        "--payload", default=env("FROST_IMAGE"), help="Linux Image or raw S-mode binary"
    )
    parser.add_argument(
        "--payload-footprint",
        type=lambda value: int(value, 0),
        help="live payload bytes including BSS and stack, default to Image header or raw file size",
    )
    parser.add_argument(
        "--firmware-footprint",
        type=lambda value: int(value, 0),
        help="live firmware bytes including BSS, per-hart regions and heap",
    )
    parser.add_argument(
        "--initrd", default=env("FROST_INITRD"), help="initramfs cpio (optional)"
    )
    parser.add_argument(
        "--out", default=env("FROST_OUTDIR", "."), help="output directory"
    )
    parser.add_argument("--cross", default=env("FROST_CROSS_COMPILE", "riscv64-linux-"))
    parser.add_argument("--dtc", default=env("FROST_DTC", "dtc"))
    parser.add_argument(
        "--clk",
        type=int,
        default=env("FPGA_CPU_CLK_FREQ") or None,
        help="CPU clock in Hz (defaults to FPGA_CPU_CLK_FREQ, or else to the clock "
        "build.py takes for the selected board and design)",
    )
    root = parser.add_mutually_exclusive_group()
    root.add_argument(
        "--bootargs", default=DEFAULT_BOOTARGS, help='kernel command line ("" for none)'
    )
    root.add_argument(
        "--nfsroot",
        metavar="SERVER_IP:/PATH",
        help="boot from this NFS export (sets the bootargs): the kernel mounts it, "
        "or with --initrd the initramfs (initramfs-tools' boot=nfs)",
    )
    parser.add_argument(
        "--extra-bootargs",
        default="",
        help="extra kernel command-line words appended to generated bootargs",
    )
    parser.add_argument(
        "--ip",
        help="ip= for --nfsroot, in the kernel's syntax "
        f"(default: {DEFAULT_NFSROOT_IP})",
    )
    parser.add_argument(
        "--mac",
        type=mac_address,
        help="the NIC's local-mac-address, aa:bb:cc:dd:ee:ff "
        f"(default: {NIC_MAC_ADDRESS.replace(' ', ':')})",
    )
    parser.add_argument(
        "--mem-size",
        type=memory_size,
        default=MEM_SIZE,
        help="bytes of memory to advertise at the DDR base, a multiple of 2 MiB "
        f"(default: 0x{MEM_SIZE:x}, the simulation DDR model's size)",
    )
    parser.add_argument(
        "--dtb-address",
        type=dtb_address,
        help="place the DTB here instead of the first 2 MiB boundary at or above "
        f"+0x{DTB_MIN_OFFSET:x} and the payload (a U-Boot payload takes 0x82200000)",
    )
    parser.add_argument(
        "--extra",
        type=extra_image,
        action="append",
        default=[],
        metavar="FILE@ADDRESS",
        help="preload one more image, above all the others (repeatable): a kernel "
        "and an initramfs for a U-Boot payload to start",
    )
    parser.add_argument("--board", choices=("x3", "vcu118"), default="x3")
    parser.add_argument(
        "--vector",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="advertise the V extension in the generated device tree "
        "(default: on for x3, off for vcu118)",
    )
    parser.add_argument(
        "--vlen",
        type=int,
        choices=(128, 256, 512),
        default=None,
        help="vector register length in bits; names Zvl*b up to it (default: 256)",
    )
    parser.add_argument(
        "--zvvm",
        action=argparse.BooleanOptionalAction,
        help="Require all or none of the six matrix extensions. By default generate "
        "the implemented groups and accept consistent subsets in supplied trees.",
    )
    parser.add_argument(
        "--zvdot4a8i",
        "--zvqdotq",
        action=argparse.BooleanOptionalAction,
        dest="dot4",
        default=None,
        help="advertise Zvdot4a8i packed byte dot products under both names "
        "(zvdot4a8i and zvqdotq) with V "
        "(default: on unless FROST_VECTOR_DOT4=0). With --dtb, check the supplied "
        "ISA if a flag is given; without one, FROST_VECTOR_DOT4=0 rejects a tree "
        "that lists either name",
    )
    design = parser.add_mutually_exclusive_group()
    design.add_argument(
        "--rvy-hybrid",
        action="store_true",
        help="advertise the extensions of the RVY hybrid build "
        "(build.py --rvy --rvy-hybrid) in the generated device tree, or "
        "require them of --dtb",
    )
    design.add_argument(
        "--rvy-purecap",
        action="store_true",
        help="require of --dtb the extensions of the purecap-only RVY build "
        "(build.py --rvy --no-rvy-hybrid); the packer writes no tree for it, "
        "so --dtb is required",
    )
    parser.add_argument(
        "--simulation",
        action="store_true",
        help="accept a --clk that no bitstream of the board has",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument(
        "--dtb",
        help="compiled device tree blob (.dtb) to pack instead of generating one",
    )
    parser.add_argument(
        "--shim-march", default=env("FROST_SHIM_MARCH", DEFAULT_SHIM_MARCH)
    )
    parser.add_argument(
        "--shim-mabi", default=env("FROST_SHIM_MABI", DEFAULT_SHIM_MABI)
    )
    args = parser.parse_args(argv)
    if not args.firmware or not args.payload:
        parser.error(
            "--firmware and --payload are required (or FROST_FIRMWARE / FROST_IMAGE)"
        )
    if args.nfsroot is not None:
        if ":/" not in args.nfsroot:
            parser.error("--nfsroot takes <server-ip>:/<path>")
        args.bootargs = nfsroot_bootargs(args.nfsroot, args.ip, bool(args.initrd))
    elif args.ip is not None:
        parser.error("--ip applies only with --nfsroot")
    if args.extra_bootargs:
        if args.dtb:
            parser.error("--extra-bootargs cannot be used with --dtb")
        try:
            args.bootargs = append_bootargs(args.bootargs, args.extra_bootargs)
        except ValueError as error:
            parser.error(str(error))
    if args.vector is None:
        args.vector = args.board == "x3"
    try:
        args.zvvm = publication_policy(os.environ, args.zvvm)
        MatrixProfile.from_env(os.environ, args.vector, args.vlen or 256).advertised(
            args.zvvm
        )
    except ValueError as error:
        parser.error(str(error))
    if args.dot4 and not args.vector:
        parser.error("--zvdot4a8i requires a vector device tree (--vector)")
    try:
        built = dot4_built(os.environ)
    except ValueError as error:
        parser.error(str(error))
    if args.dot4 and not built:
        parser.error("--zvdot4a8i contradicts FROST_VECTOR_DOT4=0")
    if args.vlen is not None:
        if not args.vector:
            parser.error("--vlen requires a vector device tree (--vector)")
        if args.board == "x3" and args.vlen != 256:
            parser.error("X3 vector device trees require VLEN 256.")
    args.vlen = 256 if args.vlen is None else args.vlen
    if args.rvy_purecap and not args.dtb:
        parser.error(
            "--rvy-purecap checks a tree given with --dtb; the packer writes none "
            "for the purecap-only design"
        )
    rvy = args.rvy_hybrid or args.rvy_purecap
    if rvy:
        if args.mem_size > RVY_MEM_LIMITS[args.board]:
            flag = "--rvy-hybrid" if args.rvy_hybrid else "--rvy-purecap"
            parser.error(
                f"{flag}: memory must end below the capability tag table: "
                f"--mem-size at most 0x{RVY_MEM_LIMITS[args.board]:x}"
            )
    if args.board == "vcu118":
        clocks = VCU118_CPU_CLOCK_HZ_CHOICES
        # Without --clk the tree gets the clock build.py takes for the design.
        default_clock = (
            VCU118_RVY_SCALAR_DEFAULT_CLOCK_FREQ if rvy else VCU118_SCALAR_CLOCK_FREQ
        )
        if args.vector:
            # Another clock needs an RVY build (build.py --cpu-clock-hz).
            clocks = (
                VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES if rvy else (VCU118_VECTOR_CLK_HZ,)
            )
            default_clock = (
                VCU118_RVY_VECTOR_DEFAULT_CLOCK_FREQ if rvy else VCU118_VECTOR_CLK_HZ
            )
        if args.clk is None:
            args.clk = default_clock
        elif args.clk not in clocks and not args.simulation:
            profile = "vector" if args.vector else "scalar"
            parser.error(
                f"VCU118 {profile} requires a CPU clock of "
                f"{' or '.join(str(clock) for clock in clocks)} Hz (got {args.clk})"
            )
    elif args.clk is None:
        args.clk = X3_CLK_HZ
    if not 0 < args.clk < (1 << 32):
        parser.error("--clk must be a positive 32-bit frequency in Hz")
    return args


def main(argv: list[str] | None = None) -> int:
    """Pack the images and print the layout."""
    args = parse_args(argv)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    firmware = Path(args.firmware).read_bytes()
    payload = Path(args.payload).read_bytes()
    initrd = Path(args.initrd).read_bytes() if args.initrd else None
    if not firmware or not payload:
        raise ValueError("firmware and payload must be nonempty")
    if initrd == b"":
        raise ValueError("initrd must be nonempty when supplied")
    footprint = payload_footprint(payload)
    if args.payload_footprint is not None:
        if args.payload_footprint < footprint:
            raise ValueError("payload footprint below image size")
        footprint = args.payload_footprint
    if (
        args.firmware_footprint is not None
        and not len(firmware) <= args.firmware_footprint <= PAYLOAD_OFFSET
    ):
        raise ValueError(
            "firmware footprint must include the binary and fit below the payload"
        )
    layout = plan_layout(
        footprint,
        None if args.dtb_address is None else args.dtb_address - DDR_BASE,
    )
    mem_size = args.mem_size
    initrd_range = None
    if initrd is not None:
        initrd_range = (
            DDR_BASE + layout.initrd_offset,
            DDR_BASE + layout.initrd_offset + len(initrd),
        )
    if args.dtb:
        dtb = load_dtb(Path(args.dtb), initrd_range)
        mem_size = validate_platform_dtb(
            dtb,
            board=args.board,
            vector=args.vector,
            vlen=args.vlen,
            clk_hz=args.clk,
            mem_limit=args.mem_size,
            source=args.dtb,
            dot4=args.dot4,
            zvvm=args.zvvm,
            rvy_hybrid=args.rvy_hybrid,
            rvy_purecap=args.rvy_purecap,
        )
    else:
        dtb = compile_dtb(
            gen_dts(
                clk_hz=args.clk,
                initrd_range=initrd_range,
                bootargs=args.bootargs,
                model=args.model,
                mac=args.mac or NIC_MAC_ADDRESS,
                mem_size=args.mem_size,
                board=args.board,
                vector=args.vector,
                vlen=args.vlen,
                dot4=args.dot4,
                zvvm=args.zvvm,
                rvy_hybrid=args.rvy_hybrid,
            ),
            out_dir,
            args.dtc,
        )
    check_layout(layout, firmware, dtb, initrd, mem_size)
    extras = sorted((offset, path.read_bytes()) for path, offset in args.extra)
    check_extras(layout, extras, initrd, mem_size)
    shim = build_shim(out_dir, layout, args.cross, args.shim_march, args.shim_mabi)
    dense_words = write_images(
        out_dir, layout, shim, firmware, payload, dtb, initrd, extras
    )
    if args.dtb and Path(args.dtb).resolve() != (out_dir / "frost.dtb").resolve():
        (out_dir / "frost.dtb").write_bytes(dtb)

    kind = "Linux Image" if linux_image_size(payload) is not None else "raw payload"
    print(
        f"firmware {len(firmware)} B @ 0x{DDR_BASE + FW_OFFSET:08x}; {kind} {len(payload)} B "
        f"(footprint 0x{layout.footprint:x}) @ 0x{DDR_BASE + PAYLOAD_OFFSET:08x}; DTB {len(dtb)} B "
        f"@ 0x{DDR_BASE + layout.dtb_offset:08x}"
        + (
            f"; initrd {len(initrd)} B @ 0x{initrd_range[0]:08x} (end 0x{initrd_range[1]:08x})"
            if initrd is not None and initrd_range is not None
            else ""
        )
        + "".join(
            f"; extra {len(data)} B @ 0x{DDR_BASE + offset:08x}"
            for offset, data in extras
        )
    )
    print(
        f"sw_ddr.txt: {dense_words} dense words (~{dense_words * 4 / 1e6:.1f} MB), "
        f"timebase/uart-clk = {args.clk} Hz, memory 0x{mem_size:x} B; "
        f"outputs in {out_dir}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
