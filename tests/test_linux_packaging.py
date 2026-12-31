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

"""Tests for Linux configurations, the device tree, and boot-image packaging."""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import select
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

REPO_ROOT = Path(__file__).resolve().parents[1]
SOC_TOP = REPO_ROOT / "hw" / "rtl" / "soc_top" / "soc_top.sv"
SBI_PACKER = (
    REPO_ROOT
    / "linux"
    / "buildroot-external"
    / "board"
    / "frost"
    / "frost_boot_image.py"
)
OPENSBI_HELPER = REPO_ROOT / "linux" / "opensbi_build.py"
DEBIAN_KERNEL = REPO_ROOT / "linux" / "debian_kernel.py"
UBUNTU_IMAGE = REPO_ROOT / "linux" / "ubuntu_image.py"
CRYPTO_SELFTEST = REPO_ROOT / "linux" / "crypto_selftest.py"
DRIVER_DIR = REPO_ROOT / "linux" / "frost-net10g"
MEMERR_DIR = REPO_ROOT / "linux" / "frost-memerr"
LOADER = REPO_ROOT / "fpga" / "load_software" / "load_software.py"
X3_DDR_BD = REPO_ROOT / "fpga" / "build" / "x3_ddr_bd.tcl"
APPS = REPO_ROOT / "sw" / "apps"
TESTS_MAKEFILE = REPO_ROOT / "tests" / "Makefile"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
POST_IMAGE = (
    REPO_ROOT / "linux" / "buildroot-external" / "board" / "frost" / "post-image-mmu.sh"
)


@pytest.fixture(autouse=True)
def default_dot4_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start each test from the default build, whatever the caller's switch says."""
    monkeypatch.delenv("FROST_VECTOR_DOT4", raising=False)


def test_native_and_container_linux_toolchains_match() -> None:
    """Native Buildroot downloads the same verified compiler as the image."""
    dockerfile = (REPO_ROOT / "Dockerfile").read_text()
    version = re.search(r"^ARG BOOTLIN_RISCV64_MUSL_VERSION=(\S+)$", dockerfile, re.M)
    digest = re.search(r"^ARG BOOTLIN_RISCV64_MUSL_SHA256=(\S+)$", dockerfile, re.M)
    bundle = re.search(r"/tarballs/(riscv64-lp64d--musl--\S+\.tar\.xz)", dockerfile)
    assert version is not None and digest is not None and bundle is not None
    archive = bundle[1].replace("${BOOTLIN_RISCV64_MUSL_VERSION}", version[1])
    external = REPO_ROOT / "linux" / "buildroot-external"
    config = (external / "configs" / "frost_rv64_defconfig").read_text()
    assert "BR2_TOOLCHAIN_EXTERNAL_CUSTOM=y" in config
    assert "BR2_TOOLCHAIN_EXTERNAL_DOWNLOAD=y" in config
    assert f'/tarballs/{archive}"' in config
    assert 'BR2_GLOBAL_PATCH_DIR="$(BR2_EXTERNAL_FROST_PATH)/patches"' in config
    hashes = (
        external
        / "patches"
        / "toolchain-external-custom"
        / "toolchain-external-custom.hash"
    ).read_text()
    assert ["sha256", digest[1], archive] in [
        line.split() for line in hashes.splitlines()
    ]


def _load_module(path: Path) -> ModuleType:
    """Import a script by path (the packers are CLI tools, not packages)."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module
    spec.loader.exec_module(module)
    return module


def _load_script(name: str, path: Path, *import_dirs: Path) -> ModuleType:
    """Import a script that puts its own directories on sys.path; restore it."""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    original = sys.path.copy()
    sys.path[:0] = [str(directory) for directory in import_dirs]
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = original
    return module


# --- OpenSBI boot image (frost_boot_image.py) ------------------------------


PMD_BYTES = 2 << 20  # the rv64 kernel's alignment
LOWEST_DTB_OFFSET = 0x100_0000  # the packer's DTB_MIN_OFFSET, +16 MiB


def _rtl_localparam(text: str, name: str) -> int:
    match = re.search(rf"localparam int unsigned {name} = 32'h([0-9A-Fa-f_]+);", text)
    assert match is not None, name
    return int(match.group(1).replace("_", ""), 16)


def _fdt_cells(dtb: Path, node: str, prop: str) -> list[int]:
    output = subprocess.check_output(["fdtget", "-t", "u", dtb, node, prop], text=True)
    return [int(cell) for cell in output.split()]


@pytest.mark.parametrize(
    ("board", "vlen"),
    [
        ("x3", 0),
        ("x3", 256),
        ("vcu118", 0),
        ("vcu118", 128),
        ("vcu118", 256),
        ("vcu118", 512),
        ("flash", 0),
        ("flash", 256),
    ],
)
def test_boot_dtb_describes_mmio_contract(
    tmp_path: Path, board: str, vlen: int
) -> None:
    """Follow the compiled interrupt routes and check each device's resource."""
    packer = _load_module(SBI_PACKER)
    ddr_size = 1 << (30 if board == "x3" else 31)
    if board == "flash":
        suffix = "_vector" if vlen else ""
        source = (REPO_ROOT / f"boards/vcu118/dts/frost_vcu118{suffix}.dts").read_text()
    else:
        source = packer.gen_dts(
            clk_hz=200_000_000,
            bootargs="",
            initrd_range=None,
            model="test",
            board=board,
            mem_size=ddr_size,
            vector=bool(vlen),
            vlen=vlen or 256,
        )
    nodes = packer.fdt_nodes(packer.compile_dtb(source, tmp_path, "dtc"))
    dtb = tmp_path / "frost.dtb"
    assert _fdt_cells(dtb, "/soc@0/serial@40001000", "current-speed") == [115200]

    def cells(*values: int) -> bytes:
        return struct.pack(f">{len(values)}I", *values)

    soc = ("", "soc@0")
    assert nodes[soc]["#address-cells"] == nodes[soc]["#size-cells"] == cells(1)
    assert nodes[soc]["ranges"] == cells(0, 0, 0, 0x80000000)

    def device(name: str, base: int, size: int) -> dict[str, bytes]:
        path = (*soc, f"{name}@{base:x}")
        node = nodes[path]
        assert _fdt_cells(dtb, "/".join(path), "reg") == [base, size], name
        assert node.get("status", b"okay\0") == b"okay\0", name
        return node

    assert nodes[("", "memory@80000000")]["reg"] == cells(0, 0x80000000, 0, ddr_size)
    extensions = nodes[("", "cpus", "cpu@0")]["riscv,isa-extensions"].split(b"\0")
    assert (b"v" in extensions) == bool(vlen)
    for bits in (32, 64, 128, 256, 512):
        assert (f"zvl{bits}b".encode() in extensions) == (bits <= vlen)
    timebase = nodes[("", "cpus")]["timebase-frequency"]
    cpu = nodes[("", "cpus", "cpu@0", "interrupt-controller")]
    assert cpu["interrupt-controller"] == b""
    assert cpu["#interrupt-cells"] == cells(1)
    hart = cpu["phandle"]
    clint = device("clint", 0x40010000, 0xC000)
    assert clint["interrupts-extended"] == hart + cells(3) + hart + cells(7)

    machine = device("interrupt-controller", 0x44000000, 0x8000)
    supervisor = device("interrupt-controller", 0x44008000, 0x8000)
    parent = supervisor["phandle"]
    assert machine["riscv,children"] == parent
    assert machine["riscv,delegation"] == parent + cells(1, 5)
    for domain, page, cause in (
        (machine, 0x48000000, 11),
        (supervisor, 0x48100000, 9),
    ):
        imsic = device("interrupt-controller", page, 0x1000)
        assert domain["interrupt-controller"] == imsic["interrupt-controller"] == b""
        assert imsic["msi-controller"] == b""
        assert imsic["#interrupt-cells"] == cells(0)
        assert domain["#interrupt-cells"] == cells(2)
        assert domain["riscv,num-sources"] == cells(5)
        assert domain["msi-parent"] == imsic["phandle"]
        assert imsic["#msi-cells"] == cells(0)
        assert imsic["riscv,num-ids"] == cells(63)
        assert imsic["interrupts-extended"] == hart + cells(cause)

    # Source 2 shares the board input with the optional RJ-45 port.
    sources = {
        1: device("serial", 0x40001000, 0x100),
        3: device("dma-test-engine", 0x40020000, 0x100),
        4: device("ethernet", 0x40030000, 0x1000),
        5: device("memory-controller", 0x40021000, 0x100),
    }
    if board != "x3":
        sources[2] = device("ethernet", 0x40022000, 0x1000)
    else:
        assert (*soc, "ethernet@40022000") not in nodes
    for irq, node in sources.items():
        assert node["interrupt-parent"] == parent, irq
        assert node["interrupts"] == cells(irq, 4), irq
        if irq in (1, 2, 4):
            assert node["clock-frequency"] == timebase, irq
        if irq in (2, 4):
            assert node["dma-coherent"] == b""
    assert sources[1]["reg-shift"] == cells(2)
    assert sources[1]["reg-io-width"] == cells(4)
    reset = device("syscon", 0x4002F000, 0x1000)
    assert reset["reg-io-width"] == cells(4)
    reboot = nodes[(*soc, "syscon@4002f000", "reboot")]
    assert reboot["regmap"] == reset["phandle"]
    assert reboot["offset"] == cells(0)
    assert reboot["value"] == cells(0x7777)
    if board == "flash":
        assert device("spi", 0x40023000, 0x1000)["clock-frequency"] == timebase


def _linux_image(packer: ModuleType, image_size: int, length: int = 0x40) -> bytes:
    """Return a synthetic Linux Image: header image_size and magic, zeros elsewhere."""
    image = bytearray(length)
    struct.pack_into("<Q", image, packer.LINUX_IMAGE_SIZE_OFFSET, image_size)
    image[0x30:0x38] = packer.LINUX_IMAGE_MAGIC
    return bytes(image)


def _decode_words(lines: str, start: int, length: int) -> bytes:
    """Decode length bytes of word lines (8 hex digits, newline) from index start."""
    words = lines[start : start + 9 * ((length + 3) // 4)].split()
    return b"".join(struct.pack("<I", int(word, 16)) for word in words)[:length]


def _ddr_records(path: Path) -> dict[int, bytes]:
    """Decode a sparse sw_ddr.mem into its records' byte offsets and bytes, in order."""
    fields = re.split(r"^@([0-9a-f]{8})\n", path.read_text(), flags=re.M)
    assert fields[0] == ""
    return {
        int(address, 16) * 4: _decode_words(body, 0, len(body) // 9 * 4)
        for address, body in zip(fields[1::2], fields[2::2])
    }


def test_sbi_layout_slots_are_ordered_and_aligned() -> None:
    """The firmware and payload slots are fixed, ordered and aligned."""
    packer = _load_module(SBI_PACKER)
    assert packer.FW_OFFSET == 0
    assert packer.FW_OFFSET + packer.FW_MAX_BYTES <= packer.PAYLOAD_OFFSET
    # The rv64 kernel Image must sit on a PMD (2 MiB) boundary.
    assert packer.PMD_BYTES == PMD_BYTES
    assert packer.PAYLOAD_OFFSET % PMD_BYTES == 0
    assert packer.DTB_MIN_OFFSET == LOWEST_DTB_OFFSET
    assert packer.PAYLOAD_OFFSET < packer.DTB_MIN_OFFSET
    assert packer.DTB_GROWTH_BYTES < packer.DTB_SLOT_BYTES
    assert packer.DTB_MIN_OFFSET + packer.DTB_SLOT_BYTES < packer.MEM_SIZE


# The header image_size of the pinned Debian 13 trixie-backports riscv64 kernel
# Image (7.3.4+deb13-riscv64).
DEBIAN_KERNEL_FOOTPRINT = 0x23A1000


# Payload footprints around the 14 MiB limit below the +16 MiB DTB slot.
@pytest.mark.parametrize(
    "footprint",
    [0x100, 0xCE7000, 0xE00000, 0xE00001, 0xF03000, DEBIAN_KERNEL_FOOTPRINT],
    ids=hex,
)
def test_sbi_layout_rule_invariants(footprint: int) -> None:
    """The DTB takes the first PMD boundary at or above +16 MiB and the payload."""
    packer = _load_module(SBI_PACKER)
    layout = packer.plan_layout(footprint)
    assert layout.footprint == footprint
    assert layout.dtb_offset % PMD_BYTES == 0
    assert layout.dtb_offset >= LOWEST_DTB_OFFSET
    assert layout.dtb_offset >= packer.PAYLOAD_OFFSET + footprint
    lowest = max(LOWEST_DTB_OFFSET, packer.PAYLOAD_OFFSET + footprint)
    assert layout.dtb_offset < lowest + PMD_BYTES
    assert layout.initrd_offset == layout.dtb_offset + packer.DTB_SLOT_BYTES


def test_sbi_layout_puts_the_dtb_at_16_mib_for_payloads_up_to_14_mib() -> None:
    """Payloads up to 14 MiB put the DTB at +16 MiB; larger ones move it up.

    The initramfs follows 64 KiB above the DTB in both cases.
    """
    packer = _load_module(SBI_PACKER)
    for footprint in (0x0, 0xCE7000, 0xE00000):
        layout = packer.plan_layout(footprint)
        assert (layout.dtb_offset, layout.initrd_offset) == (0x100_0000, 0x101_0000)
    layout = packer.plan_layout(0xF03000)
    assert (layout.dtb_offset, layout.initrd_offset) == (0x120_0000, 0x121_0000)


def test_sbi_layout_ends_inside_memory() -> None:
    """The DTB slot must end inside memory with or without an initramfs.

    An initramfs, when given, must end inside memory too. An empty initramfs
    passes and fails with the DTB slot, like an absent one.
    """
    packer = _load_module(SBI_PACKER)
    firmware, dtb = bytes(0x1000), bytes(0x800)
    # The highest DTB slot that ends inside memory, and the largest payload
    # footprint that still places the DTB there.
    top_dtb = (packer.MEM_SIZE - packer.DTB_SLOT_BYTES) // PMD_BYTES * PMD_BYTES
    highest = packer.plan_layout(top_dtb - packer.PAYLOAD_OFFSET)
    assert highest.dtb_offset == top_dtb
    room = packer.MEM_SIZE - highest.initrd_offset
    for initrd in (None, b"", bytes(room)):
        packer.check_layout(highest, firmware, dtb, initrd)
    with pytest.raises(ValueError, match=rf"initramfs 0x{room + 1:x} bytes .* memory"):
        packer.check_layout(highest, firmware, dtb, bytes(room + 1))
    # One more byte of payload puts the DTB slot past the end of memory.
    crossing = packer.plan_layout(highest.footprint + 1)
    assert crossing.dtb_offset + packer.DTB_SLOT_BYTES > packer.MEM_SIZE
    for initrd in (None, b""):
        with pytest.raises(
            ValueError, match=rf"DTB slot at \+0x{crossing.dtb_offset:x}, .* memory"
        ):
            packer.check_layout(crossing, firmware, dtb, initrd)


def test_sbi_layout_matches_opensbi_helper() -> None:
    """The packer's firmware and payload slots are what fw_jump is built for."""
    packer = _load_module(SBI_PACKER)
    helper = _load_script("opensbi_build", OPENSBI_HELPER)
    assert helper.FW_TEXT_START == packer.DDR_BASE + packer.FW_OFFSET
    assert helper.FW_JUMP_OFFSET == packer.PAYLOAD_OFFSET - packer.FW_OFFSET
    # a1 passes through fw_jump untouched: the helper must leave the FDT
    # offset empty rather than let the generic default relocate the DTB.
    helper_text = OPENSBI_HELPER.read_text()
    assert '"FW_JUMP_FDT_OFFSET=",' in helper_text


def test_opensbi_helper_finds_buildroot_compiler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no compiler configured or on PATH, OpenSBI uses Buildroot's."""
    helper = _load_script("opensbi_build", OPENSBI_HELPER)
    monkeypatch.setenv("PATH", "")
    compiler = tmp_path / "linux/build-mmu/host/bin/riscv64-linux-gcc"
    compiler.parent.mkdir(parents=True)
    compiler.touch(mode=0o755)
    assert helper.default_cross(tmp_path, {}) == str(compiler)[: -len("gcc")]
    # A setting wins, and an empty one selects unprefixed (native) tools.
    for configured in ("/opt/linux/bin/riscv64-linux-", ""):
        environment = {"FROST_LINUX_CROSS_COMPILE": configured}
        assert helper.default_cross(tmp_path, environment) == configured


def test_sbi_device_tree_matches_rtl_windows() -> None:
    """Interrupt topology and peripheral addresses in the DT match the RTL."""
    packer = _load_module(SBI_PACKER)
    rtl_text = SOC_TOP.read_text()
    assert packer.CLINT_BASE == _rtl_localparam(rtl_text, "ClintMsip")
    for offset, name in (
        (0x4000, "ClintMtimecmpLo"),
        (0x4004, "ClintMtimecmpHi"),
        (0xBFF8, "ClintMtimeLo"),
        (0xBFFC, "ClintMtimeHi"),
    ):
        assert packer.CLINT_BASE + offset == _rtl_localparam(rtl_text, name)
    assert packer.CLINT_SIZE == 0xC000
    mmio_size = re.search(r"MmioSizeBytes = 32'h([0-9A-Fa-f_]+);", rtl_text)
    assert mmio_size is not None
    rtl_mmio_end = 0x40000000 + int(mmio_size.group(1).replace("_", ""), 16)
    # The DMA test engine's window follows the CLINT, the memory error unit's
    # follows it, and the NIC's closes the MMIO region.
    assert packer.DMA_ENGINE_BASE == _rtl_localparam(rtl_text, "DmaEngineBase")
    assert packer.CLINT_BASE + packer.CLINT_SIZE <= packer.DMA_ENGINE_BASE
    assert packer.MEMORY_ERROR_BASE == _rtl_localparam(rtl_text, "MemErrBase")
    assert packer.DMA_ENGINE_BASE + packer.DMA_ENGINE_SIZE <= packer.MEMORY_ERROR_BASE
    assert packer.NIC_BASE == _rtl_localparam(rtl_text, "NicBase")
    assert packer.NIC_1G_BASE == _rtl_localparam(rtl_text, "Nic1gBase")
    assert _rtl_localparam(rtl_text, "BootSpiCtrlAddr") == 0x40023000
    assert packer.MEMORY_ERROR_BASE + packer.MEMORY_ERROR_SIZE <= packer.NIC_BASE
    assert packer.NIC_BASE + packer.NIC_SIZE == rtl_mmio_end
    registers = ("ThrRbr", "IerDlm", "IirFcr", "Lcr", "Mcr", "Lsr", "Msr", "Scr")
    for index, register in enumerate(registers):
        uart_addr = _rtl_localparam(rtl_text, f"Ns16550{register}")
        assert packer.UART_BASE + 4 * index == uart_addr
    # APLIC window: bits [31:22] select it (AplicWindowSel), 4 MiB wide.
    window_sel = re.search(r"AplicWindowSel = 10'h([0-9A-Fa-f]+);", rtl_text)
    assert window_sel is not None
    assert packer.APLIC_M_BASE == int(window_sel.group(1), 16) << 22
    assert packer.APLIC_S_BASE == packer.APLIC_M_BASE + 0x8000
    assert packer.APLIC_DOMAIN_SIZE == 0x8000
    # The SoC's APLIC instance sets the source count (the module default is
    # generic): 1 = ns16550, 2 = board pin, 3 = DMA test engine, 4 = NIC,
    # 5 = the memory error unit.
    sources = re.search(r"\.NUM_SOURCES\s*\((\d+)\)", rtl_text)
    assert sources is not None and packer.APLIC_NUM_SOURCES == int(sources.group(1))
    assert packer.NIC_APLIC_SOURCE == 4
    assert packer.MEMORY_ERROR_APLIC_SOURCE == packer.APLIC_NUM_SOURCES
    dts = packer.gen_dts(clk_hz=300_000_000, initrd_range=None, bootargs="", model="t")
    for base, level in ((packer.APLIC_M_BASE, "m"), (packer.APLIC_S_BASE, "s")):
        node = re.search(rf"interrupt-controller@{base:x} {{(.*?)}};", dts, re.S)
        assert node is not None
        domain = node.group(1)
        assert 'compatible = "frost,aplic", "riscv,aplic";' in domain
        assert f"reg = <0x{base:08x} 0x00008000>;" in domain
        assert "#interrupt-cells = <0x02>;" in domain
        assert "#address-cells = <0x00>;" in domain
        assert f"msi-parent = <&imsic_{level}>;" in domain
        assert "interrupts-extended" not in domain
        assert "riscv,num-sources = <5>;" in domain
    for base, cause, name in (
        (packer.IMSIC_M_BASE, 11, "ImsicMBase"),
        (packer.IMSIC_S_BASE, 9, "ImsicSBase"),
    ):
        address = re.search(rf"{name} = 32'h([0-9A-Fa-f_]+);", rtl_text)
        assert address is not None and int(address[1].replace("_", ""), 16) == base
        node = re.search(rf"interrupt-controller@{base:x} {{(.*?)}};", dts, re.S)
        assert node is not None
        file = node.group(1)
        assert 'compatible = "frost,imsics", "riscv,imsics";' in file
        assert f"reg = <0x{base:08x} 0x00001000>;" in file
        assert "interrupt-controller;" in file and "#interrupt-cells = <0>;" in file
        assert "msi-controller;" in file and "#msi-cells = <0>;" in file
        assert f"interrupts-extended = <&cpu0_intc {cause}>;" in file
        assert "riscv,num-ids = <63>;" in file
    assert "riscv,children = <&aplic_s>;" in dts
    assert "riscv,delegation = <&aplic_s 1 5>;" in dts
    for label, source in (
        ("serial", 1),
        ("dma-test-engine", 3),
        ("memory-controller", 5),
        ("ethernet", 4),
    ):
        node = re.search(rf"{label}@[0-9a-f]+ {{(.*?)}};", dts, re.S)
        assert node is not None
        assert "interrupt-parent = <&aplic_s>;" in node.group(1)
        assert f"interrupts = <{source} 4>;" in node.group(1)
    assert f"interrupts = <{packer.UART_APLIC_SOURCE} 4>;" in dts
    # The NIC node: the binding in frost,net10g.yaml next to the packer.
    assert 'compatible = "frost,net10g";' in dts
    assert f"reg = <0x{packer.NIC_BASE:08x} 0x{packer.NIC_SIZE:x}>;" in dts
    assert f"interrupts = <{packer.NIC_APLIC_SOURCE} 4>;" in dts
    # The memory error unit's node: frost,memory-error.yaml next to the packer.
    assert 'compatible = "frost,memory-error";' in dts
    assert (
        f"reg = <0x{packer.MEMORY_ERROR_BASE:08x} 0x{packer.MEMORY_ERROR_SIZE:x}>;"
        in dts
    )
    assert f"interrupts = <{packer.MEMORY_ERROR_APLIC_SOURCE} 4>;" in dts
    assert "dma-coherent;" in dts
    assert f"local-mac-address = [{packer.NIC_MAC_ADDRESS}];" in dts
    assert "clock-frequency = <300000000>;" in dts
    assert 'mmu-type = "riscv,sv39";' in dts
    for ext in (
        "smaia",
        "smstateen",
        "ssaia",
        "ssstateen",
        "sscofpmf",
        "ssnpm",
        "sstc",
        "sstvala",
        "ssu64xl",
        "svade",
        "svinval",
        "svnapot",
        "svpbmt",
        "svvptc",
        "zicntr",
        "zihpm",
        "zawrs",
        "zbkx",
        "zicbop",
        "zicboz",
        "zihintntl",
        "zimop",
        "zcb",
        "zcmop",
        "zfa",
        "zfh",
        "zfhmin",
        "zicbom",
        "zic64b",
        "ziccif",
        "ziccrse",
        "ziccamoa",
        "zicclsm",
        "za64rs",
        "zkt",
        "ssccptr",
        "sstvecd",
        "sscounterenw",
    ):
        assert f'"{ext}"' in dts and f"_{ext}" in packer.ISA_STRING
    assert "riscv,cbom-block-size = <64>;" in dts
    assert "riscv,cboz-block-size = <64>;" in dts
    assert "riscv,cbop-block-size = <64>;" in dts
    assert "bootargs" not in dts and "initrd" not in dts
    # The SBI-v3 EVENT_GET_INFO probe only reports events present in OpenSBI's
    # hw_event_map, which comes from this node; without it perf_event_open, which
    # is how frost_stress reads the counters, reports even the fixed
    # cycle/instret counters as unsupported.
    assert 'compatible = "riscv,pmu";' in dts
    # Sscofpmf: OpenSBI v1.9 refuses the fixed counters 0 and 2 for cycles
    # and instructions without Smcntrpmf, so they map to counters 9 and 10,
    # which overflow (perf sampling) and filter by privilege.
    assert "riscv,event-to-mhpmcounters = <0x00000001 0x00000001 0x00000200>" in dts
    assert "<0x00000002 0x00000002 0x00000400>" in dts
    assert "riscv,event-to-mhpmevent = <0x00000001 0x00000000 0x00000009>" in dts
    assert "<0x00000002 0x00000000 0x0000000a>" in dts
    assert "<0x00000001 0x00000001 0x00000001>" not in dts
    # Standard event identifiers and raw selectors use separate OpenSBI tables.
    assert "0x00010019" not in dts
    assert "<0x00010021 0x00010021 0x00000020>" in dts
    assert "<0x00000005 0x00000000 0x00000003>" in dts
    assert "<0x00000006 0x00000000 0x00000004>" in dts
    assert (
        "riscv,raw-event-to-mhpmcounters = <0x0 0x3 0xffffffff 0xffffffff 0x08>" in dts
    )
    assert "<0x0 0x8 0xffffffff 0xffffffff 0x100>" in dts
    # Counters 9 and 10 take the raw selectors 9 and 10 (cycles, instructions).
    assert "<0x0 0x9 0xffffffff 0xffffffff 0x200>" in dts
    assert "<0x0 0xa 0xffffffff 0xffffffff 0x400>" in dts
    # Translation selectors sit above the counter numbers: walker busy cycles on
    # counter 8, SFENCE.VMA and SINVAL.VMA invalidates on counter 7, CSR-requested invalidates on
    # counter 4.
    assert "<0x0 0x10 0xffffffff 0xffffffff 0x100>" in dts
    assert "<0x0 0x11 0xffffffff 0xffffffff 0x80>" in dts
    assert "<0x0 0x12 0xffffffff 0xffffffff 0x10>," in dts
    # Cache refill selectors: L1I refills on counter 3, L2 demand misses on
    # counter 6, L2 prefetch misses on counter 5, with the generic
    # L1-icache-load-misses, LLC-load-misses and LLC-prefetch-misses events.
    assert "<0x0 0x13 0xffffffff 0xffffffff 0x08>," in dts
    assert "<0x0 0x14 0xffffffff 0xffffffff 0x40>," in dts
    assert "<0x0 0x15 0xffffffff 0xffffffff 0x20>," in dts
    assert "<0x00010009 0x00010009 0x00000008>" in dts
    assert "<0x00010011 0x00010011 0x00000040>" in dts
    assert "<0x00010015 0x00010015 0x00000020>," in dts
    assert "<0x00010009 0x00000000 0x00000013>" in dts
    assert "<0x00010011 0x00000000 0x00000014>" in dts
    assert "<0x00010015 0x00000000 0x00000015>," in dts
    assert "0x00020003" not in dts
    for event in (7, 10):
        assert f"<0x{event:08x} 0x{event:08x}" not in dts
    # Profiling events (PERF_COUNTERS builds): raw selectors 0x100 + index on
    # counters 3..10, the generic front-end and back-end stall events on the
    # front-end bubble (0x102) and dispatch stall (0x101), L1I and L2 accesses
    # (0x16a, 0x172), and L1D load misses on counter 7's permission misses.
    assert "<0x0 0x100 0xffffffff 0xffffff00 0x7f8>;" in dts
    assert "<0x00000008 0x00000008 0x000007f8>" in dts
    assert "<0x00000009 0x00000009 0x000007f8>" in dts
    assert "<0x00000008 0x00000000 0x00000102>" in dts
    assert "<0x00000009 0x00000000 0x00000101>" in dts
    assert "<0x00010001 0x00010001 0x00000080>" in dts
    assert "<0x00010001 0x00000000 0x00000007>" in dts
    assert "<0x00010008 0x00000000 0x0000016a>" in dts
    assert "<0x00010010 0x00000000 0x00000172>;" in dts


def test_both_trees_describe_the_sysreset_syscon_reboot() -> None:
    """SBI system reset: OpenSBI's syscon-reboot writes SYSRESET_VALUE to the register.

    The packer's tree and the hand-written VCU118 tree both carry the syscon
    node at soc_top.sv's SysResetAddr and a syscon-reboot child that stores the
    key soc_top.sv's SysResetKey accepts; the OpenSBI defconfig enables the
    drivers that read them.
    """
    packer = _load_module(SBI_PACKER)
    rtl = (REPO_ROOT / "hw/rtl/soc_top/soc_top.sv").read_text()
    addr = re.search(r"SysResetAddr = 32'h([0-9A-Fa-f_]+);", rtl)
    key = re.search(r"SysResetKey = 16'h([0-9A-Fa-f_]+);", rtl)
    assert addr is not None and key is not None
    assert int(addr[1].replace("_", ""), 16) == packer.SYSRESET_BASE
    assert int(key[1].replace("_", ""), 16) == packer.SYSRESET_VALUE
    generated = packer.gen_dts(
        clk_hz=200_000_000, initrd_range=None, bootargs="", model="m"
    )
    handwritten = (REPO_ROOT / "boards/vcu118/dts/frost_vcu118.dts").read_text()
    for dts in (generated, handwritten):
        node = re.search(r"sysreset: syscon@([0-9a-f]+) {(.*?)\n\t\t};", dts, re.S)
        assert node is not None
        assert int(node[1], 16) == packer.SYSRESET_BASE
        body = node[2]
        assert 'compatible = "frost,sysreset", "syscon";' in body
        assert "reg-io-width = <4>;" in body
        assert f"reg = <0x{packer.SYSRESET_BASE:08x} 0x1000>;" in body or (
            f"reg = <0x{packer.SYSRESET_BASE:x} 0x1000>;" in body
        )
        assert 'compatible = "syscon-reboot";' in body
        assert "regmap = <&sysreset>;" in body
        assert "offset = <0x0>;" in body
        assert f"value = <0x{packer.SYSRESET_VALUE:x}>;" in body
    config = (REPO_ROOT / "linux/opensbi_frost_defconfig").read_text()
    for symbol in (
        "CONFIG_FDT_REGMAP=y",
        "CONFIG_FDT_REGMAP_SYSCON=y",
        "CONFIG_FDT_RESET=y",
        "CONFIG_FDT_RESET_SYSCON=y",
    ):
        assert symbol in config.splitlines()


def test_reset_tree_resolves_the_production_syscon(tmp_path: Path) -> None:
    """The smaller reset platform retains the real driver binding and regmap."""
    reset_packer = _load_module(APPS / "opensbi_smoke" / "reset_pack_image.py")
    packer = _load_module(SBI_PACKER)
    dts = tmp_path / "reset.dts"
    dtb = tmp_path / "reset.dtb"
    dts.write_text(reset_packer.gen_reset_dts(clk_hz=200_000_000, mem_size=0x4000000))
    subprocess.run(
        ["dtc", "-I", "dts", "-O", "dtb", "-o", str(dtb), str(dts)], check=True
    )

    def cells(node: str, property_name: str) -> list[int]:
        result = subprocess.run(
            ["fdtget", "-t", "x", str(dtb), node, property_name],
            check=True,
            capture_output=True,
            text=True,
        )
        return [int(value, 16) for value in result.stdout.split()]

    node = f"/syscon@{packer.SYSRESET_BASE:x}"
    assert cells(node, "reg") == [packer.SYSRESET_BASE, packer.SYSRESET_SIZE]
    assert cells(node, "reg-io-width") == [4]
    assert cells(node + "/reboot", "regmap") == cells(node, "phandle")
    assert cells(node + "/reboot", "offset") == [0]
    assert cells(node + "/reboot", "value") == [packer.SYSRESET_VALUE]
    assert cells("/memory@80000000", "reg") == [packer.DDR_BASE, 0x4000000]
    assert cells("/cpus/cpu@0", "riscv,cbom-block-size") == [64]
    for prop in ("#address-cells", "#size-cells"):
        assert cells("/reserved-memory", prop) == [1]
    assert cells("/reserved-memory", "ranges") == []
    persist = "/reserved-memory/persist@803ff000"
    assert cells(persist, "reg") == [0x803FF000, 0x100]
    assert cells(persist, "frost,persist-on-reset") == []


def test_vcu118_device_tree_isa_matches_the_boot_packer() -> None:
    """The VCU118 tree lists the packer's VCU118 extensions and the RTL's cbo.zero block.

    On the VCU118, OpenSBI reads the flash DTB compiled from this source and
    sets menvcfg.CBZE when it lists zicboz; Linux patches clear_page to cbo.zero
    when the DTB it boots lists zicboz with riscv,cboz-block-size. The trees
    list svpbmt, whose NC and IO mappings of DDR use the alias above 4 GiB.
    """
    packer = _load_module(SBI_PACKER)
    assert "svpbmt" in packer.ISA_EXTENSIONS
    for dts in (
        (REPO_ROOT / "boards" / "vcu118" / "dts" / "frost_vcu118.dts").read_text(),
        packer.gen_dts(
            clk_hz=200_000_000,
            initrd_range=None,
            bootargs="",
            model="m",
            board="vcu118",
        ),
    ):
        base = re.search(r'riscv,isa-base = "([^"]+)";', dts)
        isa = re.search(r'riscv,isa = "([^"]+)";', dts)
        extensions = re.search(r"riscv,isa-extensions = (.*?);", dts, re.S)
        block = re.search(r"riscv,cboz-block-size = <(\d+)>;", dts)
        prefetch_block = re.search(r"riscv,cbop-block-size = <(\d+)>;", dts)
        management_block = re.search(r"riscv,cbom-block-size = <(\d+)>;", dts)
        assert base is not None and isa is not None
        assert extensions is not None and block is not None
        assert prefetch_block is not None and management_block is not None
        assert (
            int(management_block[1])
            == packer.CBOM_BLOCK_BYTES
            == packer.CBOZ_BLOCK_BYTES
        )
        assert (
            int(prefetch_block[1]) == packer.CBOP_BLOCK_BYTES == packer.CBOZ_BLOCK_BYTES
        )
        assert base[1] == packer.ISA_BASE
        assert isa[1] == packer.ISA_STRING
        assert tuple(re.findall(r'"([^"]+)"', extensions[1])) == packer.ISA_EXTENSIONS
        rtl = (REPO_ROOT / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv").read_text()
        rtl_block = re.search(
            r"localparam int unsigned CboZeroBlockBytes = (\d+);", rtl
        )
        assert rtl_block is not None
        assert int(block[1]) == packer.CBOZ_BLOCK_BYTES == int(rtl_block[1])


@pytest.mark.parametrize(
    "board,vector,vlen",
    [
        ("x3", True, 256),
        ("vcu118", False, 256),
        ("vcu118", True, 128),
        ("vcu118", True, 256),
        ("vcu118", True, 512),
    ],
)
def test_default_optional_isa(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, board: str, vector: bool, vlen: int
) -> None:
    """Compare both CPU properties to hardware, independently of publication policy."""
    build = _load_script(
        "linux_packaging_fpga_build", REPO_ROOT / "fpga/build/build.py"
    )
    ddr_log2 = build.board_ddr_capacity_log2_bytes(
        build.BOARD_DESIGN_DIR / f"{board}_ddr_bd.tcl"
    )
    # Keep the mapping independent of the packer's token lists and qualification
    # tables. A new switch must be classified even when it defaults to zero.
    extensions = {
        "FROST_ZFBFMIN": ("Zfbfmin", "zfbfmin"),
        "FROST_VECTOR_ZVFBFMIN": ("VectorZvfbfmin", "zvfbfmin"),
        "FROST_VECTOR_ZVFBFWMA": ("Bf16Mac", "zvfbfwma"),
        "FROST_VECTOR_ZVFH": ("VectorZvfh", "zvfh"),
        "FROST_VECTOR_DOT4": ("VectorDot4", "zvdot4a8i zvqdotq"),
        "FROST_VECTOR_ZVVM_TILE": ("Paths[0]", "zvvmtls zvvmttls"),
        "FROST_VECTOR_ZVVM_INT": (
            "Paths[1]",
            "zvvi16i32mm zvvi8i32mm zvvi4i32mm",
        ),
        "FROST_VECTOR_ZVVM_BF16": ("Paths[2]", "zvvbf16fp32mm"),
    }
    internal = {
        "FROST_VEC_FP_ROLLING",
        "FROST_DOT_FP_PAIR",
        "FROST_VECTOR_BF16_ROLLING",
        "FROST_VEC_EARLY_LOAD",
        "FROST_VEC_STRIDE_SPAN",
        "FROST_VEC_FAST_TURN",
        "FROST_VEC_SUM_UNIT",
        "FROST_VECTOR_ZVVM_STATE",
    }
    # Lane count affects only the implementation and is configurable
    # only at VLEN 512. The RTL switch exists in the package at all widths.
    lanes = "FROST_VEC_MUL_LANES"
    defaults = build.selected_fp_switches({}, vector=vector, vlen=vlen)
    if vector and vlen == 512:
        internal.add(lanes)
        assert defaults[lanes] == 8
    assert defaults.keys() == extensions.keys() | internal
    package = REPO_ROOT / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv"
    board_config = {
        "FROST_CPU_CONFIG",
        "FROST_CPU_DEBUG_BASE",
        "FROST_DDR_CAPACITY_LOG2_BYTES",
        "FROST_PMA_CACHED_BASE",
        "FROST_PMA_UNCACHED_BASE",
        "FROST_PMA_UNCACHED_BYTES",
        "FROST_PMA_UNCACHED_EXEC_BYTES",
        "FROST_PMA_DEVICE0_BASE",
        "FROST_PMA_DEVICE0_BYTES",
        "FROST_PMA_DEVICE1_BASE",
        "FROST_PMA_DEVICE1_BYTES",
        "FROST_PMA_DEVICE2_BASE",
        "FROST_PMA_DEVICE2_BYTES",
        "FROST_PMA_LEGACY_DEVICE_STORES",
        "FROST_RVY",
        "FROST_RVY_HYBRID",
        "FROST_RVY_EXTERNAL_TAGS",
        "FROST_RVY_C_ADDI_ZERO_NOP",
    }
    vector_package = package.parent / "vector/vec_pkg.sv"
    switches = set(
        re.findall(
            r"^\s*`(?:ifn?def|elsif)\s+(FROST_\w+)",
            package.read_text() + "\n" + vector_package.read_text(),
            re.M,
        )
    )
    assert switches == board_config | defaults.keys() | {lanes}
    for name in defaults:
        monkeypatch.delenv(name, raising=False)
    # VECTOR also controls these subsets as a group, including the
    # minimum length promises appropriate to this particular core.
    vector_group = set(
        "v zvbb zvbc zve32f zve32x zve64d zve64f zve64x zvfhmin "
        "zvkb zvkg zvkn zvknc zvkned zvkng zvknha zvknhb zvkt".split()
    )
    lengths = (32, 64, 128, 256, 512)
    # The FROST memory map provides the Svpbmt alias from 1 GiB of DDR.
    pbmt = ddr_log2 >= 30
    expected = {"svpbmt"} if pbmt else set()
    if vector:
        expected.update(vector_group)
        expected.update(f"zvl{bits}b" for bits in lengths if bits <= vlen)
    optional = {"svpbmt"} | vector_group | {f"zvl{bits}b" for bits in lengths}
    geometry = f"{int(vector)}, {vlen if vector else 256}"
    checks = [
        f"localparam logic [2:0] Paths = riscv_pkg::zvvm_datapaths({geometry});",
        f'if (riscv_pkg::zvvm_state_enabled({geometry}) != (|Paths)) $error("matrix state");',
        f'if (riscv_pkg::DdrCapacityLog2Bytes != {ddr_log2}) $error("DDR capacity");',
        f'if (riscv_pkg::PbmtAliasEnabled != {int(pbmt)}) $error("svpbmt");',
    ]
    for switch, (param, names) in extensions.items():
        optional.update(names.split())
        matrix = switch.startswith("FROST_VECTOR_ZVVM_")
        if switch.startswith("FROST_VECTOR_") and not vector and not matrix:
            continue
        if defaults[switch]:
            expected.update(names.split())
        expression = param if matrix else f"riscv_pkg::{param}"
        checks.append(f'if ({expression} != {defaults[switch]}) $error("{switch}");')
    # Use the board's DDR aperture and leave all ISA switches at their RTL defaults.
    check = tmp_path / "isa_defaults.sv"
    check.write_text("module isa_defaults;\n" + "\n".join(checks) + "\nendmodule\n")
    subprocess.run(
        [
            "verilator",
            "--lint-only",
            "--top-module",
            "isa_defaults",
            f"-DFROST_DDR_CAPACITY_LOG2_BYTES={ddr_log2}",
            package,
            check,
        ],
        check=True,
        cwd=tmp_path,
        timeout=30,
    )
    packer = _load_module(SBI_PACKER)
    sources = {
        "generated": packer.gen_dts(
            clk_hz=1,
            initrd_range=None,
            bootargs="",
            model="test",
            board=board,
            vector=True if board == "vcu118" and vector else None,
            vlen=vlen,
        )
    }
    if board == "vcu118" and vlen == 256:
        suffix = "_vector" if vector else ""
        path = REPO_ROOT / f"boards/vcu118/dts/frost_vcu118{suffix}.dts"
        sources[path.name] = path.read_text()
    for source, dts in sources.items():
        dtb = packer.compile_dtb(dts, tmp_path, "dtc")
        properties = packer.fdt_cpu_isa_info(dtb)["properties"]
        assert set(properties) == {"riscv,isa", "riscv,isa-extensions"}
        for name, tokens in properties.items():
            assert optional.intersection(tokens) == expected, (source, name)


@pytest.mark.parametrize("board", ["x3", "vcu118"])
def test_vector_device_tree_matches_board(board: str, tmp_path: Path) -> None:
    """Compiled DT properties describe X3's vector subsets and VCU118's scalar core."""
    packer = _load_module(SBI_PACKER)
    dts = packer.gen_dts(
        clk_hz=1, initrd_range=None, bootargs="", model="t", board=board
    )
    packer.compile_dtb(dts, tmp_path, "dtc")
    properties = {}
    for name in ("riscv,isa", "riscv,isa-extensions"):
        result = subprocess.run(
            ["fdtget", "-t", "s", str(tmp_path / "frost.dtb"), "/cpus/cpu@0", name],
            check=True,
            capture_output=True,
            text=True,
        )
        properties[name] = result.stdout.strip()
    head, *multi = properties["riscv,isa"].split("_")
    tokens = (*head.removeprefix("rv64"), *multi)
    extensions = tuple(properties["riscv,isa-extensions"].split())
    assert tokens == extensions
    assert len(extensions) == len(set(extensions))
    vector = {ext for ext in extensions if ext == "v" or ext.startswith("zv")}
    expected_zv = (
        "zvbb",
        "zvbc",
        "zvdot4a8i",
        "zve32f",
        "zve32x",
        "zve64d",
        "zve64f",
        "zve64x",
        "zvfbfmin",
        "zvfbfwma",
        "zvfh",
        "zvfhmin",
        "zvkb",
        "zvkg",
        "zvkn",
        "zvknc",
        "zvkned",
        "zvkng",
        "zvknha",
        "zvknhb",
        "zvkt",
        "zvqdotq",
        "zvvbf16fp32mm",
        "zvvi16i32mm",
        "zvvi4i32mm",
        "zvvi8i32mm",
        "zvvmtls",
        "zvvmttls",
        "zvl32b",
        "zvl64b",
        "zvl128b",
        "zvl256b",
    )
    expected = {"v", *expected_zv}
    assert vector == (expected if board == "x3" else set())
    assert not ({"zvks", "zvksc", "zvksed", "zvksg", "zvksh"} & set(extensions))
    assert "svpbmt" in extensions
    assert "_svpbmt" in properties["riscv,isa"]
    first_supervisor = next(
        i for i, ext in enumerate(extensions) if ext.startswith("s")
    )
    assert all(
        i < first_supervisor for i, ext in enumerate(extensions) if ext.startswith("z")
    )
    if board == "x3":
        zv_slice = tuple(ext for ext in extensions if ext.startswith("zv"))
        assert zv_slice == expected_zv == packer.X3_VECTOR_EXTENSIONS
        zv_binding = [ext for ext in zv_slice if not ext.startswith("zvl")]
        assert zv_binding == sorted(zv_binding)
        assert extensions[extensions.index("zkt") + 1] == "zvbb"
        assert extensions[extensions.index("smaia") - 1] == "zvl256b"
    top = (REPO_ROOT / f"boards/{board}/{board}_frost.sv").read_text()
    default, advertise = ("1'b1", "VECTOR") if board == "x3" else ("1'b0", "1'b0")
    assert re.search(rf"\bparameter\s+bit\s+VECTOR\s*=\s*{default}\b", top)
    assert re.search(rf"\bparameter\s+bit\s+VECTOR_ADVERTISE\s*=\s*{advertise}\b", top)
    assert re.search(r"\.VECTOR\s*\(\s*VECTOR\s*\)", top)
    assert re.search(r"\.VECTOR_ADVERTISE\s*\(\s*VECTOR_ADVERTISE\s*\)", top)
    assert re.search(r"\bparameter\s+int\s+unsigned\s+VLEN\s*=\s*256\b", top)
    assert re.search(r"\.VLEN\s*\(\s*VLEN\s*\)", top)
    subsystem = (REPO_ROOT / "boards/xilinx_frost_subsystem.sv").read_text()
    assert ".VECTOR_ADVERTISE(VECTOR_ADVERTISE)" in subsystem


@pytest.mark.parametrize("board,vlen", [("x3", 256), ("vcu118", 128), ("vcu118", 512)])
def test_dot4_device_tree_is_default_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, board: str, vlen: int
) -> None:
    """Vector trees list both dot product names; opting out removes only those two."""
    packer = _load_module(SBI_PACKER)

    def extensions(dot4: bool | None) -> list[str]:
        dts = packer.gen_dts(
            clk_hz=1,
            initrd_range=None,
            bootargs="",
            model="t",
            board=board,
            vector=True,
            vlen=vlen,
            dot4=dot4,
        )
        dtb = packer.compile_dtb(dts, tmp_path, "dtc")
        cpu = packer.fdt_nodes(dtb)[("", "cpus", "cpu@0")]
        isa = cpu["riscv,isa"].decode().rstrip("\0")
        tokens: list[str] = (
            cpu["riscv,isa-extensions"].decode().rstrip("\0").split("\0")
        )
        assert isa == "rv64imafdcv_" + "_".join(tokens[7:])
        return tokens

    default = extensions(None)
    assert default[default.index("zvbc") + 1] == "zvdot4a8i"
    assert default[default.index("zvkt") + 1] == "zvqdotq"
    assert f"zvl{vlen}b" in default
    assert extensions(True) == default
    without = [ext for ext in default if ext not in ("zvdot4a8i", "zvqdotq")]
    assert extensions(False) == without
    monkeypatch.setenv("FROST_VECTOR_DOT4", "0")
    assert extensions(None) == without
    assert extensions(False) == without


@pytest.mark.parametrize("board", ["x3", "vcu118"])
def test_dot4_requires_vector(board: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Scalar trees omit the dot products, and both entry points reject a claim."""
    packer = _load_module(SBI_PACKER)
    scalar = packer.gen_dts(
        clk_hz=1,
        initrd_range=None,
        bootargs="",
        model="t",
        board=board,
        vector=False,
    )
    assert "zvdot4a8i" not in scalar and "zvqdotq" not in scalar
    error = "--zvdot4a8i requires a vector device tree"
    with pytest.raises(ValueError, match=error):
        packer.gen_dts(
            clk_hz=1,
            initrd_range=None,
            bootargs="",
            model="t",
            board=board,
            vector=False,
            dot4=True,
        )
    for flag in ("--zvdot4a8i", "--zvqdotq"):
        args = ["--board", board, flag]
        if board == "x3":
            args.append("--no-vector")
        with pytest.raises(SystemExit) as stopped:
            packer.parse_args(["--firmware", "fw", "--payload", "img", *args])
        assert stopped.value.code == 2
        assert error in capsys.readouterr().err


def test_dot4_help_lists_current_flags_first(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Put the current option names before their compatibility aliases."""
    packer = _load_module(SBI_PACKER)
    with pytest.raises(SystemExit) as stopped:
        packer.parse_args(["--help"])
    assert stopped.value.code == 0
    assert (
        "--zvdot4a8i, --no-zvdot4a8i, --zvqdotq, --no-zvqdotq"
        in capsys.readouterr().out
    )


def test_dot4_build_switch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """FROST_VECTOR_DOT4 takes 0 or 1, and 0 contradicts an explicit claim."""
    packer = _load_module(SBI_PACKER)
    args = ["--firmware", "fw", "--payload", "img"]
    monkeypatch.setenv("FROST_VECTOR_DOT4", "0")
    error = "--zvdot4a8i contradicts FROST_VECTOR_DOT4=0"
    with pytest.raises(ValueError, match=error):
        packer.gen_dts(clk_hz=1, initrd_range=None, bootargs="", model="t", dot4=True)
    for flag in ("--zvdot4a8i", "--zvqdotq"):
        with pytest.raises(SystemExit) as stopped:
            packer.parse_args([*args, flag])
        assert stopped.value.code == 2
        assert error in capsys.readouterr().err
    for flag in ("--no-zvdot4a8i", "--no-zvqdotq"):
        assert packer.parse_args([*args, flag]).dot4 is False
    monkeypatch.setenv("FROST_VECTOR_DOT4", "yes")
    with pytest.raises(SystemExit):
        packer.parse_args(args)
    assert "FROST_VECTOR_DOT4 must be 0 or 1" in capsys.readouterr().err


def test_matrix_isa_per_hart_property(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Match both ISA properties against the hardware and the publication policy."""
    packer = _load_module(SBI_PACKER)
    matrix = {
        "zvvi16i32mm",
        "zvvi8i32mm",
        "zvvi4i32mm",
        "zvvbf16fp32mm",
        "zvvmtls",
        "zvvmttls",
    }
    assert set(packer.ZVVM_EXTENSIONS) == matrix
    fw = tmp_path / "fw"
    image = tmp_path / "Image"
    fw.write_bytes(b"fw")
    image.write_bytes(_linux_image(packer, 0x400000))
    monkeypatch.setattr(packer, "write_images", lambda *args: 0)

    def pack(name: str, *args: str) -> Path:
        out = tmp_path / name
        assert (
            packer.main(
                [
                    "--firmware",
                    str(fw),
                    "--payload",
                    str(image),
                    "--out",
                    str(out),
                    *args,
                ]
            )
            == 0
        )
        return out / "frost.dtb"

    full = pack("default")
    enabled = full.read_bytes()
    for token in matrix:
        assert token.encode() + b"\0" in enabled and b"_" + token.encode() in enabled
    assert pack("explicit", "--zvvm").read_bytes() == enabled
    hidden = pack("hidden", "--no-zvvm")
    disabled = hidden.read_bytes()
    assert not any(name.encode() in disabled for name in matrix)
    assert pack("hidden-auto", "--dtb", str(hidden)).read_bytes() == disabled
    with pytest.raises(ValueError, match="does not match --no-zvvm"):
        pack("wrong-off", "--dtb", str(full), "--no-zvvm")
    with pytest.raises(ValueError, match="does not match --zvvm"):
        pack("wrong-on", "--dtb", str(hidden), "--zvvm")

    def edit(name: str, old: str, new: str) -> str:
        text = full.with_suffix(".dts").read_text()
        assert text.count(old) == 1
        dest = tmp_path / name
        dest.mkdir()
        packer.compile_dtb(text.replace(old, new), dest, "dtc")
        return str(dest / "frost.dtb")

    for name, old in (("legacy", "_zvvmtls"), ("list", '"zvvmtls"')):
        supplied = edit(name, old, old.replace("zvvmtls", "xother"))
        with pytest.raises(ValueError, match="properties disagree"):
            pack("partial-" + name, "--dtb", supplied)
    versioned = edit("version", "_zvvmtls", "_zvvmtls0p9")
    pack("version-on", "--zvvm", "--dtb", versioned)
    monkeypatch.setenv("FROST_VECTOR_ZVVM_TILE", "0")
    some = pack("partial").read_bytes()
    for token in matrix:
        assert (token.encode() in some) == (token not in {"zvvmtls", "zvvmttls"})
    with pytest.raises(ValueError, match="disabled Zvvm"):
        pack("version-off", "--dtb", versioned)
    with pytest.raises(SystemExit):
        pack("force", "--zvvm")
    monkeypatch.setenv("FROST_LINUX_ZVVM", "0")
    assert pack("policy").read_bytes() == disabled
    with pytest.raises(SystemExit):
        pack("conflict", "--zvvm")


def test_packer_dot4_flags_with_supplied_dtb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A flag or FROST_VECTOR_DOT4=0 constrains the supplied hart 0 ISA properties."""
    packer = _load_module(SBI_PACKER)
    fw = tmp_path / "fw"
    image = tmp_path / "Image"
    fw.write_bytes(b"fw")
    image.write_bytes(_linux_image(packer, 0x400000))
    common = ["--firmware", str(fw), "--payload", str(image)]
    # Exercise the packer through DTB validation without writing dense DDR files.
    monkeypatch.setattr(packer, "write_images", lambda *args: 0)

    def pack(name: str, *args: str) -> Path:
        out = tmp_path / name
        assert packer.main([*common, "--out", str(out), *args]) == 0
        return out / "frost.dtb"

    default = pack("default")
    enabled = default.read_bytes()
    assert b"zvdot4a8i\0" in enabled and b"zvqdotq\0" in enabled
    assert pack("on", "--zvdot4a8i").read_bytes() == enabled
    assert pack("on-alias", "--zvqdotq").read_bytes() == enabled
    plain = pack("off", "--no-zvdot4a8i")
    disabled = plain.read_bytes()
    assert b"zvdot4a8i" not in disabled and b"zvqdotq" not in disabled
    assert pack("off-alias", "--no-zvqdotq").read_bytes() == disabled
    assert pack("auto", "--dtb", str(default)).read_bytes() == enabled
    assert pack("auto-off", "--dtb", str(plain)).read_bytes() == disabled
    assert pack("match", "--dtb", str(default), "--zvdot4a8i").read_bytes() == enabled
    match_off = pack("match-off", "--dtb", str(plain), "--no-zvdot4a8i")
    assert match_off.read_bytes() == disabled
    with pytest.raises(ValueError, match="does not match --no-zvdot4a8i"):
        pack("wrong-off", "--dtb", str(default), "--no-zvdot4a8i")
    with pytest.raises(ValueError, match="does not match --zvdot4a8i"):
        pack("wrong-on", "--dtb", str(plain), "--zvdot4a8i")

    def supplied(name: str, *edits: tuple[str, str], base: Path = default) -> str:
        dts = base.with_suffix(".dts").read_text()
        for old, new in edits:
            assert old in dts
            dts = dts.replace(old, new)
        (tmp_path / name).mkdir()
        packer.compile_dtb(dts, tmp_path / name, "dtc")
        return str(tmp_path / name / "frost.dtb")

    # Either name is a claim.
    for kept, dropped in (("zvdot4a8i", "zvqdotq"), ("zvqdotq", "zvdot4a8i")):
        one = supplied(f"only-{kept}", (f"_{dropped}", ""), (f'"{dropped}"', '"x"'))
        pack(f"only-{kept}-on", "--dtb", one, "--zvdot4a8i")
        with pytest.raises(ValueError, match="does not match --no-zvdot4a8i"):
            pack(f"only-{kept}-off", "--dtb", one, "--no-zvdot4a8i")

    # A claim in riscv,isa must not hide an omission in riscv,isa-extensions.
    mixed = supplied("mixed", ('"zvqdotq"', '"x"'), ('"zvdot4a8i"', '"y"'))
    with pytest.raises(ValueError, match="riscv,isa-extensions does not match"):
        pack("mixed-on", "--dtb", mixed, "--zvdot4a8i")
    with pytest.raises(ValueError, match="riscv,isa does not match"):
        pack("mixed-off", "--dtb", mixed, "--no-zvdot4a8i")

    # A versioned name in riscv,isa alone is a claim.
    versioned = supplied("versioned", ("_zvbc_", "_zvbc_zvdot4a8i0p7_"), base=plain)
    with pytest.raises(ValueError, match="riscv,isa does not match --no-zvdot4a8i"):
        pack("versioned-off", "--dtb", versioned, "--no-zvdot4a8i")

    # FROST_VECTOR_DOT4=0 omits both names and rejects a tree that lists them.
    monkeypatch.setenv("FROST_VECTOR_DOT4", "0")
    assert pack("switch").read_bytes() == disabled
    assert pack("switch-plain", "--dtb", str(plain)).read_bytes() == disabled
    with pytest.raises(ValueError, match="advertises disabled Zvdot4a8i"):
        pack("switch-claim", "--dtb", str(default))
    with pytest.raises(ValueError, match="riscv,isa advertises disabled Zvdot4a8i"):
        pack("switch-versioned", "--dtb", versioned)
    with pytest.raises(ValueError, match="contradicts FROST_VECTOR_DOT4=0"):
        packer.validate_platform_dtb(
            enabled,
            board="x3",
            vector=True,
            vlen=256,
            clk_hz=packer.X3_CLK_HZ,
            mem_limit=packer.MEM_SIZE,
            source="t",
            dot4=True,
        )


@pytest.mark.parametrize(
    ("prop", "old", "new", "claims"),
    [
        # riscv,isa names may carry a version, and the first multi-letter name
        # may follow the single letters without an underscore.
        pytest.param(
            "riscv,isa", "_zvbc_", "_zvbc_zvdot4a8i0p7_", True, id="versioned"
        ),
        pytest.param(
            "riscv,isa", "_zvbc_", "_zvbc_zvqdotq0p1_", True, id="versioned-earlier"
        ),
        pytest.param(
            "riscv,isa", "_zvbc_", "_zvbc_zvqdotq2_", True, id="major-version-only"
        ),
        pytest.param(
            "riscv,isa",
            "rv64imafdcv_",
            "rv64imafdcvzvqdotq_",
            True,
            id="unseparated",
        ),
        pytest.param(
            "riscv,isa",
            "rv64imafdcv_",
            "rv64imafdcvzvdot4a8i1p0_",
            True,
            id="unseparated-versioned",
        ),
        # Other names are not claims, whatever their versions.
        pytest.param(
            "riscv,isa", "_zvbc_", "_zvbc_xzvqdotq1p0_", False, id="vendor-name"
        ),
        pytest.param(
            "riscv,isa", "_zvbc_", "_zvbc_zvdot4a8ix_", False, id="longer-name"
        ),
        pytest.param(
            "riscv,isa",
            "rv64imafdcv_",
            "rv64imafdcvxzvqdotq_",
            False,
            id="unseparated-vendor-name",
        ),
        # riscv,isa-extensions takes exact names only.
        pytest.param(
            "riscv,isa-extensions",
            '"zvbc",',
            '"zvbc", "zvqdotq",',
            True,
            id="list-exact-earlier",
        ),
        pytest.param(
            "riscv,isa-extensions",
            '"zvbc",',
            '"zvbc", "zvdot4a8i",',
            True,
            id="list-exact",
        ),
        pytest.param(
            "riscv,isa-extensions",
            '"zvbc",',
            '"zvbc", "zvqdotq0p1",',
            False,
            id="list-versioned",
        ),
        pytest.param(
            "riscv,isa-extensions",
            '"zvbc",',
            '"zvbc", "xzvqdotq",',
            False,
            id="list-vendor-name",
        ),
        pytest.param(
            "riscv,isa-extensions",
            '"zvbc",',
            '"zvbc", "zvdot4a8ix",',
            False,
            id="list-longer-name",
        ),
    ],
)
def test_dot4_claim_in_one_isa_property(
    prop: str,
    old: str,
    new: str,
    claims: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each ISA property of a supplied tree is held to the claim policy by itself."""
    packer = _load_module(SBI_PACKER)
    plain = packer.gen_dts(
        clk_hz=packer.X3_CLK_HZ,
        initrd_range=None,
        bootargs="",
        model="t",
        dot4=False,
    )
    assert plain.count(old) == 1
    edited = plain.replace(old, new)
    # A positive flag also needs a claim in the other property.
    other = (
        ('"zvbc",', '"zvbc", "zvqdotq",')
        if prop == "riscv,isa"
        else ("_zvbc_", "_zvbc_zvqdotq_")
    )
    paired = edited.replace(*other)
    assert paired != edited

    def check(dts: str, dot4: bool | None = None) -> None:
        packer.validate_platform_dtb(
            packer.compile_dtb(dts, tmp_path, "dtc"),
            board="x3",
            vector=True,
            vlen=256,
            clk_hz=packer.X3_CLK_HZ,
            mem_limit=packer.MEM_SIZE,
            source="t",
            dot4=dot4,
        )

    check(edited)
    if claims:
        check(paired, True)
        with pytest.raises(ValueError, match=f"{prop} does not match --no-zvdot4a8i"):
            check(edited, False)
    else:
        check(edited, False)
        with pytest.raises(ValueError, match=f"{prop} does not match --zvdot4a8i"):
            check(paired, True)
    monkeypatch.setenv("FROST_VECTOR_DOT4", "0")
    if claims:
        with pytest.raises(ValueError, match=f"{prop} advertises disabled Zvdot4a8i"):
            check(edited)
    else:
        check(edited)


@pytest.mark.parametrize(
    ("isa", "names"),
    [
        pytest.param(
            "rv64imafdcvzvqdotq_zvl256b_svpbmt",
            ["i", "m", "a", "f", "d", "c", "v", "zvqdotq", "zvl256b", "svpbmt"],
            id="unseparated",
        ),
        pytest.param(
            "RV64I2P1M2P0A2P1F2P2D2P2C2P0V1P0_Zvl256b1p0_Zvdot4a8i0p7_XZvqdotq1",
            ["i", "m", "a", "f", "d", "c", "v", "zvl256b", "zvdot4a8i", "xzvqdotq"],
            id="versions",
        ),
        pytest.param(
            "rv64i2_p2_zicsr2p0_sstc_zvdot4a8ix1p0",
            ["i", "p", "zicsr", "sstc", "zvdot4a8ix"],
            id="p-extension-and-longer-name",
        ),
    ],
)
def test_legacy_isa_string_names(tmp_path: Path, isa: str, names: list[str]) -> None:
    """riscv,isa names lose versions; a z, s or x name needs no underscore first."""
    packer = _load_module(SBI_PACKER)
    dts = f"""/dts-v1/;
/ {{
    cpus {{
        #address-cells = <1>;
        #size-cells = <0>;
        cpu@0 {{ device_type = "cpu"; reg = <0>; riscv,isa = "{isa}"; }};
    }};
}};
"""
    info = packer.fdt_cpu_isa_info(packer.compile_dtb(dts, tmp_path, "dtc"))
    assert info["isa_tokens"] == names


@pytest.mark.parametrize("board", ["x3", "vcu118"])
def test_implicit_bf16_rolling_matches_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, board: str
) -> None:
    """The implicit VLEN 256 schedule and an explicit one publish identical trees."""
    packer = _load_module(SBI_PACKER)
    for name in (
        "FROST_ZFBFMIN",
        "FROST_VECTOR_ZVFBFMIN",
        "FROST_VECTOR_ZVFBFWMA",
        "FROST_VECTOR_BF16_ROLLING",
        "FROST_VECTOR_ZVFH",
    ):
        monkeypatch.delenv(name, raising=False)

    def tree() -> str:
        return packer.gen_dts(
            clk_hz=1,
            initrd_range=None,
            bootargs="",
            model="test",
            board=board,
            vector=True,
        )

    implicit = tree()
    monkeypatch.setenv("FROST_VECTOR_BF16_ROLLING", "1")
    assert implicit == tree()
    dtb = packer.compile_dtb(implicit, tmp_path, "dtc")
    props = packer.fdt_cpu_isa_info(dtb)["properties"]
    assert set(props) == {"riscv,isa", "riscv,isa-extensions"}
    for tokens in props.values():
        assert set(packer.BF16_EXTENSIONS).issubset(tokens)
    monkeypatch.setenv("FROST_VECTOR_BF16_ROLLING", "0")
    assert implicit == tree()


@pytest.mark.parametrize("rolling", ["0", "1"])
def test_bf16_device_tree(monkeypatch: pytest.MonkeyPatch, rolling: str) -> None:
    """Both ISA properties list BF16 with either read schedule and Zvfh off."""
    for name in ("FROST_ZFBFMIN", "FROST_VECTOR_ZVFBFMIN", "FROST_VECTOR_ZVFBFWMA"):
        monkeypatch.setenv(name, "1")
    monkeypatch.setenv("FROST_VECTOR_BF16_ROLLING", rolling)
    monkeypatch.setenv("FROST_VECTOR_ZVFH", "0")
    packer = _load_module(SBI_PACKER)
    dts = packer.gen_dts(
        clk_hz=100_000_000,
        initrd_range=None,
        bootargs="",
        model="test",
        board="vcu118",
        vector=True,
    )
    isa = re.search(r'riscv,isa = "([^"]+)"', dts)
    extensions = re.search(r"riscv,isa-extensions = ([^;]+);", dts)
    assert isa is not None and extensions is not None
    bf16 = {"zfbfmin", "zvfbfmin", "zvfbfwma"}
    for tokens in (isa[1].split("_"), re.findall(r'"([^"]+)"', extensions[1])):
        assert {"zfh", "zfhmin", "zvfhmin"}.issubset(tokens)
        assert "zvfh" not in tokens
        assert bf16.issubset(tokens)

    # Explicit opt-out strips all BF16 tokens from both ISA properties.
    for name in ("FROST_ZFBFMIN", "FROST_VECTOR_ZVFBFMIN", "FROST_VECTOR_ZVFBFWMA"):
        monkeypatch.setenv(name, "0")
    monkeypatch.setenv("FROST_VECTOR_BF16_ROLLING", "0")
    dts_off = packer.gen_dts(
        clk_hz=100_000_000,
        initrd_range=None,
        bootargs="",
        model="test",
        board="vcu118",
        vector=True,
    )
    isa_off = re.search(r'riscv,isa = "([^"]+)"', dts_off)
    ext_off = re.search(r"riscv,isa-extensions = ([^;]+);", dts_off)
    assert isa_off is not None and ext_off is not None
    for tokens in (isa_off[1].split("_"), re.findall(r'"([^"]+)"', ext_off[1])):
        assert {"zfh", "zfhmin", "zvfhmin"}.issubset(tokens)
        assert bf16.isdisjoint(tokens)


def _strip_dts_isa_token(dts: str, prop: str, token: str) -> str:
    """Remove a single extension token from one CPU ISA property in a DTS."""
    if prop == "riscv,isa":
        match = re.search(r'(riscv,isa = ")([^"]+)(";)', dts)
        assert match is not None
        needle = f"_{token}"
        assert needle in match.group(2)
        updated = match.group(2).replace(needle, "", 1)
        return (
            dts[: match.start()]
            + match.group(1)
            + updated
            + match.group(3)
            + dts[match.end() :]
        )
    assert prop == "riscv,isa-extensions"
    match = re.search(r"(riscv,isa-extensions = )([^;]+)(;)", dts, re.S)
    assert match is not None
    needle = f'"{token}", '
    if needle in match.group(2):
        updated = match.group(2).replace(needle, "", 1)
    else:
        alt = f', "{token}"'
        assert alt in match.group(2)
        updated = match.group(2).replace(alt, "", 1)
    return (
        dts[: match.start()]
        + match.group(1)
        + updated
        + match.group(3)
        + dts[match.end() :]
    )


def _add_dts_isa_token(dts: str, prop: str, token: str) -> str:
    """Append a single extension token to one CPU ISA property in a DTS."""
    if prop == "riscv,isa":
        match = re.search(r'(riscv,isa = ")([^"]+)(";)', dts)
        assert match is not None
        updated = f"{match.group(2)}_{token}"
        return (
            dts[: match.start()]
            + match.group(1)
            + updated
            + match.group(3)
            + dts[match.end() :]
        )
    assert prop == "riscv,isa-extensions"
    match = re.search(r"(riscv,isa-extensions = )([^;]+)(;)", dts, re.S)
    assert match is not None
    updated = f'{match.group(2)}, "{token}"'
    return (
        dts[: match.start()]
        + match.group(1)
        + updated
        + match.group(3)
        + dts[match.end() :]
    )


def _drop_dts_isa_property(dts: str, prop: str) -> str:
    """Remove either riscv,isa or riscv,isa-extensions from a DTS."""
    pattern = (
        r'\n[ \t]*riscv,isa = "[^"]+";'
        if prop == "riscv,isa"
        else r"\n[ \t]*riscv,isa-extensions = [^;]+;"
    )
    edited, count = re.subn(pattern, "", dts, count=1, flags=re.S)
    assert count == 1
    return edited


def test_vcu118_metadata_per_property_isa_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-property ISA helpers keep riscv,isa and riscv,isa-extensions distinct."""
    for name in (
        "FROST_ZFBFMIN",
        "FROST_VECTOR_ZVFBFMIN",
        "FROST_VECTOR_ZVFBFWMA",
        "FROST_VECTOR_BF16_ROLLING",
        "FROST_VECTOR_ZVFH",
    ):
        monkeypatch.delenv(name, raising=False)
    packer = _load_module(SBI_PACKER)
    meta = _load_module(REPO_ROOT / "fpga/common/vcu118_metadata.py")
    base_dts = packer.gen_dts(
        clk_hz=packer.X3_CLK_HZ,
        initrd_range=None,
        bootargs="",
        model="per-prop",
        board="x3",
        vector=True,
    )
    divergent_dts = _strip_dts_isa_token(base_dts, "riscv,isa-extensions", "zvfbfwma")
    divergent_dtb = packer.compile_dtb(divergent_dts, tmp_path, "dtc")

    info = meta.fdt_cpu_isa_info(divergent_dtb)
    assert list(info["properties"]) == ["riscv,isa", "riscv,isa-extensions"]
    assert "zvfbfwma" in info["properties"]["riscv,isa"]
    assert "zvfbfwma" not in info["properties"]["riscv,isa-extensions"]

    per_prop = meta.verify_dtb_vector_properties(
        divergent_dtb, expected_vector=True, expected_vlen=256, source="divergent"
    )
    assert list(per_prop) == ["riscv,isa", "riscv,isa-extensions"]
    assert "zvfbfwma" in per_prop["riscv,isa"]
    assert "zvfbfwma" not in per_prop["riscv,isa-extensions"]
    # Union interface remains intact for discovery callers.
    union = meta.verify_dtb_vector_config(
        divergent_dtb, expected_vector=True, expected_vlen=256, source="divergent"
    )
    assert "zvfbfwma" in union
    assert union == per_prop["riscv,isa"] | per_prop["riscv,isa-extensions"]

    for dropped, kept in (
        ("riscv,isa", "riscv,isa-extensions"),
        ("riscv,isa-extensions", "riscv,isa"),
    ):
        single_dtb = packer.compile_dtb(
            _drop_dts_isa_property(base_dts, dropped), tmp_path, "dtc"
        )
        single = meta.verify_dtb_vector_properties(
            single_dtb, expected_vector=True, expected_vlen=256, source=kept
        )
        assert list(single) == [kept]
        assert {"zfbfmin", "zvfbfmin", "zvfbfwma"}.issubset(single[kept])


@pytest.mark.parametrize(
    ("board", "vector"),
    [("x3", True), ("vcu118", True), ("vcu118", False), ("x3", False)],
)
def test_supplied_dtb_bf16_checked_per_property(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    board: str,
    vector: bool,
) -> None:
    """Supplied DTB validation checks BF16 extensions in each ISA property individually."""
    for name in (
        "FROST_ZFBFMIN",
        "FROST_VECTOR_ZVFBFMIN",
        "FROST_VECTOR_ZVFBFWMA",
        "FROST_VECTOR_BF16_ROLLING",
        "FROST_VECTOR_ZVFH",
    ):
        monkeypatch.delenv(name, raising=False)
    packer = _load_module(SBI_PACKER)
    monkeypatch.setattr(packer, "build_shim", lambda *args: b"\x13\x00\x00\x00")
    monkeypatch.setattr(packer, "write_images", lambda *args: 0)
    clk_hz = (
        packer.X3_CLK_HZ
        if board == "x3"
        else (packer.VCU118_VECTOR_CLK_HZ if vector else packer.VCU118_CLK_HZ)
    )
    base_dts = packer.gen_dts(
        clk_hz=clk_hz,
        initrd_range=None,
        bootargs="",
        model="bf16-check",
        board=board,
        vector=vector,
    )
    base_dtb = packer.compile_dtb(base_dts, tmp_path, "dtc")

    def validate(dts: str) -> None:
        dtb = packer.compile_dtb(dts, tmp_path, "dtc")
        packer.validate_platform_dtb(
            dtb,
            board=board,
            vector=vector,
            vlen=256,
            clk_hz=clk_hz,
            mem_limit=packer.MEM_SIZE,
            source="supplied.dtb",
        )

    # Intact supplied DTB passes both direct validation and packer CLI.
    validate(base_dts)
    fw = tmp_path / "fw"
    image = tmp_path / "Image"
    fw.write_bytes(b"fw")
    image.write_bytes(_linux_image(packer, 0x400000))
    intact_path = tmp_path / "intact.dtb"
    intact_path.write_bytes(base_dtb)
    cli_base = [
        "--firmware",
        str(fw),
        "--payload",
        str(image),
        "--board",
        board,
        "--vector" if vector else "--no-vector",
        "--clk",
        str(clk_hz),
    ]
    assert (
        packer.main(
            [*cli_base, "--dtb", str(intact_path), "--out", str(tmp_path / "out_ok")]
        )
        == 0
    )

    # Deleting any published BF16 token from either property must fail at the CLI.
    published = ("zfbfmin", "zvfbfmin", "zvfbfwma") if vector else ("zfbfmin",)
    for ext in published:
        for prop in ("riscv,isa-extensions", "riscv,isa"):
            bad_path = tmp_path / f"drop_{ext}_{prop}.dtb"
            changed_dts = _strip_dts_isa_token(base_dts, prop, ext)
            bad_path.write_bytes(packer.compile_dtb(changed_dts, tmp_path, "dtc"))
            with pytest.raises(
                ValueError,
                match=f"DTB {prop} BF16 extensions disagree with the qualified build",
            ):
                packer.main(
                    [
                        *cli_base,
                        "--dtb",
                        str(bad_path),
                        "--out",
                        str(tmp_path / f"out_bad_{ext}_{prop}"),
                    ]
                )

    # The legacy ISA string accepts version suffixes on extension tokens.
    for ext in (*published, *(("zvfh",) if vector else ())):
        versioned_isa, count = re.subn(
            rf'(?<=_){ext}(?=_|")', f"{ext}1p0", base_dts, count=1
        )
        assert count == 1, ext
        validate(versioned_isa)

    # Single-property DTBs still pass when complete and fail when missing a BF16 token.
    check_ext = "zvfbfwma" if vector else "zfbfmin"
    for dropped, kept in (
        ("riscv,isa", "riscv,isa-extensions"),
        ("riscv,isa-extensions", "riscv,isa"),
    ):
        sole = _drop_dts_isa_property(base_dts, dropped)
        validate(sole)
        with pytest.raises(
            ValueError,
            match=f"DTB {kept} BF16 extensions disagree with the qualified build",
        ):
            validate(_strip_dts_isa_token(sole, kept, check_ext))

    if vector:
        # Generic packing preserves the optional DOT4 policy when BF16 matches.
        no_zvqdotq = _strip_dts_isa_token(
            _strip_dts_isa_token(base_dts, "riscv,isa", "zvqdotq"),
            "riscv,isa-extensions",
            "zvqdotq",
        )
        validate(no_zvqdotq)
        no_dot4 = _strip_dts_isa_token(
            _strip_dts_isa_token(no_zvqdotq, "riscv,isa", "zvdot4a8i"),
            "riscv,isa-extensions",
            "zvdot4a8i",
        )
        validate(no_dot4)

        # The extension list requires the exact BF16 token.
        versioned_ext = base_dts.replace('"zvfbfwma"', '"zvfbfwma1p0"', 1)
        assert versioned_ext != base_dts
        with pytest.raises(
            ValueError,
            match="DTB riscv,isa-extensions BF16 extensions disagree with the qualified build",
        ):
            validate(versioned_ext)


def test_supplied_dtb_non_bf16_partial_rolling_and_disabled_zvfh_per_property(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valid non-BF16, partial, rolling, and Zvfh=0 builds check each property alone."""
    switches = (
        "FROST_ZFBFMIN",
        "FROST_VECTOR_ZVFBFMIN",
        "FROST_VECTOR_ZVFBFWMA",
        "FROST_VECTOR_BF16_ROLLING",
        "FROST_VECTOR_ZVFH",
    )
    packer = _load_module(SBI_PACKER)

    def set_env(**values: str) -> None:
        for name in switches:
            monkeypatch.delenv(name, raising=False)
        for name, value in values.items():
            monkeypatch.setenv(name, value)

    def make_and_check(*, board: str, vector: bool, clk_hz: int) -> tuple[str, Any]:
        dts = packer.gen_dts(
            clk_hz=clk_hz,
            initrd_range=None,
            bootargs="",
            model="bf16-nondefault",
            board=board,
            vector=vector,
        )

        def check(text: str) -> None:
            packer.validate_platform_dtb(
                packer.compile_dtb(text, tmp_path, "dtc"),
                board=board,
                vector=vector,
                vlen=256,
                clk_hz=clk_hz,
                mem_limit=packer.MEM_SIZE,
                source="nondefault.dtb",
            )

        check(dts)
        return dts, check

    # 1. Valid non-BF16 vector build: injecting any BF16 token into one property fails.
    set_env(
        FROST_ZFBFMIN="0",
        FROST_VECTOR_ZVFBFMIN="0",
        FROST_VECTOR_ZVFBFWMA="0",
    )
    vec_off_dts, check_vec_off = make_and_check(
        board="vcu118", vector=True, clk_hz=packer.VCU118_VECTOR_CLK_HZ
    )
    for ext in ("zfbfmin", "zvfbfmin", "zvfbfwma"):
        for prop in ("riscv,isa", "riscv,isa-extensions"):
            with pytest.raises(
                ValueError,
                match=f"DTB {prop} BF16 extensions disagree with the qualified build",
            ):
                check_vec_off(_add_dts_isa_token(vec_off_dts, prop, ext))

    # 2. Valid non-BF16 scalar build: injecting zfbfmin into one property fails.
    set_env(FROST_ZFBFMIN="0")
    scalar_off_dts, check_scalar_off = make_and_check(
        board="vcu118", vector=False, clk_hz=packer.VCU118_CLK_HZ
    )
    for prop in ("riscv,isa", "riscv,isa-extensions"):
        with pytest.raises(
            ValueError,
            match=f"DTB {prop} BF16 extensions disagree with the qualified build",
        ):
            check_scalar_off(_add_dts_isa_token(scalar_off_dts, prop, "zfbfmin"))

    # 3. Read-ahead requires the same tokens in both properties.
    set_env(FROST_VECTOR_BF16_ROLLING="1")
    rolling_dts, check_rolling = make_and_check(
        board="x3", vector=True, clk_hz=packer.X3_CLK_HZ
    )
    for ext in ("zfbfmin", "zvfbfmin", "zvfbfwma"):
        for prop in ("riscv,isa", "riscv,isa-extensions"):
            with pytest.raises(
                ValueError,
                match=f"DTB {prop} BF16 extensions disagree with the qualified build",
            ):
                check_rolling(_strip_dts_isa_token(rolling_dts, prop, ext))

    # 4. Partial qualified BF16 (minima only, no MAC): single-property overclaim or drop fails.
    set_env(FROST_VECTOR_ZVFBFWMA="0")
    minima_dts, check_minima = make_and_check(
        board="x3", vector=True, clk_hz=packer.X3_CLK_HZ
    )
    for prop in ("riscv,isa", "riscv,isa-extensions"):
        with pytest.raises(
            ValueError,
            match=f"DTB {prop} BF16 extensions disagree with the qualified build",
        ):
            check_minima(_add_dts_isa_token(minima_dts, prop, "zvfbfwma"))
        with pytest.raises(
            ValueError,
            match=f"DTB {prop} BF16 extensions disagree with the qualified build",
        ):
            check_minima(_strip_dts_isa_token(minima_dts, prop, "zvfbfmin"))

    # 5. Disabled Zvfh: advertising zvfh in either property alone fails naming that property.
    set_env(FROST_VECTOR_ZVFH="0")
    no_zvfh_dts, check_no_zvfh = make_and_check(
        board="x3", vector=True, clk_hz=packer.X3_CLK_HZ
    )
    for prop in ("riscv,isa", "riscv,isa-extensions"):
        with pytest.raises(ValueError, match=f"DTB {prop} advertises disabled Zvfh"):
            check_no_zvfh(_add_dts_isa_token(no_zvfh_dts, prop, "zvfh"))


@pytest.mark.parametrize("vlen", [128, 256, 512])
def test_vcu118_vector_device_tree_names_zvl_up_to_vlen(vlen: int) -> None:
    """VLEN selects both the Zvl*b names and the BF16 read schedule."""
    packer = _load_module(SBI_PACKER)
    dts = packer.gen_dts(
        clk_hz=100_000_000,
        initrd_range=None,
        bootargs="",
        model="frost",
        board="vcu118",
        vector=True,
        vlen=vlen,
    )
    isa_match = re.search(r'riscv,isa = "([^"]+)"', dts)
    assert isa_match is not None
    isa = isa_match.group(1)
    zvl = [ext for ext in isa.split("_") if re.fullmatch(r"zvl\d+b", ext)]
    assert zvl == [f"zvl{bits}b" for bits in (32, 64, 128, 256, 512) if bits <= vlen]
    plain = [ext for ext in isa.split("_") if not re.fullmatch(r"zvl\d+b", ext)]
    base = [
        ext
        for ext in packer.X3_ISA_STRING.split("_")
        if not re.fullmatch(r"zvl\d+b", ext)
    ]
    assert set(packer.BF16_EXTENSIONS) <= set(plain)
    assert plain == base
    if vlen == 256:
        assert isa == packer.X3_ISA_STRING


@pytest.mark.parametrize(
    "argv, expected",
    [
        ([], 200_000_000),
        (["--clk", "100000000"], 100_000_000),
        (["--clk", "2000000", "--simulation"], 2_000_000),
        (["--clk", "2000000"], "100000000 or 200000000 Hz (got 2000000)"),
        (["--vector", "--clk", "100000000"], 100_000_000),
        (["--vector", "--clk", "162500000"], "100000000 Hz (got 162500000)"),
    ],
)
def test_packer_vcu118_clock(
    capsys: pytest.CaptureFixture[str], argv: list[str], expected: int | str
) -> None:
    """The packer takes the clocks VCU118 bitstreams have, and any in simulation."""
    packer = _load_module(SBI_PACKER)
    command = ["--firmware", "fw", "--payload", "img", "--board", "vcu118", *argv]
    if isinstance(expected, int):
        assert packer.parse_args(command).clk == expected
        return
    with pytest.raises(SystemExit):
        packer.parse_args(command)
    assert expected in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv,expected_err",
    [
        (["--board", "x3", "--vlen", "512"], "X3 vector device trees require VLEN 256"),
        (["--board", "x3", "--vlen", "128"], "X3 vector device trees require VLEN 256"),
        (
            ["--board", "vcu118", "--vlen", "128"],
            "--vlen requires a vector device tree",
        ),
        (
            ["--board", "vcu118", "--vlen", "256"],
            "--vlen requires a vector device tree",
        ),
        (
            ["--board", "x3", "--no-vector", "--vlen", "256"],
            "--vlen requires a vector device tree",
        ),
    ],
)
def test_packer_rejects_invalid_vlen_combinations(
    capsys: pytest.CaptureFixture[str], argv: list[str], expected_err: str
) -> None:
    """frost_boot_image.py rejects --vlen on x3 != 256 and scalar trees."""
    packer = _load_module(SBI_PACKER)
    with pytest.raises(SystemExit) as stopped:
        packer.parse_args(["--firmware", "fw", "--payload", "img", *argv])
    assert stopped.value.code == 2
    assert expected_err in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv, expected",
    [
        (
            ["--board", "x3", "--rvy-hybrid", "--mem-size", "0x40000000"],
            "below the capability tag table: --mem-size at most 0x3f800000",
        ),
        (
            ["--board", "vcu118", "--vector", "--clk", "125000000"],
            "requires a CPU clock of 100000000 Hz",
        ),
        (
            ["--board", "vcu118", "--rvy-hybrid", "--mem-size", "0x80000000"],
            "below the capability tag table",
        ),
        (
            ["--board", "vcu118", "--rvy-purecap"],
            "--rvy-purecap checks a tree given with --dtb",
        ),
        (
            ["--rvy-purecap", "--dtb", "t.dtb", "--mem-size", "0x40000000"],
            "--rvy-purecap: memory must end below the capability tag table: "
            "--mem-size at most 0x3f800000",
        ),
        (["--rvy-hybrid", "--rvy-purecap", "--dtb", "t.dtb"], "not allowed with"),
        (["--extra", "Image"], "FILE@ADDRESS"),
        (["--extra", "Image@0x1000"], "FILE@ADDRESS"),
    ],
)
def test_packer_rejects_invalid_hybrid_and_extra_options(
    capsys: pytest.CaptureFixture[str], argv: list[str], expected: str
) -> None:
    """Capability designs bound the memory size; --extra needs a DDR address."""
    packer = _load_module(SBI_PACKER)
    command = ["--firmware", "fw", "--payload", "img", *argv]
    with pytest.raises(SystemExit):
        packer.parse_args(command)
    assert expected in capsys.readouterr().err


def test_packer_hybrid_tree_matches_the_board_generator() -> None:
    """--rvy-hybrid advertises what gen_device_tree.py gives the hybrid build."""
    packer = _load_module(SBI_PACKER)
    trees = _load_module(REPO_ROOT / "boards/vcu118/dts/gen_device_tree.py")
    dts = packer.gen_dts(
        clk_hz=100_000_000,
        initrd_range=None,
        bootargs="",
        model="hybrid",
        board="vcu118",
        rvy_hybrid=True,
    )
    isa, extensions = trees.advertised("hybrid-linux")
    assert f'riscv,isa = "{isa}";' in dts
    assert set(packer.rvy_hybrid_extensions()) == set(extensions)
    # Integer Pointer Mode has pointer masking.
    assert "ssnpm" in extensions
    assert "svpbmt" in extensions and "v" not in extensions


def test_packer_hybrid_vector_tree_has_both_extension_sets() -> None:
    """--rvy-hybrid --vector advertises the vector build's and the hybrid's names."""
    packer = _load_module(SBI_PACKER)
    trees = _load_module(REPO_ROOT / "boards/vcu118/dts/gen_device_tree.py")
    scalar = set(packer.ISA_EXTENSIONS)
    vector = set(packer.X3_ISA_EXTENSIONS)
    memory = ["--mem-size", str(packer.RVY_MEM_LIMITS["vcu118"])]
    command = ["--firmware", "fw", "--payload", "img", "--board", "vcu118"]
    command += ["--vector", "--rvy-hybrid", *memory]
    assert packer.parse_args(command).clk == 125_000_000
    for clock in (100_000_000, 150_000_000, 162_500_000):
        args = packer.parse_args([*command, "--clk", str(clock)])
        dts = packer.gen_dts(
            clk_hz=args.clk,
            initrd_range=None,
            bootargs="",
            model="hybrid vector",
            board="vcu118",
            vector=args.vector,
            rvy_hybrid=args.rvy_hybrid,
        )
        listed = re.search(r"riscv,isa-extensions = ([^;]+);", dts)
        assert listed is not None
        names = re.findall(r'"([^"]+)"', listed[1])
        assert len(names) == len(set(names))
        hybrid = set(packer.rvy_hybrid_extensions())
        assert set(names) == vector | (hybrid - scalar)
        # The purecap U-Boot's tree names the same (sw/uboot/purecap.mk).
        isa, listed_by_board = trees.advertised("hybrid-linux-vector")
        assert set(names) == set(listed_by_board)
        assert f'riscv,isa = "{isa}";' in dts
        # The only pointer-masking extension the hart has is Ssnpm.
        masking = {"smmpm", "smnpm", "ssnpm", "sspm", "supm"}
        assert set(names) & masking == hybrid & masking == {"ssnpm"}
        assert f"timebase-frequency = <{clock}>;" in dts


def test_packer_x3_hybrid_tree_adds_the_hybrid_names() -> None:
    """The X3 hybrid tree has the X3 vector build's names and the hybrid's."""
    packer = _load_module(SBI_PACKER)
    limit = packer.RVY_MEM_LIMITS["x3"]
    command = ["--firmware", "fw", "--payload", "img", "--board", "x3"]
    command += ["--rvy-hybrid", "--mem-size", str(limit), "--clk", "161132812"]
    args = packer.parse_args(command)
    dts = packer.gen_dts(
        clk_hz=args.clk,
        initrd_range=None,
        bootargs="",
        model="hybrid",
        mem_size=args.mem_size,
        board="x3",
        vector=args.vector,
        rvy_hybrid=args.rvy_hybrid,
    )
    listed = re.search(r"riscv,isa-extensions = ([^;]+);", dts)
    assert listed is not None
    names = re.findall(r'"([^"]+)"', listed[1])
    assert len(names) == len(set(names))
    added = {"y", "zca", "zcd", "zylg", "zyhybrid", "svyrg"}
    assert set(names) == set(packer.X3_ISA_EXTENSIONS) | added
    assert f"0x{limit:08x}>;" in dts


@pytest.mark.parametrize(
    "board, vector, plain, hybrid",
    (
        ("vcu118", False, 200_000_000, 100_000_000),
        ("vcu118", True, 100_000_000, 125_000_000),
        ("x3", False, 322_265_625, 322_265_625),
    ),
)
def test_packer_default_clock_is_the_one_the_design_is_built_with(
    board: str, vector: bool, plain: int, hybrid: int
) -> None:
    """Without --clk the packer and the loader name the same clock."""
    packer = _load_module(SBI_PACKER)
    loader = _load_script("default_clock_loader", LOADER)
    command = ["--firmware", "fw", "--payload", "img", "--board", board]
    command += ["--mem-size", str(packer.RVY_MEM_LIMITS[board])]
    if vector:
        command.append("--vector")
    for option, clock in (([], plain), (["--rvy-hybrid"], hybrid)):
        assert packer.parse_args([*command, *option]).clk == clock
        assert loader.board_clock_freq(
            board, {}, vector=vector, rvy_hybrid=bool(option)
        ) == (clock, False)


@pytest.mark.parametrize("board, ddr_bytes", (("vcu118", 2 << 30), ("x3", 1 << 30)))
def test_packer_memory_limits_end_below_the_tag_table(
    board: str, ddr_bytes: int
) -> None:
    """The tag table holds one bit for each 16 bytes of the board's DDR."""
    packer = _load_module(SBI_PACKER)
    assert packer.RVY_MEM_LIMITS[board] == ddr_bytes - ddr_bytes // 128


def test_packer_supplied_tree_must_name_the_selected_design(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--dtb packs the tree of the selected design and refuses the others'."""
    packer = _load_module(SBI_PACKER)
    fw = tmp_path / "fw"
    image = tmp_path / "Image"
    fw.write_bytes(b"fw")
    image.write_bytes(_linux_image(packer, 0x400000))
    monkeypatch.setattr(packer, "write_images", lambda *args: 0)

    def pack(name: str, *args: str) -> Path:
        out = tmp_path / name
        command = ["--firmware", str(fw), "--payload", str(image), "--out", str(out)]
        assert packer.main([*command, *args]) == 0
        return out / "frost.dtb"

    plain = pack("plain")
    hybrid = pack("hybrid", "--rvy-hybrid")
    supplied = pack("hybrid-supplied", "--rvy-hybrid", "--dtb", str(hybrid))
    assert supplied.read_bytes() == hybrid.read_bytes()
    assert (
        pack("plain-supplied", "--dtb", str(plain)).read_bytes() == plain.read_bytes()
    )
    with pytest.raises(ValueError, match="not those of the RVY hybrid design"):
        pack("plain-on-hybrid", "--rvy-hybrid", "--dtb", str(plain))
    with pytest.raises(ValueError, match="not those of a design without RVY"):
        pack("hybrid-on-plain", "--dtb", str(hybrid))
    if shutil.which("dtc") is None:
        return
    # The purecap-only design's tree is the board's committed one.
    boards = REPO_ROOT / "boards/vcu118/dts"
    purecap = tmp_path / "purecap.dtb"
    subprocess.run(
        ["dtc", "-I", "dts", "-O", "dtb", "-o", str(purecap)]
        + ["frost_vcu118_purecap.dts"],
        cwd=boards,
        check=True,
        capture_output=True,
    )
    board = ("--board", "vcu118", "--mem-size", "0x7f000000", "--clk", "200000000")
    supplied = pack("purecap", *board, "--rvy-purecap", "--dtb", str(purecap))
    assert supplied.read_bytes() == purecap.read_bytes()
    with pytest.raises(ValueError, match="not those of a design without RVY"):
        pack("purecap-on-plain", *board, "--dtb", str(purecap))
    with pytest.raises(ValueError, match="not those of the RVY hybrid design"):
        pack("purecap-on-hybrid", *board, "--rvy-hybrid", "--dtb", str(purecap))
    with pytest.raises(ValueError, match="not those of the purecap-only RVY design"):
        pack("plain-on-purecap", "--rvy-purecap", "--dtb", str(plain))
    with pytest.raises(ValueError, match="not those of the purecap-only RVY design"):
        pack("hybrid-on-purecap", "--rvy-purecap", "--dtb", str(hybrid))


def test_packer_places_extra_images(tmp_path: Path) -> None:
    """--extra images go above the others, checked for overlap and memory."""
    packer = _load_module(SBI_PACKER)
    layout = packer.plan_layout(0x1000)
    base = layout.dtb_offset + packer.DTB_SLOT_BYTES
    extras = [(base, b"kernel00"), (base + 0x100, b"initrd00")]
    packer.check_extras(layout, extras, None, packer.MEM_SIZE)
    words = packer.write_images(
        tmp_path, layout, b"shim", b"firmware", b"payload0", b"dtb0", None, extras
    )
    assert words == (base + 0x108) // 4
    dense = (tmp_path / "sw_ddr.txt").read_text().split()
    assert dense[base // 4 : base // 4 + 2] == packer.to_words(b"kernel00")
    for bad in ([(base - 4, b"kernel00")], [(base, bytes(0x104)), extras[1]]):
        with pytest.raises(ValueError, match="overlaps"):
            packer.check_extras(layout, bad, None, packer.MEM_SIZE)
    with pytest.raises(ValueError, match="overrun"):
        packer.check_extras(layout, extras, None, base + 0x104)


def test_packer_extra_bootargs_and_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Append --extra-bootargs cleanly, preserve default bytes, and reject bad input."""
    packer = _load_module(SBI_PACKER)
    fw = tmp_path / "fw"
    image = tmp_path / "Image"
    fw.write_bytes(b"fw")
    image.write_bytes(_linux_image(packer, 0x400000))
    common = ["--firmware", str(fw), "--payload", str(image)]
    monkeypatch.setattr(packer, "write_images", lambda *args: 0)

    def pack(name: str, *args: str) -> bytes:
        out = tmp_path / name
        assert packer.main([*common, "--out", str(out), *args]) == 0
        return (out / "frost.dtb").read_bytes()

    nfs = ("--nfsroot", "192.0.2.1:/srv/nfs/debian", "--ip", "192.0.2.2")
    base_dtb = pack("base", *nfs)
    empty_dtb = pack("empty", *nfs, "--extra-bootargs", "")
    assert empty_dtb == base_dtb

    extra = "systemd.mask=cron.service systemd.mask=apt-daily.timer"
    masked_dtb = pack("masked", *nfs, "--extra-bootargs", extra)
    expected = (
        f"{packer.nfsroot_bootargs('192.0.2.1:/srv/nfs/debian', '192.0.2.2')} {extra}"
    )
    assert expected.encode() + b"\x00" in masked_dtb

    dtb = tmp_path / "supplied.dtb"
    dtb.write_bytes(base_dtb)
    with pytest.raises(SystemExit):
        packer.main(
            [
                *common,
                "--out",
                str(tmp_path / "bad-dtb"),
                "--dtb",
                str(dtb),
                "--extra-bootargs",
                extra,
            ]
        )
    for bad in ('a"b', "a\\b", "a\nb", "a\rb", "a\x00b", "a\tb", "a\x7fb"):
        with pytest.raises(ValueError, match="invalid in a device tree string"):
            packer.append_bootargs("earlycon", bad)

    # RISC-V COMMAND_LINE_SIZE is 1024 including the terminating NUL.
    fit = "x" * (packer.COMMAND_LINE_SIZE - 1 - len("earlycon "))
    assert len(packer.append_bootargs("earlycon", fit)) == packer.COMMAND_LINE_SIZE - 1
    with pytest.raises(ValueError, match="COMMAND_LINE_SIZE"):
        packer.append_bootargs("earlycon", fit + "x")
    with pytest.raises(SystemExit):
        packer.main(
            [
                *common,
                "--out",
                str(tmp_path / "too-long"),
                *nfs,
                "--extra-bootargs",
                "x" * packer.COMMAND_LINE_SIZE,
            ]
        )

    # Literal '$' and leading '-' survive Make, stamp, and packer argv intact.
    for value in ("audit.literal=$FROST_REV8_LITERAL", "-dash opt"):
        dtb_bytes = pack(f"raw-{len(value)}", *nfs, f"--extra-bootargs={value}")
        expected_raw = (
            f"{packer.nfsroot_bootargs('192.0.2.1:/srv/nfs/debian', '192.0.2.2')} "
            f"{value}"
        )
        assert expected_raw.encode() + b"\x00" in dtb_bytes

    fake_initrd = tmp_path / "initrd"
    fake_initrd.write_bytes(b"initrd")

    def run_make(
        extra_value: str | None, *targets: str
    ) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k != "FROST_LINUX_EXTRA_BOOTARGS"}
        if extra_value is not None:
            env["FROST_LINUX_EXTRA_BOOTARGS"] = extra_value
        return subprocess.run(
            [
                "make",
                "-s",
                "-f",
                str(APPS / "linux_boot" / "Makefile"),
                f"FROST_ROOT={REPO_ROOT}",
                f"FROST_LINUX_KERNEL={image}",
                f"FROST_LINUX_INITRD={fake_initrd}",
                f"FW_JUMP={fw}",
                *targets,
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    for value in ("audit.literal=$FROST_REV8_LITERAL", "-dash opt"):
        stamp_res = run_make(value, ".pack-config.stamp")
        assert stamp_res.returncode == 0, stamp_res.stderr
        stamp = (tmp_path / ".pack-config.stamp").read_text()
        assert f"extra_bootargs=set:{value}\n" in stamp
        plan_res = run_make(
            value,
            "-n",
            "-B",
            "-o",
            str(image),
            "-o",
            str(fake_initrd),
            "-o",
            str(fw),
            "sw_ddr.mem",
        )
        assert plan_res.returncode == 0, plan_res.stderr
        assert '--extra-bootargs="$FROST_LINUX_EXTRA_BOOTARGS"' in plan_res.stdout

    empty_stamp = run_make("", ".pack-config.stamp")
    assert empty_stamp.returncode == 0, empty_stamp.stderr
    assert "extra_bootargs=set:\n" in (tmp_path / ".pack-config.stamp").read_text()
    empty_plan = run_make(
        "",
        "-n",
        "-B",
        "-o",
        str(image),
        "-o",
        str(fake_initrd),
        "-o",
        str(fw),
        "sw_ddr.mem",
    )
    assert empty_plan.returncode == 0, empty_plan.stderr
    assert "--extra-bootargs" not in empty_plan.stdout


def test_packer_validates_vlen_with_custom_dtb(tmp_path: Path) -> None:
    """--vlen together with --dtb accepts matching Zvl*b and rejects mismatches."""
    packer = _load_module(SBI_PACKER)
    firmware = bytes(range(256)) * 16
    payload = _linux_image(packer, image_size=0x400000, length=0x1000)
    fw_path = tmp_path / "fw_jump.bin"
    img_path = tmp_path / "Image"
    fw_path.write_bytes(firmware)
    img_path.write_bytes(payload)

    def build_dtb(tag: str, *, vector: bool, vlen: int) -> Path:
        sub = tmp_path / f"dtb_{tag}"
        sub.mkdir()
        dts = packer.gen_dts(
            clk_hz=100_000_000,
            initrd_range=None,
            bootargs=packer.DEFAULT_BOOTARGS,
            model=f"test-{tag}",
            board="vcu118",
            vector=vector,
            vlen=vlen,
        )
        packer.compile_dtb(dts, sub, "dtc")
        return sub / "frost.dtb"

    dtb_128 = build_dtb("v128", vector=True, vlen=128)
    dtb_256 = build_dtb("v256", vector=True, vlen=256)
    dtb_scalar = build_dtb("scalar", vector=False, vlen=256)

    common = [
        "--firmware",
        str(fw_path),
        "--payload",
        str(img_path),
        "--board",
        "vcu118",
        "--vector",
        "--vlen",
        "128",
    ]
    out_ok = tmp_path / "out_ok"
    assert packer.main([*common, "--dtb", str(dtb_128), "--out", str(out_ok)]) == 0
    assert (out_ok / "frost.dtb").read_bytes() == dtb_128.read_bytes()

    with pytest.raises(ValueError, match="advertises VLEN 256, expected VLEN 128"):
        packer.main(
            [*common, "--dtb", str(dtb_256), "--out", str(tmp_path / "out_bad_vlen")]
        )
    with pytest.raises(ValueError, match="requires 'v'"):
        packer.main(
            [*common, "--dtb", str(dtb_scalar), "--out", str(tmp_path / "out_scalar")]
        )


@pytest.mark.parametrize("board,other", [("x3", "vcu118"), ("vcu118", "x3")])
def test_dtb_without_board_compatible_names_one_platform(
    tmp_path: Path, board: str, other: str
) -> None:
    """Without a board compatible, VCU118 devices, or else Svpbmt, name the board."""
    packer = _load_module(SBI_PACKER)
    clock = 162_500_000
    tree = packer.gen_dts(
        clk_hz=clock, initrd_range=None, bootargs="", model="t", board=board
    ).replace(f'"frost,{board}", ', "")
    assert f"frost,{board}" not in tree and "svpbmt" in tree
    dtb = packer.compile_dtb(tree, tmp_path, "dtc")

    def check(platform: str) -> None:
        packer.validate_platform_dtb(
            dtb,
            board=platform,
            vector=board == "x3",
            vlen=256,
            clk_hz=clock,
            mem_limit=packer.MEM_SIZE,
            source="t.dtb",
        )

    check(board)
    with pytest.raises(ValueError, match="DTB platform does not match"):
        check(other)


@pytest.mark.parametrize("isa_property", ["riscv,isa", "riscv,isa-extensions"])
def test_legacy_x3_dtb_requires_svpbmt_agreement(
    tmp_path: Path, isa_property: str
) -> None:
    """Svpbmt identifies an unnamed X3 with one ISA property or two that agree."""
    packer = _load_module(SBI_PACKER)
    clock = 162_500_000
    tree = packer.gen_dts(
        clk_hz=clock, initrd_range=None, bootargs="", model="t", board="x3"
    ).replace('"frost,x3", ', "")
    match = re.search(rf"(?m)^[ \t]*{isa_property} = [^;]+;\n", tree)
    assert match is not None
    prop = match[0]
    without_svpbmt = re.sub(r',\s+"svpbmt"', "", prop.replace("_svpbmt", ""))
    assert prop != without_svpbmt

    def validate(text: str) -> int:
        return packer.validate_platform_dtb(
            packer.compile_dtb(text, tmp_path, "dtc"),
            board="x3",
            vector=True,
            vlen=256,
            clk_hz=clock,
            mem_limit=packer.MEM_SIZE,
            source="t.dtb",
        )

    assert validate(tree.replace(prop, "")) == packer.MEM_SIZE
    with pytest.raises(ValueError, match="ISA properties disagree on Svpbmt"):
        validate(tree.replace(prop, without_svpbmt))


@pytest.mark.parametrize("problem", ["board", "timebase", "nic-clock"])
def test_supplied_dtb_must_match_the_selected_platform(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    problem: str,
) -> None:
    """Reject foreign platform, timer or NIC data at both packaging entry points."""
    packer = _load_module(SBI_PACKER)
    tree = packer.gen_dts(
        clk_hz=100_000_000,
        initrd_range=None,
        bootargs="",
        model="foreign",
        board="x3" if problem == "board" else "vcu118",
        vector=True,
    )
    if problem == "timebase":
        tree = tree.replace(
            "timebase-frequency = <100000000>", "timebase-frequency = <200000000>"
        )
    elif problem == "nic-clock":
        node, separator, tail = tree.partition("ethernet@40030000")
        assert separator
        tree = (
            node
            + separator
            + tail.replace(
                "clock-frequency = <100000000>", "clock-frequency = <200000000>", 1
            )
        )
    dtb = tmp_path / "frost.dtb"
    packer.compile_dtb(tree, tmp_path, "dtc")
    payload = tmp_path / "payload"
    payload.write_bytes(b"test")
    monkeypatch.delenv("FPGA_CPU_CLK_FREQ", raising=False)
    diagnostic = {
        "board": "VCU118",
        "timebase": "timebase-frequency",
        "nic-clock": "clock-frequency",
    }[problem]
    with pytest.raises(ValueError, match=diagnostic):
        packer.main(
            [
                "--firmware",
                str(payload),
                "--payload",
                str(payload),
                "--out",
                str(tmp_path / "packed"),
                "--board",
                "vcu118",
                "--vector",
                "--dtb",
                str(dtb),
            ]
        )

    loader = _load_script("platform_check_loader", LOADER)
    monkeypatch.setattr(loader, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(loader, "board_ddr_bytes", lambda _: 2 << 30)
    (tmp_path / "sw/apps/linux_boot").mkdir(parents=True)
    monkeypatch.setattr(loader, "_linux_boot_preflight", lambda: None)
    monkeypatch.setattr(
        loader,
        "compile_app_for_board",
        lambda *a, **kw: pytest.fail("unexpected build"),
    )
    monkeypatch.delenv("FROST_CPU_CLK_HZ", raising=False)
    monkeypatch.delenv("FROST_LINUX_PREBUILT", raising=False)
    monkeypatch.setenv("FROST_LINUX_DTB", str(dtb))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(LOADER),
            "vcu118",
            "linux_boot",
            "--vector",
            "--no-rvy-hybrid",
            "--build-only",
        ],
    )
    with pytest.raises(SystemExit) as error:
        loader.main()
    assert error.value.code == 2 and diagnostic in capsys.readouterr().err


@pytest.mark.parametrize(
    "problem", ["disabled-hart", "implicit-scalar", "embedded-vector"]
)
def test_dtb_verifies_only_enabled_hart_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    """Preserve hart 0's ISA and enforce scalar and vector selections."""
    packer = _load_module(SBI_PACKER)
    verifier = _load_module(
        REPO_ROOT / "fpga/common/vcu118_metadata.py"
    ).verify_dtb_vector_config
    vector = problem == "disabled-hart"
    tree = packer.gen_dts(
        clk_hz=100_000_000 if vector else 200_000_000,
        initrd_range=None,
        bootargs="",
        model="hart-test",
        board="vcu118",
        vector=problem != "embedded-vector",
    )
    opts = ["--vector", "--vlen", "128"] if vector else ["--no-vector"]
    diagnostic = r"advertises VLEN 256" if vector else r"scalar target"
    if problem == "disabled-hart":
        disabled = """
        cpu@1 {
            device_type = "cpu";
            reg = <1>;
            status = "disabled";
            riscv,isa = "rv64imafdcv_zvl128b";
            riscv,isa-extensions = "v", "zvl128b";
        };
"""
        tree = tree.replace("\n\t};\n\n\tmemory@", disabled + "\t};\n\n\tmemory@", 1)
    elif problem == "embedded-vector":
        tree = tree.replace("rv64imafdc_", "rv64imafdc_zve32x_").replace(
            '"zfa"', '"zve32x", "zfa"', 1
        )
    dtb = packer.compile_dtb(tree, tmp_path, "dtc")
    payload = tmp_path / "payload"
    payload.write_bytes(b"test")
    monkeypatch.delenv("FPGA_CPU_CLK_FREQ", raising=False)
    with pytest.raises(ValueError, match=diagnostic):
        packer.main(
            [
                "--firmware",
                str(payload),
                "--payload",
                str(payload),
                "--out",
                str(tmp_path / "packed"),
                "--board",
                "vcu118",
                *opts,
                "--dtb",
                str(tmp_path / "frost.dtb"),
            ]
        )
    with pytest.raises(ValueError, match=diagnostic):
        verifier(
            dtb,
            expected_vector=vector,
            expected_vlen=128 if vector else 0,
            source="hart-test",
        )


@pytest.mark.parametrize("image", ["txt", "mem"])
def test_prebuilt_uses_dtb_at_shim_address(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    image: str,
) -> None:
    """Verify the handoff DTB even when an earlier compatible blob is staged."""
    packer = _load_module(SBI_PACKER)
    staged = tmp_path / "sw/apps/linux_boot"
    staged.mkdir(parents=True)
    layout = packer.plan_layout(0x1000)
    shim = packer.build_shim(staged, layout, "riscv64-linux-", "rv64ic_zicsr", "lp64")
    trees = {
        vlen: packer.compile_dtb(
            packer.gen_dts(
                clk_hz=100_000_000,
                bootargs="",
                initrd_range=None,
                model="test",
                board="vcu118",
                vector=True,
                vlen=vlen,
            ),
            staged,
            "dtc",
        )
        for vlen in (128, 256)
    }
    packer.write_images(staged, layout, shim, b"firmware", trees[256], trees[256], None)
    alternate = staged / "alternate"
    alternate.mkdir()
    packer.write_images(
        alternate, layout, shim, b"firmware", trees[256], trees[128], None
    )
    (alternate / f"sw_ddr.{image}").replace(staged / f"sw_ddr.{image}")

    loader = _load_script("prebuilt_check_loader", LOADER)
    monkeypatch.setattr(loader, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(loader, "board_ddr_bytes", lambda _: 2 << 30)
    monkeypatch.setattr(loader, "_linux_boot_preflight", lambda: None)
    monkeypatch.setattr(loader, "compile_app_for_board", lambda *a, **kw: True)
    monkeypatch.delenv("FROST_CPU_CLK_HZ", raising=False)
    monkeypatch.setenv("FROST_LINUX_PREBUILT", "1")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(LOADER),
            "vcu118",
            "linux_boot",
            "--vector",
            "--no-rvy-hybrid",
            "--build-only",
        ],
    )
    with pytest.raises(SystemExit) as error:
        loader.main()
    assert error.value.code == 2
    assert f"sw_ddr.{image}" in capsys.readouterr().err
    packer.write_images(staged, layout, shim, b"firmware", trees[128], trees[256], None)
    loader.main()

    # A larger payload moves the DTB while an older staged shim still points
    # to the original slot. Even a compatible DTB at the new slot is unusable.
    moved = packer.plan_layout(16 << 20)
    packer.write_images(staged, moved, shim, b"firmware", b"kernel", trees[256], None)
    with pytest.raises(SystemExit) as error:
        loader.main()
    assert error.value.code == 2 and "DTB at shim address" in capsys.readouterr().err


def test_loader_rejects_vector_clock_when_vector_flag_is_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reject a vector-only clock when an omitted vector flag selects scalar."""
    loader = _load_script("clock_check_loader", LOADER)
    monkeypatch.setattr(loader, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(loader, "_linux_boot_preflight", lambda: None)
    monkeypatch.setattr(
        loader,
        "compile_app_for_board",
        lambda *a, **kw: pytest.fail("unexpected build"),
    )
    monkeypatch.setenv("FROST_CPU_CLK_HZ", "125000000")
    monkeypatch.setattr(
        sys,
        "argv",
        [str(LOADER), "vcu118", "linux_boot", "--no-rvy-hybrid", "--build-only"],
    )
    with pytest.raises(SystemExit) as error:
        loader.main()
    assert error.value.code == 2 and "fixed CPU clock" in capsys.readouterr().err


def test_gen_dts_rejects_invalid_vlen_combinations() -> None:
    """gen_dts enforces board/vector applicability for VLEN."""
    packer = _load_module(SBI_PACKER)
    with pytest.raises(ValueError, match="X3 vector device trees require VLEN 256"):
        packer.gen_dts(
            clk_hz=300_000_000,
            initrd_range=None,
            bootargs="",
            model="t",
            board="x3",
            vlen=512,
        )
    with pytest.raises(ValueError, match="vector device tree"):
        packer.gen_dts(
            clk_hz=200_000_000,
            initrd_range=None,
            bootargs="",
            model="t",
            board="vcu118",
            vector=False,
            vlen=128,
        )


def test_vcu118_vector_device_tree_and_packer_settings(tmp_path: Path) -> None:
    """Opt-in VCU118 vector trees advertise V and the implemented Zv extensions."""
    packer = _load_module(SBI_PACKER)

    unimplemented_zv = {
        "zvks",
        "zvksc",
        "zvksed",
        "zvksg",
        "zvksh",
    }

    def assert_vcu118_vector_isa(isa_str: str, ext_tokens: tuple[str, ...]) -> None:
        assert isa_str == packer.X3_ISA_STRING
        assert ext_tokens == packer.X3_ISA_EXTENSIONS
        assert "v" in ext_tokens
        assert "svpbmt" in ext_tokens
        assert "_svpbmt" in isa_str
        zv_slice = tuple(ext for ext in ext_tokens if ext.startswith("zv"))
        assert zv_slice == packer.X3_VECTOR_EXTENSIONS
        assert len(zv_slice) == 32
        zv_binding = [ext for ext in zv_slice if not ext.startswith("zvl")]
        assert zv_binding == sorted(zv_binding)
        assert ext_tokens[ext_tokens.index("zkt") + 1] == "zvbb"
        assert ext_tokens[ext_tokens.index("smaia") - 1] == "zvl256b"
        assert not (unimplemented_zv & set(ext_tokens))

    # 1. Generated DTB for VCU118 --vector vs default scalar.
    vector_args = packer.parse_args(
        ["--firmware", "fw", "--payload", "img", "--board", "vcu118", "--vector"]
    )
    assert vector_args.vector is True
    vec_dts = packer.gen_dts(
        clk_hz=vector_args.clk,
        initrd_range=None,
        bootargs="",
        model="t",
        board="vcu118",
        vector=True,
    )
    vec_dir = tmp_path / "gen_vec"
    vec_dir.mkdir()
    packer.compile_dtb(vec_dts, vec_dir, "dtc")
    dtb = vec_dir / "frost.dtb"
    isa = subprocess.run(
        ["fdtget", "-t", "s", str(dtb), "/cpus/cpu@0", "riscv,isa"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    exts = tuple(
        subprocess.run(
            ["fdtget", "-t", "s", str(dtb), "/cpus/cpu@0", "riscv,isa-extensions"],
            check=True,
            capture_output=True,
            text=True,
        )
        .stdout.strip()
        .split()
    )
    assert_vcu118_vector_isa(isa, exts)
    for node, prop in (
        ("/cpus", "timebase-frequency"),
        ("/soc@0/serial@40001000", "clock-frequency"),
        ("/soc@0/ethernet@40030000", "clock-frequency"),
        ("/soc@0/ethernet@40022000", "clock-frequency"),
    ):
        val = subprocess.run(
            ["fdtget", "-t", "u", str(dtb), node, prop],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert int(val) == vector_args.clk

    # Packer CLI --vector / --no-vector parsing.
    assert (
        packer.parse_args(
            ["--firmware", "fw", "--payload", "img", "--board", "vcu118"]
        ).vector
        is False
    )
    assert (
        packer.parse_args(
            ["--firmware", "fw", "--payload", "img", "--board", "vcu118", "--vector"]
        ).vector
        is True
    )
    assert (
        packer.parse_args(
            ["--firmware", "fw", "--payload", "img", "--board", "vcu118", "--no-vector"]
        ).vector
        is False
    )

    # 2. Flash/TFTP DTS for opt-in VCU118 vector build.
    vec_flash_dtb = tmp_path / "frost_vector.dtb"
    subprocess.run(
        [
            "dtc",
            "-I",
            "dts",
            "-O",
            "dtb",
            "-o",
            str(vec_flash_dtb),
            str(REPO_ROOT / "boards/vcu118/dts/frost_vcu118_vector.dts"),
        ],
        check=True,
    )
    flash_isa = subprocess.run(
        ["fdtget", "-t", "s", str(vec_flash_dtb), "/cpus/cpu@0", "riscv,isa"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    flash_exts = tuple(
        subprocess.run(
            [
                "fdtget",
                "-t",
                "s",
                str(vec_flash_dtb),
                "/cpus/cpu@0",
                "riscv,isa-extensions",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        .stdout.strip()
        .split()
    )
    assert_vcu118_vector_isa(flash_isa, flash_exts)
    for node, prop in (
        ("/cpus", "timebase-frequency"),
        ("/soc@0/serial@40001000", "clock-frequency"),
        ("/soc@0/ethernet@40030000", "clock-frequency"),
        ("/soc@0/ethernet@40022000", "clock-frequency"),
        ("/soc@0/spi@40023000", "clock-frequency"),
    ):
        val = subprocess.run(
            ["fdtget", "-t", "u", str(vec_flash_dtb), node, prop],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert int(val) == vector_args.clk

    # 3. sw/apps/linux_boot/Makefile forwards FROST_LINUX_VECTOR to frost_boot_image.py.
    fake_image = tmp_path / "fake_image"
    fake_initrd = tmp_path / "fake_initrd"
    fake_fw = tmp_path / "fake_fw"
    for stub in (fake_image, fake_initrd, fake_fw):
        stub.touch()

    def dry_run(
        vector_setting: str | None, vlen_setting: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        overrides = {
            "FROST_LINUX_BOARD": "vcu118",
            "FROST_LINUX_VECTOR": vector_setting,
            "FROST_LINUX_VLEN": vlen_setting,
        }
        env = {key: value for key, value in os.environ.items() if key not in overrides}
        env.update(
            {key: value for key, value in overrides.items() if value is not None}
        )
        return subprocess.run(
            [
                "make",
                "-s",
                "-n",
                "-B",
                "-o",
                str(fake_image),
                "-o",
                str(fake_initrd),
                "-o",
                str(fake_fw),
                "-f",
                str(APPS / "linux_boot" / "Makefile"),
                f"FROST_ROOT={REPO_ROOT}",
                f"FROST_LINUX_KERNEL={fake_image}",
                f"FROST_LINUX_INITRD={fake_initrd}",
                f"FW_JUMP={fake_fw}",
                "sw_ddr.mem",
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def pack_command(preview: str) -> str:
        commands = [
            line
            for line in preview.replace("\\\n", "").splitlines()
            if re.search(r'\bpython3\s+"[^"]*/frost_boot_image\.py"', line)
        ]
        assert len(commands) == 1, commands
        return commands[0]

    for setting, expected_flag in (
        (None, None),
        ("0", "--no-vector"),
        ("1", "--vector"),
        ("2", "ERROR"),
    ):
        result = dry_run(setting)
        if expected_flag == "ERROR":
            assert result.returncode != 0
            assert "FROST_LINUX_VECTOR must be 0 or 1" in result.stderr
        else:
            assert result.returncode == 0, result.stderr
            command = pack_command(result.stdout)
            if expected_flag is None:
                assert "--vector" not in command
                assert "--no-vector" not in command
            else:
                assert expected_flag in command

    # 4. FROST_LINUX_VLEN reaches the packer as --vlen.
    for vlen_setting, expected_vlen in (
        (None, None),
        ("128", "--vlen 128"),
        ("512", "--vlen 512"),
        ("64", "ERROR"),
    ):
        result = dry_run("1", vlen_setting)
        if expected_vlen == "ERROR":
            assert result.returncode != 0
            assert "FROST_LINUX_VLEN must be 128, 256 or 512" in result.stderr
        else:
            assert result.returncode == 0, result.stderr
            command = pack_command(result.stdout)
            if expected_vlen is None:
                assert "--vlen" not in command
            else:
                assert expected_vlen in command


def _app_arches(app: Path) -> set[str]:
    """Read the effective assembler or compiler flags without rebuilding the app."""
    commands = subprocess.check_output(
        ["make", "--no-print-directory", "-Bn", "sw.elf", "VLEN=256"],
        cwd=app,
        env={"PATH": os.environ["PATH"]},
        text=True,
        timeout=15,
    )
    arches = set(re.findall(r"(?:^|\s)-march=(rv64\w+)", commands))
    assert arches, app
    return arches


def test_vector_app_arches_fit_the_board() -> None:
    """A target build must stay within the ISA advertised at the same VLEN.

    Spike's reference-only builds can cover additional instructions.
    """
    packer = _load_module(SBI_PACKER)
    extensions = set(packer.vector_length_extensions(packer.X3_ISA_EXTENSIONS, 256))
    makefiles = sorted(APPS.glob("vec_*/Makefile"))
    assert makefiles
    unsupported = {}
    for makefile in makefiles:
        for arch in _app_arches(makefile.parent):
            head, *multi = arch.removeprefix("rv64").split("_")
            extra = set(head.replace("g", "imafd")).union(multi) - extensions
            if extra:
                unsupported[makefile.parent.name, arch] = sorted(extra)
    assert not unsupported


@pytest.mark.parametrize(
    ("app", "required"),
    [
        ("operand_retirement", {"zihpm"}),
        ("rva23_dma_progress", {"zicntr"}),
        ("rva23_u_edge", {"zicntr"}),
        ("rva23_u_exec", {"zicntr", "zihpm"}),
        ("rva23_u_state", {"zicntr"}),
        ("vm_retry_test", {"zihpm"}),
    ],
)
def test_counter_app_arches(app: str, required: set[str]) -> None:
    """Zicsr alone permits CSR instructions without naming the counters read."""
    for arch in _app_arches(APPS / app):
        assert required <= set(arch.split("_")), arch


@pytest.mark.parametrize(
    "target",
    [
        "rv64imafd_zicsr_zifencei",
        "rv64imafdc_zicsr_zifencei",
        "rv64imafd_zicsr_zifencei_zicntr",
    ],
)
def test_linux_stress_arch_includes_time(target: str) -> None:
    """Add time support to the configured ISA without changing other extensions."""
    commands = subprocess.check_output(
        ["make", "--no-print-directory", "-Bnf", "-", "all"],
        cwd=REPO_ROOT / "linux/buildroot-external/package/frost-stress",
        input=(
            f"GCC_TARGET_ARCH = {target}\n"
            "TARGET_CC = cc\n"
            "TARGET_CFLAGS = -Os -mabi=lp64d\n"
            "include frost-stress.mk\n"
            "all:\n\t$(FROST_STRESS_BUILD_CMDS)\n"
        ),
        env={"PATH": os.environ["PATH"]},
        text=True,
        timeout=15,
    )
    [command] = [line for line in commands.splitlines() if "/frost_stress.c" in line]
    arches = re.findall(r"-march=(\w+)", command)
    arch = arches[-1] if arches else target
    assert arch.split("_").count("zicntr") == 1
    assert set(arch.split("_")) == set(target.split("_")) | {"zicntr"}


def test_advertised_isa_lists_agree() -> None:
    """Board DTs agree with the packer, and docs match the advertised ISAs.

    X3 and the opt-in VCU118 vector build also advertise V, its Zve and Zvl
    subsets, and the implemented Zv extensions. The RTL guide's V row matches
    the highest Zvl*b entries, the loader and build width lists for VCU118,
    and the VCU118 build default. The CPU guide pairs each width with its
    register size and highest Zvl*b. Also check that the predecode Python
    twin serializes the three Svinval words.
    """
    packer = _load_module(SBI_PACKER)
    assert packer.ISA_BASE == "rv64i"
    assert len(packer.ISA_EXTENSIONS) == len(set(packer.ISA_EXTENSIONS))
    assert len(packer.X3_ISA_EXTENSIONS) == len(set(packer.X3_ISA_EXTENSIONS))
    assert "svpbmt" in packer.ISA_EXTENSIONS and "svpbmt" in packer.X3_ISA_EXTENSIONS

    for isa_str, isa_exts in (
        (packer.ISA_STRING, packer.ISA_EXTENSIONS),
        (packer.X3_ISA_STRING, packer.X3_ISA_EXTENSIONS),
    ):
        head, *multi_tokens = isa_str.split("_")
        assert head.startswith("rv64")
        parsed_isa_string = (*tuple(head[4:]), *multi_tokens)
        assert parsed_isa_string == isa_exts

    for dts_label, dts in (
        (
            "x3",
            packer.gen_dts(
                clk_hz=300_000_000, initrd_range=None, bootargs="", model="t"
            ),
        ),
        (
            "vcu118-gen",
            packer.gen_dts(
                clk_hz=200_000_000,
                initrd_range=None,
                bootargs="",
                model="t",
                board="vcu118",
            ),
        ),
        (
            "vcu118",
            (REPO_ROOT / "boards" / "vcu118" / "dts" / "frost_vcu118.dts").read_text(),
        ),
        (
            "vcu118-vector-gen",
            packer.gen_dts(
                clk_hz=100_000_000,
                initrd_range=None,
                bootargs="",
                model="t",
                board="vcu118",
                vector=True,
            ),
        ),
        (
            "vcu118-vector",
            (
                REPO_ROOT / "boards" / "vcu118" / "dts" / "frost_vcu118_vector.dts"
            ).read_text(),
        ),
    ):
        base = re.search(r'riscv,isa-base = "([^"]+)";', dts)
        isa = re.search(r'riscv,isa = "([^"]+)";', dts)
        ext_prop = re.search(r"riscv,isa-extensions = (.*?);", dts, re.S)
        mmu_prop = re.search(r'mmu-type = "([^"]+)";', dts)
        if dts_label == "x3" or dts_label.startswith("vcu118-vector"):
            expected_isa = packer.X3_ISA_STRING
            expected_extensions = packer.X3_ISA_EXTENSIONS
        else:
            expected_isa = packer.ISA_STRING
            expected_extensions = packer.ISA_EXTENSIONS
        assert base is not None and base[1] == packer.ISA_BASE, dts_label
        assert isa is not None and isa[1] == expected_isa, dts_label
        assert ext_prop is not None, dts_label
        assert tuple(re.findall(r'"([^"]+)"', ext_prop[1])) == expected_extensions, (
            dts_label
        )
        assert mmu_prop is not None and mmu_prop[1] == "riscv,sv39", dts_label

    advertised = set(packer.ISA_EXTENSIONS)
    x3_advertised = set(packer.X3_ISA_EXTENSIONS)
    x3_v_implied = {
        "zve32f",
        "zve32x",
        "zve64d",
        "zve64f",
        "zve64x",
        "zvl32b",
        "zvl64b",
        "zvl128b",
        "zvl256b",
    }

    def max_zvl(extensions: tuple[str, ...]) -> int:
        return max(
            int(match[1])
            for extension in extensions
            if (match := re.fullmatch(r"zvl(\d+)b", extension)) is not None
        )

    loader = _load_script("linux_packaging_loader", LOADER)
    fpga_build = _load_script(
        "linux_packaging_fpga_build", REPO_ROOT / "fpga" / "build" / "build.py"
    )
    advertised_vcu118_vlens = tuple(
        max_zvl(packer.vector_length_extensions(packer.X3_ISA_EXTENSIONS, vlen))
        for vlen in loader.SUPPORTED_VECTOR_VLENS
    )
    guide_path = REPO_ROOT / "hw/rtl/cpu_and_mem/cpu/README.md"
    cpu_guide = guide_path.read_text()
    source = re.search(r"\[`X3_VECTOR_EXTENSIONS`\]\(([^)]+)\)", cpu_guide)
    assert source is not None
    assert (guide_path.parent / source[1]).resolve() == SBI_PACKER
    register_sizes = re.findall(
        r"^\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*`Zvl(\d+)b`\s*\|$", cpu_guide, re.M
    )
    assert [(int(bits), int(size), int(zvl)) for bits, size, zvl in register_sizes] == [
        (vlen, vlen // 8, maximum)
        for vlen, maximum in zip(
            fpga_build.VECTOR_VLENS, advertised_vcu118_vlens, strict=True
        )
    ]

    readme = (REPO_ROOT / "hw/rtl/README.md").read_text()
    assert readme.count("## Supported RISC-V Extensions\n") == 1
    ext_section = readme.split("## Supported RISC-V Extensions\n", 1)[1].split(
        "\n## ", 1
    )[0]
    readme_exts: set[str] = set()
    for match in re.finditer(
        r"^\|\s*\*\*([^*]+)\*\*\s*\|\s*(.*?)\s*\|$", ext_section, re.M
    ):
        names, desc = match[1], match[2]
        # The extension table names a compatible former spelling in the description.
        readme_exts.update(
            alias.lower()
            for alias in re.findall(r"\(formerly `([A-Za-z][A-Za-z0-9]*)`\)", desc)
        )
        for raw_token in names.split(","):
            token = raw_token.strip().lower()
            if token == "rv64i":
                readme_exts.add("i")
            elif token == "b":
                readme_exts.update({"zba", "zbb", "zbs"})
            elif token == "v":
                x3_width = re.search(r"\bX3\b[^.]*\bVLEN (\d+) bits\b", desc)
                vcu118_widths = re.search(
                    r"\bVCU118 vector builds\b[^.]*\bVLEN ([^.]+?) bits \(default (\d+)\)",
                    desc,
                )
                assert x3_width is not None and vcu118_widths is not None
                assert int(x3_width[1]) == max_zvl(packer.X3_ISA_EXTENSIONS)
                readme_vlens = tuple(
                    int(bits) for bits in re.findall(r"\d+", vcu118_widths[1])
                )
                assert readme_vlens == advertised_vcu118_vlens
                assert readme_vlens == loader.SUPPORTED_VECTOR_VLENS
                assert readme_vlens == fpga_build.VECTOR_VLENS
                readme_default = int(vcu118_widths[2])
                assert readme_default == max_zvl(packer.X3_ISA_EXTENSIONS)
                assert readme_default == fpga_build.VCU118_VECTOR_VLEN
                readme_exts.add("v")
                readme_exts.update(x3_v_implied)
            elif token == "supervisor mode":
                assert "Sv39" in desc and "Sstc" in desc
                readme_exts.add("sstc")
            elif token in {"machine mode", "user mode"}:
                continue
            else:
                readme_exts.add(token)
    # Supm is an execution-environment / user-ABI extension supplied by ssnpm
    # rather than a separate device-tree riscv,isa-extensions token.
    readme_non_dt_exts = {"supm"}
    assert readme_non_dt_exts <= readme_exts
    assert not (readme_non_dt_exts & x3_advertised)
    assert readme_exts - readme_non_dt_exts == x3_advertised
    assert "ssnpm" in advertised
    assert "ssnpm" in x3_advertised
    debian_kernel = _load_module(DEBIAN_KERNEL)
    assert "CONFIG_RISCV_ISA_SUPM" in debian_kernel.REQUIRED_KERNEL_CONFIG

    linux_readme = (REPO_ROOT / "linux" / "README.md").read_text()
    linux_isa_section = linux_readme.split("## Advertised ISA\n", 1)[1].split(
        "\n## ", 1
    )[0]
    for priv_ext in (
        "Sstc",
        "Smaia",
        "Ssaia",
        "Smstateen",
        "Ssstateen",
        "Sscofpmf",
        "Sstvala",
        "Svade",
        "Svinval",
        "Svpbmt",
        "Svvptc",
    ):
        assert priv_ext in linux_isa_section
        assert priv_ext.lower() in advertised
    for zv_ext in (
        "Zvbb",
        "Zvbc",
        "Zvfbfmin",
        "Zvfbfwma",
        "Zvfh",
        "Zvfhmin",
        "Zvkb",
        "Zvkg",
        "Zvkn",
        "Zvknc",
        "Zvkned",
        "Zvkng",
        "Zvknha",
        "Zvknhb",
        "Zvkt",
    ):
        assert zv_ext in linux_isa_section
        assert zv_ext.lower() in x3_advertised
    vcu118_readme = (REPO_ROOT / "boards" / "vcu118" / "README.md").read_text()
    for zv_token in packer.X3_VECTOR_EXTENSIONS:
        assert zv_token.capitalize() in vcu118_readme
        assert zv_token.capitalize() in linux_isa_section

    sail_raw = (REPO_ROOT / "verif" / "testrig" / "sail_frost.json").read_text()
    sail_clean = re.sub(r"^\s*//.*$", "", sail_raw, flags=re.M)
    sail_exts = json.loads(sail_clean)["extensions"]
    sail_enabled: set[str] = set()
    for key, value in sail_exts.items():
        if key == "Stateen":
            for sub_key, sub_val in value.items():
                if sub_val.get("supported") is True:
                    sail_enabled.add(sub_key.lower())
        elif isinstance(value, dict) and value.get("supported") is True:
            sail_enabled.add(key.lower())
    # Sail enables B/S/U/Sv39/Svbare alongside individual subset flags, models
    # RV64C as Zca + Zcd, and takes RV64I as the base ISA (not an extensions
    # entry); AIA/IMSIC, Za64rs, and multi-region PMA flags are either absent
    # from Sail or kept off for the TestRIG device-RAM map.
    # Sail has no Ssu64xl option: its RV64 model keeps UXL at 64 bits, which
    # traces/ssu64xl_uxl.S compares.
    sail_umbrella_only = {"b", "s", "sv39", "svbare", "u", "zca", "zcd"}
    sail_not_toggled = {
        "smaia",
        "ssaia",
        "ssccptr",
        "ssu64xl",
        "za64rs",
        "ziccamoa",
        "ziccrse",
    }
    assert sail_umbrella_only <= sail_enabled
    assert not (sail_not_toggled & sail_enabled)
    sail_advertised = (
        (sail_enabled - sail_umbrella_only) | {"i", "c"} | sail_not_toggled
    )
    assert sail_advertised == advertised

    sail_v256_raw = (
        REPO_ROOT / "verif" / "testrig" / "sail_frost_vlen256.json"
    ).read_text()
    sail_v256_clean = re.sub(r"^\s*//.*$", "", sail_v256_raw, flags=re.M)
    sail_v256_exts = json.loads(sail_v256_clean)["extensions"]
    sail_v256_enabled = {
        key.lower()
        for key, value in sail_v256_exts.items()
        if isinstance(value, dict)
        and (value.get("supported") is True or value.get("support_level") == "Full")
    }
    # Sail enables Zvkb implicitly via Zvbb, and models V's Zve*/Zvl* subsets
    # and the NIST Zvk* aggregate names without separate toggle entries. It does
    # not model packed byte dot products or the matrix extension.
    unmodeled = set(packer.DOT4_EXTENSIONS) | set(packer.ZVVM_EXTENSIONS)
    assert not sail_v256_enabled & unmodeled
    assert (
        sail_v256_enabled
        | x3_v_implied
        | {"zvkb", "zvkn", "zvknc", "zvkng"}
        | unmodeled
        == x3_advertised - advertised
    )

    predecode = _load_module(
        REPO_ROOT / "sw" / "common" / "generate_imem_predecode_init.py"
    )
    for svinval_word in (0x16000073, 0x16208073, 0x18000073, 0x18100073):
        sb = predecode.make_sideband(svinval_word)
        assert (sb >> predecode.SB_NATIVE_SERIALIZE_LO) & 1 == 1
        assert (sb >> predecode.SB_PAIRABLE_NATIVE_LO) & 1 == 0
        assert (sb >> predecode.SB_ALLOWS_SLOT2_AFTER_LO) & 1 == 0
        sb_hi = predecode.make_sideband(0x0001 | ((svinval_word & 0xFFFF) << 16))
        assert (sb_hi >> predecode.SB_NATIVE_SERIALIZE_HI) & 1 == 1
        assert (sb_hi >> predecode.SB_PAIRABLE_NATIVE_HI) & 1 == 0


@pytest.mark.parametrize(
    "property_name",
    ("event-to-mhpmcounters", "event-to-mhpmevent", "raw-event-to-mhpmcounters"),
)
@pytest.mark.parametrize("vector", [False, True], ids=["scalar", "vector"])
def test_sbi_pmu_maps_match_flash_tree(
    tmp_path: Path, property_name: str, vector: bool
) -> None:
    """Keep firmware and Linux event selectors and counter maps consistent."""
    packer = _load_module(SBI_PACKER)
    generated = packer.gen_dts(
        clk_hz=200_000_000,
        initrd_range=None,
        bootargs="",
        model="t",
        board="vcu118",
        vector=vector,
    )
    suffix = "_vector" if vector else ""
    flash = (REPO_ROOT / f"boards/vcu118/dts/frost_vcu118{suffix}.dts").read_text()
    tables = []
    for source in (generated, flash):
        packer.compile_dtb(source, tmp_path, "dtc")
        tables.append(
            _fdt_cells(tmp_path / "frost.dtb", "/pmu", f"riscv,{property_name}")
        )
    assert tables[0] == tables[1]
    if property_name == "raw-event-to-mhpmcounters":
        cells = tables[0]
        for code in range(0x20, 0x30):
            matches = [
                counters
                for high, low, mask_hi, mask_lo, counters in zip(
                    *(cells[j::5] for j in range(5)), strict=True
                )
                if high == 0 and mask_hi == 0xFFFFFFFF and code & mask_lo == low
            ]
            assert matches == ([0x7F8] if vector else [])


@pytest.mark.parametrize("board", ["x3", "vcu118"])
def test_fp_extensions_advertise_half_precision(board: str) -> None:
    """Boot descriptions and Sail enable Zfa, Zfh and the Zfhmin that Zfh implies."""
    from test_testrig import load_sail_json

    packer = _load_module(SBI_PACKER)
    dts = (
        (REPO_ROOT / "boards/vcu118/dts/frost_vcu118.dts").read_text()
        if board == "vcu118"
        else (packer.gen_dts(clk_hz=1, initrd_range=None, bootargs="", model="t"))
    )
    isa = re.search(r'riscv,isa = "([^"]+)";', dts)
    extensions = re.search(r"riscv,isa-extensions = (.*?);", dts, re.S)
    assert isa is not None and extensions is not None
    named = set(re.findall(r'"([^"]+)"', extensions[1]))
    assert {"zfa", "zfh", "zfhmin"} <= named
    assert {"zfa", "zfh", "zfhmin"} <= set(isa[1].split("_"))
    sail = load_sail_json(REPO_ROOT / "verif/testrig/sail_frost.json")
    assert sail["extensions"]["Zfa"]["supported"]
    assert sail["extensions"]["Zfhmin"]["supported"]
    assert sail["extensions"]["Zfh"]["supported"]


def test_sbi_packer_recognizes_linux_image_header() -> None:
    """A Linux Image is sized by its header; a raw payload by its length."""
    packer = _load_module(SBI_PACKER)
    raw = bytes(range(64))
    assert packer.linux_image_size(raw) is None
    assert packer.payload_footprint(raw) == len(raw)
    image = _linux_image(packer, image_size=0x123456)
    assert packer.linux_image_size(image) == 0x123456
    assert packer.payload_footprint(image) == 0x123456


def test_sbi_packer_places_the_dtb_by_image_size(tmp_path: Path) -> None:
    """Use Image.image_size, including bss, to place the DTB in every output.

    The 14 MiB file fits below +16 MiB, but image_size 0xe01000 moves the DTB to
    +18 MiB. Check the shim's a1, /chosen initramfs bounds, sparse sw_ddr.mem,
    and dense sw_ddr.txt. Requires dtc and the image's RISC-V toolchain.
    """
    packer = _load_module(SBI_PACKER)
    image = _linux_image(packer, image_size=0xE01000, length=0xE00000)
    assert packer.plan_layout(len(image)).dtb_offset == LOWEST_DTB_OFFSET
    dtb_offset, initrd_offset = 0x120_0000, 0x121_0000
    firmware = bytes(range(256)) * 16
    initrd = bytes(range(251)) * 17  # not a whole number of words
    inputs = {"fw_jump.bin": firmware, "Image": image, "rootfs.cpio": initrd}
    for name, content in inputs.items():
        (tmp_path / name).write_bytes(content)
    out = tmp_path / "out"
    argv = [
        "--firmware",
        str(tmp_path / "fw_jump.bin"),
        "--payload",
        str(tmp_path / "Image"),
        "--initrd",
        str(tmp_path / "rootfs.cpio"),
        "--out",
        str(out),
    ]
    assert packer.main(argv) == 0

    assert "    li   a1, 0x81200000\n" in (out / "frost_boot_shim.S").read_text()
    dts = (out / "frost.dts").read_text()
    initrd_start = packer.DDR_BASE + initrd_offset
    assert f"linux,initrd-start = <0x00000000 0x{initrd_start:08x}>;" in dts
    assert f"linux,initrd-end = <0x00000000 0x{initrd_start + len(initrd):08x}>;" in dts
    dtb = (out / "frost.dtb").read_bytes()
    regions = [
        (packer.FW_OFFSET, firmware),
        (packer.PAYLOAD_OFFSET, image),
        (dtb_offset, dtb),
        (initrd_offset, initrd),
    ]

    # sw_ddr.mem: one readmemh address record (in words) per region, in order.
    fields = re.split(
        r"^@([0-9a-f]{8})\n", (out / "sw_ddr.mem").read_text(), flags=re.M
    )
    assert fields[0] == ""
    assert fields[1::2] == [f"{offset // 4:08x}" for offset, _ in regions]
    records = dict(zip(fields[1::2], fields[2::2]))
    for offset, content in regions:
        body = records[f"{offset // 4:08x}"]
        assert len(body) == 9 * ((len(content) + 3) // 4)  # "xxxxxxxx\n" per word
        prefix = content[:0x2000]  # all of every region but the Image
        assert _decode_words(body, 0, len(prefix)) == prefix

    # sw_ddr.txt: every word from offset zero, zeros in the gaps.
    dense = (out / "sw_ddr.txt").read_text()
    assert len(dense) == 9 * ((initrd_offset + len(initrd) + 3) // 4)
    for offset, content in regions:
        prefix = content[:0x2000]
        assert _decode_words(dense, 9 * (offset // 4), len(prefix)) == prefix
    gap = dense[9 * (LOWEST_DTB_OFFSET // 4) : 9 * (dtb_offset // 4)]
    assert set(gap.split()) == {"00000000"}


# U-Boot's pre-console buffer sits at +16 MiB, so the U-Boot boot lane moves the
# DTB to the board FSBL's address.
UBOOT_DTB_ADDRESS = 0x8220_0000


@pytest.mark.parametrize(
    "footprint", [0x100, 0x8E4A8, 0xE00001, DEBIAN_KERNEL_FOOTPRINT], ids=hex
)
def test_sbi_layout_default_ignores_the_dtb_address_option(footprint: int) -> None:
    """Without --dtb-address the layout is the floor rule's, for every footprint."""
    packer = _load_module(SBI_PACKER)
    args = packer.parse_args(["--firmware", "fw_jump.bin", "--payload", "Image"])
    assert args.dtb_address is None
    lowest = max(LOWEST_DTB_OFFSET, packer.PAYLOAD_OFFSET + footprint)
    dtb_offset = (lowest + PMD_BYTES - 1) // PMD_BYTES * PMD_BYTES
    expected = (footprint, dtb_offset, dtb_offset + packer.DTB_SLOT_BYTES)
    assert tuple(packer.plan_layout(footprint)) == expected
    assert tuple(packer.plan_layout(footprint, None)) == expected


def test_sbi_layout_dtb_address_option_moves_the_dtb() -> None:
    """--dtb-address places the DTB; the initramfs follows; the checks still apply."""
    packer = _load_module(SBI_PACKER)
    argv = ["--firmware", "fw_jump.bin", "--payload", "u-boot.bin"]
    args = packer.parse_args(argv + ["--dtb-address", hex(UBOOT_DTB_ADDRESS)])
    assert args.dtb_address == UBOOT_DTB_ADDRESS
    offset = UBOOT_DTB_ADDRESS - packer.DDR_BASE
    layout = packer.plan_layout(0x8E4A8, offset)
    assert layout == (0x8E4A8, offset, offset + packer.DTB_SLOT_BYTES)
    packer.check_layout(layout, b"\0" * 0x100, b"\0" * 0x1000, None)
    # A DTB inside the payload's footprint is refused.
    with pytest.raises(ValueError, match="overruns the DTB slot"):
        packer.check_layout(
            packer.plan_layout(offset, offset), b"\0" * 0x100, b"\0" * 0x1000, None
        )
    for bad in ("0x82200004", "0x80200000", "0x80000000", "dtb"):
        with pytest.raises(SystemExit):
            packer.parse_args(argv + ["--dtb-address", bad])


def test_sbi_packer_dtb_address_reaches_every_output(tmp_path: Path) -> None:
    """--dtb-address moves the shim's a1 and the DTB's record in sw_ddr.mem.

    Requires dtc and the image's RISC-V toolchain.
    """
    packer = _load_module(SBI_PACKER)
    firmware = bytes(range(256)) * 16
    payload = bytes(range(253)) * 300  # a raw S-mode payload
    (tmp_path / "fw_jump.bin").write_bytes(firmware)
    (tmp_path / "u-boot.bin").write_bytes(payload)
    out = tmp_path / "out"
    argv = [
        "--firmware",
        str(tmp_path / "fw_jump.bin"),
        "--payload",
        str(tmp_path / "u-boot.bin"),
        "--out",
        str(out),
        "--dtb-address",
        hex(UBOOT_DTB_ADDRESS),
    ]
    assert packer.main(argv) == 0
    shim = (out / "frost_boot_shim.S").read_text()
    assert f"    li   a1, 0x{UBOOT_DTB_ADDRESS:08x}\n" in shim
    records = _ddr_records(out / "sw_ddr.mem")
    offset = UBOOT_DTB_ADDRESS - packer.DDR_BASE
    assert list(records) == [packer.FW_OFFSET, packer.PAYLOAD_OFFSET, offset]
    dtb = (out / "frost.dtb").read_bytes()
    assert records[offset][: len(dtb)] == dtb


STATIC_IP = "192.0.2.2::192.0.2.1:255.255.255.0:frost:eth0:off"


@pytest.mark.parametrize(
    ("ip_args", "ip"),
    [([], "dhcp"), (["--ip", STATIC_IP], STATIC_IP)],
    ids=["dhcp", "static"],
)
def test_sbi_packer_nfsroot_packs_no_initramfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ip_args: list[str], ip: str
) -> None:
    """--nfsroot alone uses NFS bootargs and defaults to ip=dhcp.

    /chosen must omit linux,initrd-*; sw_ddr.mem holds only firmware, payload,
    and DTB. Requires dtc and the image's RISC-V toolchain.
    """
    monkeypatch.delenv("FROST_INITRD", raising=False)
    packer = _load_module(SBI_PACKER)
    export = "192.0.2.1:/srv/nfs/debian"
    (tmp_path / "fw_jump.bin").write_bytes(bytes(range(256)))
    (tmp_path / "Image").write_bytes(_linux_image(packer, image_size=0x1000))
    out = tmp_path / "out"
    argv = [
        "--firmware",
        str(tmp_path / "fw_jump.bin"),
        "--payload",
        str(tmp_path / "Image"),
        "--out",
        str(out),
        "--nfsroot",
        export,
        *ip_args,
    ]
    assert packer.main(argv) == 0

    dts = (out / "frost.dts").read_text()
    bootargs = (
        f"earlycon console=ttyS0 root=/dev/nfs nfsroot={export},vers=3,tcp,hard rw "
        f"ip={ip}"
    )
    assert f'bootargs = "{bootargs}";' in dts
    assert "initrd" not in dts
    records = re.findall(r"^@([0-9a-f]{8})$", (out / "sw_ddr.mem").read_text(), re.M)
    offsets = (packer.FW_OFFSET, packer.PAYLOAD_OFFSET, LOWEST_DTB_OFFSET)
    assert records == [f"{offset // 4:08x}" for offset in offsets]


def test_sbi_packer_nfsroot_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    """--nfsroot takes <server-ip>:/<path> and replaces the bootargs.

    --ip applies only with it, with or without an initramfs.
    """
    monkeypatch.delenv("FROST_INITRD", raising=False)
    packer = _load_module(SBI_PACKER)
    export = "192.0.2.1:/srv/nfs/debian"
    base = ["--firmware", "fw_jump.bin", "--payload", "Image"]
    for extra in (
        ["--nfsroot", "/srv/nfs/debian"],
        ["--nfsroot", export, "--bootargs", "quiet"],
        ["--nfsroot", export, "--initrd", "initrd.img", "--bootargs", "quiet"],
        ["--ip", "dhcp"],
        ["--ip", "dhcp", "--initrd", "initrd.img"],
    ):
        with pytest.raises(SystemExit):
            packer.parse_args(base + extra)
    args = packer.parse_args(base + ["--nfsroot", export])
    assert args.bootargs == packer.nfsroot_bootargs(export)
    args = packer.parse_args(base + ["--nfsroot", export, "--initrd", "initrd.img"])
    assert args.bootargs == packer.nfsroot_bootargs(export, initramfs=True)


# klibc 2.0.14 (Debian trixie's klibc-utils) nfsmount, which initramfs-tools'
# NFS boot runs as `nfsmount -o nolock -o rw -o <nfsroot options>`
# (scripts/nfs:76): the option names it accepts (usr/kinit/nfsmount/main.c
# int_opts and bool_opts, lines 40-85). Any other name fails the mount with
# "bad option", values must be integers (parse_int, lines 87-98), and vers= and
# nfsvers= take only 2 or 3 (lines 136-149).
KLIBC_NFSMOUNT_VALUE_OPTIONS = frozenset(
    "port nfsvers vers rsize wsize timeo retrans acregmin acregmax acdirmin "
    "acdirmax".split()
)
KLIBC_NFSMOUNT_FLAG_OPTIONS = frozenset(
    "soft hard intr nointr posix noposix cto nocto ac noac lock nolock acl noacl "
    "v2 v3 udp tcp broken_suid ro rw".split()
)


def test_sbi_nfsroot_options_suit_the_kernel_and_initramfs_tools() -> None:
    """Both boot paths use hard NFSv3 over TCP with klibc-compatible options.

    Each splits nfsroot= at the first comma. initramfs-tools passes the options
    to klibc's nfsmount, whose accepted names differ from nfs(5).
    """
    packer = _load_module(SBI_PACKER)
    assert packer.NFSROOT_OPTIONS == "vers=3,tcp,hard"
    for option in packer.NFSROOT_OPTIONS.split(","):
        name, _, value = option.partition("=")
        if value:
            assert name in KLIBC_NFSMOUNT_VALUE_OPTIONS and value.isdigit()
            if name in {"vers", "nfsvers"}:
                assert value in {"2", "3"}
        else:
            assert name in KLIBC_NFSMOUNT_FLAG_OPTIONS
    export = "192.0.2.1:/srv/nfs/debian"
    for initramfs in (False, True):
        words = packer.nfsroot_bootargs(export, initramfs=initramfs).split()
        assert f"nfsroot={export},{packer.NFSROOT_OPTIONS}" in words
        assert ("boot=nfs" in words) == initramfs
        # initramfs-tools mounts the root read-only unless rw is given.
        assert {"root=/dev/nfs", "rw", "ip=dhcp"} <= set(words)


@pytest.mark.parametrize(
    ("ip_args", "ip"),
    [([], "dhcp"), (["--ip", STATIC_IP], STATIC_IP)],
    ids=["dhcp", "static"],
)
def test_sbi_packer_nfsroot_through_an_initramfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ip_args: list[str], ip: str
) -> None:
    """--nfsroot with --initrd packs the initramfs after the DTB slot.

    boot=nfs selects initramfs-tools; ip= and nfsroot= match the kernel's NFS
    boot settings. Requires dtc and the image's RISC-V toolchain.
    """
    monkeypatch.delenv("FROST_INITRD", raising=False)
    packer = _load_module(SBI_PACKER)
    export = "192.0.2.1:/srv/nfs/debian"
    initrd = bytes(range(7, 256)) * 13  # not a whole number of words
    (tmp_path / "initrd.img").write_bytes(initrd)
    extra = ["--nfsroot", export, "--initrd", str(tmp_path / "initrd.img")]
    out = _pack_minimal(packer, tmp_path, *extra, *ip_args)

    dts = (out / "frost.dts").read_text()
    bootargs = (
        "earlycon console=ttyS0 boot=nfs root=/dev/nfs "
        f"nfsroot={export},vers=3,tcp,hard rw ip={ip}"
    )
    assert f'bootargs = "{bootargs}";' in dts
    initrd_start = packer.DDR_BASE + LOWEST_DTB_OFFSET + packer.DTB_SLOT_BYTES
    assert f"linux,initrd-start = <0x00000000 0x{initrd_start:08x}>;" in dts
    assert f"linux,initrd-end = <0x00000000 0x{initrd_start + len(initrd):08x}>;" in dts
    records = _ddr_records(out / "sw_ddr.mem")
    assert list(records) == [
        packer.FW_OFFSET,
        packer.PAYLOAD_OFFSET,
        LOWEST_DTB_OFFSET,
        LOWEST_DTB_OFFSET + packer.DTB_SLOT_BYTES,
    ]
    assert records[LOWEST_DTB_OFFSET + packer.DTB_SLOT_BYTES][: len(initrd)] == initrd


@pytest.mark.parametrize(
    ("mac_args", "mac"),
    [([], "02:11:22:33:44:55"), (["--mac", "0A:bc:DE:01:23:45"], "0a:bc:de:01:23:45")],
    ids=["default", "override"],
)
def test_sbi_packer_nic_mac_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_args: list[str], mac: str
) -> None:
    """The NIC's local-mac-address is 02:11:22:33:44:55 unless --mac names one.

    Needs dtc and the riscv64-linux- toolchain (both in the Docker image).
    """
    monkeypatch.delenv("FROST_INITRD", raising=False)
    packer = _load_module(SBI_PACKER)
    (tmp_path / "fw_jump.bin").write_bytes(bytes(range(256)))
    (tmp_path / "Image").write_bytes(_linux_image(packer, image_size=0x1000))
    out = tmp_path / "out"
    argv = [
        "--firmware",
        str(tmp_path / "fw_jump.bin"),
        "--payload",
        str(tmp_path / "Image"),
        "--out",
        str(out),
        *mac_args,
    ]
    assert packer.main(argv) == 0
    dts = (out / "frost.dts").read_text()
    assert f"local-mac-address = [{mac.replace(':', ' ')}];" in dts
    assert bytes.fromhex(mac.replace(":", "")) in (out / "frost.dtb").read_bytes()


def test_sbi_packer_rejects_bad_mac_addresses() -> None:
    """--mac takes a unicast aa:bb:cc:dd:ee:ff; anything else is a usage error."""
    packer = _load_module(SBI_PACKER)
    base = ["--firmware", "fw_jump.bin", "--payload", "Image", "--mac"]
    for bad in (
        "02:11:22:33:44",
        "02:11:22:33:44:55:66",
        "02-11-22-33-44-55",
        "021122334455",
        "2:11:22:33:44:55",
        "02:11:22:33:44:5g",
        "03:11:22:33:44:55",  # multicast
        "ff:ff:ff:ff:ff:ff",  # broadcast
        "00:00:00:00:00:00",
    ):
        with pytest.raises(SystemExit):
            packer.parse_args(base + [bad])


def _pack_minimal(packer: ModuleType, tmp_path: Path, *extra: str) -> Path:
    """Pack a small firmware and Linux Image (plus extra arguments); return --out."""
    (tmp_path / "fw_jump.bin").write_bytes(bytes(range(256)))
    (tmp_path / "Image").write_bytes(_linux_image(packer, image_size=0x1000))
    out = tmp_path / "out"
    argv = [
        "--firmware",
        str(tmp_path / "fw_jump.bin"),
        "--payload",
        str(tmp_path / "Image"),
        "--out",
        str(out),
        *extra,
    ]
    assert packer.main(argv) == 0
    return out


@pytest.mark.parametrize(
    ("mem_args", "size"),
    [
        ([], 0x0400_0000),
        (["--mem-size", "0x40000000"], 0x4000_0000),
        (["--mem-size", "1073741824"], 0x4000_0000),
    ],
    ids=["default", "hex", "decimal"],
)
def test_sbi_packer_memory_node_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mem_args: list[str], size: int
) -> None:
    """/memory advertises MEM_SIZE (64 MiB) unless --mem-size names a size.

    Needs dtc and the riscv64-linux- toolchain (both in the Docker image).
    """
    monkeypatch.delenv("FROST_INITRD", raising=False)
    packer = _load_module(SBI_PACKER)
    assert packer.MEM_SIZE == 0x0400_0000
    out = _pack_minimal(packer, tmp_path, *mem_args)
    assert (
        f"reg = <0x00000000 0x80000000\n"
        f"\t\t       0x{size >> 32:08x} 0x{size & 0xFFFFFFFF:08x}>;"
    ) in (out / "frost.dts").read_text()


def test_sbi_layout_checks_use_the_memory_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The memory size, not MEM_SIZE, bounds the DTB slot and the initramfs."""
    monkeypatch.delenv("FROST_INITRD", raising=False)
    packer = _load_module(SBI_PACKER)
    firmware, dtb = bytes(0x1000), bytes(0x800)
    # A payload whose DTB slot ends past 64 MiB fits a 1 GiB memory node.
    beyond = packer.plan_layout(packer.MEM_SIZE)
    with pytest.raises(ValueError, match=r"overruns the 0x4000000 memory node"):
        packer.check_layout(beyond, firmware, dtb, None)
    packer.check_layout(beyond, firmware, dtb, None, packer.CACHED_REGION_BYTES)
    # An 18 MiB node leaves room for the initramfs up to its end and not past it.
    small = 0x120_0000
    layout = packer.plan_layout(0x1000)
    room = small - layout.initrd_offset
    packer.check_layout(layout, firmware, dtb, bytes(room), small)
    with pytest.raises(ValueError, match=r"overruns the 0x1200000 memory node"):
        packer.check_layout(layout, firmware, dtb, bytes(room + 1), small)
    # 16 MiB cannot hold the DTB slot at +16 MiB.
    with pytest.raises(ValueError, match=r"overruns the 0x1000000 memory node"):
        _pack_minimal(packer, tmp_path, "--mem-size", "0x1000000")


def test_sbi_layout_fits_debian_kernel_and_initramfs_in_1_gib() -> None:
    """Debian's 7.3 kernel places the DTB at +38 MiB.

    Adding a 40 MB initramfs exceeds the 64 MiB default but fits the X3's 1 GiB.
    The failure must name the memory size and --mem-size.
    """
    packer = _load_module(SBI_PACKER)
    layout = packer.plan_layout(DEBIAN_KERNEL_FOOTPRINT)
    assert (layout.dtb_offset, layout.initrd_offset) == (0x260_0000, 0x261_0000)
    firmware, dtb, initrd = bytes(0x2_1000), bytes(0x900), bytes(40_000_000)
    packer.check_layout(layout, firmware, dtb, initrd, packer.CACHED_REGION_BYTES)
    overrun = (
        r"initramfs 0x2625a00 bytes at \+0x2610000 overruns the 0x4000000 memory "
        r"node \(its size is --mem-size\)"
    )
    with pytest.raises(ValueError, match=overrun):
        packer.check_layout(layout, firmware, dtb, initrd)


def test_sbi_packer_rejects_bad_memory_sizes() -> None:
    """--mem-size takes a multiple of 2 MiB within the supported PA range."""
    packer = _load_module(SBI_PACKER)
    base = ["--firmware", "fw_jump.bin", "--payload", "Image", "--mem-size"]
    for bad in (
        "0",
        "-0x200000",
        "0x100000",  # 1 MiB
        "0x4000001",
        "0x2000200000",  # past the largest supported cached region
        "64M",
        "",
    ):
        with pytest.raises(SystemExit):
            packer.parse_args(base + [bad])


@pytest.mark.parametrize("log2_bytes", range(30, 38))
def test_sbi_dtb_describes_configured_ddr_capacity(
    log2_bytes: int, tmp_path: Path
) -> None:
    """The 1..128 GiB matrix must not truncate a /memory size above 4 GiB."""
    packer = _load_module(SBI_PACKER)
    size = 1 << log2_bytes
    assert packer.memory_size(str(size)) == size
    dts = packer.gen_dts(
        clk_hz=10_000_000, initrd_range=None, bootargs="", model="FROST", mem_size=size
    )
    assert (f"0x{size >> 32:08x} 0x{size & 0xFFFFFFFF:08x}>") in dts
    packer.compile_dtb(dts, tmp_path, "dtc")


def test_sbi_memory_bounds_match_the_rtl_and_the_ddr_model() -> None:
    """The cached region caps --mem-size, and the default is the DDR model's size.

    Simulation packs the default, so it never advertises more memory than the
    cocotb DDR model (tests/Makefile DDR_MODEL_BYTES) holds.
    """
    packer = _load_module(SBI_PACKER)
    package = (REPO_ROOT / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv").read_text()
    base = re.search(r"`define FROST_PMA_CACHED_BASE 64'h([0-9A-Fa-f_]+)", package)
    assert base is not None
    assert packer.DDR_BASE == int(base.group(1).replace("_", ""), 16)
    assert packer.CACHED_REGION_BYTES == 1 << 37
    model = re.search(r"^DDR_MODEL_BYTES \?= (\d+)$", TESTS_MAKEFILE.read_text(), re.M)
    assert model is not None and packer.MEM_SIZE == int(model.group(1))


def test_load_software_takes_each_board_ddr_from_its_block_design(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Use the CPU port's DDR range from fpga/build/<board>_ddr_bd.tcl.

    Every DDR board's range must fit the packer; the X3 has 1 GiB installed
    within the potentially larger cached aperture. Ignore the JTAG master's range.
    """
    loader = _load_script("linux_packaging_loader", LOADER)
    packer = _load_module(SBI_PACKER)
    ddr_boards = [board for board, cfg in loader.BOARD_CONFIG.items() if cfg["has_ddr"]]
    assert "x3" in ddr_boards
    for board in ddr_boards:
        size = loader.board_ddr_bytes(board)
        assert packer.memory_size(str(size)) == size
    width = re.search(r"CONFIG\.ADDR_WIDTH \{(\d+)\}", X3_DDR_BD.read_text())
    assert width is not None
    assert loader.board_ddr_bytes("x3") == 1 << int(width.group(1))
    assert loader.board_ddr_bytes("x3") <= packer.CACHED_REGION_BYTES

    build = tmp_path / "fpga" / "build"
    build.mkdir(parents=True)
    segment = "[get_bd_addr_segs ddr4_0/C0_DDR4_MEMORY_MAP/C0_DDR4_ADDRESS_BLOCK]"
    (build / "two_ddr_bd.tcl").write_text(
        "  assign_bd_address -offset 0x00000000 -range 0x40000000 \\\n"
        "      -target_address_space [get_bd_addr_spaces jtag_axi_ddr/Data] \\\n"
        f"      {segment} -force\n"
        "  assign_bd_address -offset 0x00000000 -range 0x20000000 \\\n"
        "      -target_address_space [get_bd_addr_spaces S00_AXI] \\\n"
        f"      {segment} -force\n"
    )
    (build / "none_ddr_bd.tcl").write_text('create_bd_design "ddr_subsys"\n')
    monkeypatch.setattr(loader, "PROJECT_ROOT", tmp_path)
    assert loader.board_ddr_bytes("two") == 0x2000_0000
    with pytest.raises(ValueError, match="S00_AXI"):
        loader.board_ddr_bytes("none")


@pytest.mark.parametrize("app", ["linux_boot", "opensbi_smoke"])
@pytest.mark.parametrize("board,capacity", [("x3", 1 << 30), ("vcu118", 1 << 31)])
def test_load_software_packs_firmware_for_the_board_ddr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    app: str,
    board: str,
    capacity: int,
) -> None:
    """Firmware builds receive the target's memory capacity."""
    loader = _load_script("linux_packaging_loader", LOADER)
    compile_app_for_board = loader.compile_app_for_board
    argv = ["load_software.py", board, app, "--no-rvy-hybrid", "--build-only"]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(loader, "_linux_boot_preflight", lambda: None)
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    builds: list[dict[str, Any]] = []

    def build(*args: Any, **kwargs: Any) -> bool:
        builds.append(kwargs)
        return True

    monkeypatch.setattr(loader, "compile_app_for_board", build)
    loader.main()
    assert [kwargs["ddr_bytes"] for kwargs in builds] == [capacity]

    monkeypatch.delenv("FROST_LINUX_MEM_SIZE", raising=False)
    environments: list[dict[str, str]] = []

    def run(command: list[str], **kwargs: Any) -> Any:
        environments.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(loader.subprocess, "run", run)
    (tmp_path / "sw.mem").write_text("")
    (tmp_path / "sw.txt").write_text("")
    assert compile_app_for_board(app, tmp_path, 1, 1, ddr_bytes=capacity, board=board)
    assert compile_app_for_board("hello_world", tmp_path, 1, 1)
    assert [env.get("FROST_LINUX_MEM_SIZE") for env in environments] == [
        str(capacity),
        str(capacity),
        None,
        None,
    ]

    assert [env.get("FROST_LINUX_BOARD") for env in environments] == [
        board,
        board,
        None,
        None,
    ]


@pytest.mark.parametrize("model", [None, "134217728"], ids=["default", "model"])
def test_simulation_never_packs_a_board_memory_size(
    monkeypatch: pytest.MonkeyPatch, model: str | None
) -> None:
    """A simulation build of linux_boot packs for the DDR model, never a board.

    A FROST_LINUX_MEM_SIZE exported for load_software.py is dropped: the build
    gets DDR_MODEL_BYTES when that is set, else the packer's default.
    """
    compile_app = _load_script(
        "linux_packaging_compile_app", APPS / "compile_app.py", APPS
    )
    monkeypatch.setenv("FROST_LINUX_MEM_SIZE", str(1 << 30))
    if model is None:
        monkeypatch.delenv("DDR_MODEL_BYTES", raising=False)
    else:
        monkeypatch.setenv("DDR_MODEL_BYTES", model)
    environments: list[dict[str, str]] = []

    def run(command: list[str], **kwargs: Any) -> Any:
        environments.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(compile_app.subprocess, "run", run)
    compile_app.compile_app("linux_boot", clean_first=True)
    assert len(environments) == 2  # make clean, make
    assert all(env.get("FROST_LINUX_MEM_SIZE") == model for env in environments)


@pytest.mark.parametrize("hybrid", [True, False], ids=["hybrid", "without-rvy"])
def test_simulation_packs_for_the_simulated_design(
    monkeypatch: pytest.MonkeyPatch, hybrid: bool
) -> None:
    """A hybrid simulation names its design and ends memory below the tag table."""
    compile_app = _load_script(
        "linux_packaging_compile_app", APPS / "compile_app.py", APPS
    )
    for name in ("FROST_RVY", "FROST_RVY_HYBRID", "FROST_LINUX_RVY_HYBRID"):
        monkeypatch.delenv(name, raising=False)
    if hybrid:
        monkeypatch.setenv("FROST_RVY", "1")
        monkeypatch.setenv("FROST_RVY_HYBRID", "1")
    else:
        # Exported for load_software.py, not this simulation.
        monkeypatch.setenv("FROST_LINUX_RVY_HYBRID", "1")
    monkeypatch.setenv("DDR_MODEL_BYTES", str(1 << 30))
    environments: list[dict[str, str]] = []

    def run(command: list[str], **kwargs: Any) -> Any:
        environments.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(compile_app.subprocess, "run", run)
    compile_app.compile_app("linux_boot", clean_first=True)
    assert len(environments) == 2  # make clean, make
    memory = (1 << 30) - ((1 << 30) // 128 if hybrid else 0)
    for env in environments:
        assert env.get("FROST_LINUX_RVY_HYBRID") == ("1" if hybrid else None)
        assert env.get("FROST_LINUX_MEM_SIZE") == str(memory)


def test_kernel_and_initramfs_reach_the_linux_boot_make(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """load_software and compile_app hand FROST_LINUX_KERNEL and _INITRD to make.

    Both copy the caller's environment into make's, as for the other
    FROST_LINUX_* variables.
    """
    substitutes = {
        "FROST_LINUX_KERNEL": "/srv/images/vmlinux",
        "FROST_LINUX_INITRD": "/srv/images/initrd.img",
    }
    for name, value in substitutes.items():
        monkeypatch.setenv(name, value)
    environments: list[dict[str, str]] = []

    def run(command: list[str], **kwargs: Any) -> Any:
        environments.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0, "", "")

    loader = _load_script("linux_packaging_loader", LOADER)
    monkeypatch.setattr(loader.subprocess, "run", run)
    (tmp_path / "sw.mem").write_text("")
    (tmp_path / "sw.txt").write_text("")
    assert loader.compile_app_for_board("linux_boot", tmp_path, 1, 1, ddr_bytes=1 << 30)
    compile_app = _load_script(
        "linux_packaging_compile_app", APPS / "compile_app.py", APPS
    )
    monkeypatch.setattr(compile_app.subprocess, "run", run)
    compile_app.compile_app("linux_boot", clean_first=True)
    assert len(environments) == 4  # make clean and make, from each
    for env in environments:
        assert {name: env.get(name) for name in substitutes} == substitutes


# --- linux_boot's Makefile ------------------------------------------------------


LINUX_BOOT_MAKEFILE = APPS / "linux_boot" / "Makefile"
DWORD_MEM_HELPER = REPO_ROOT / "sw" / "common" / "make_dword_mem.py"
LINUX_BOOT_OUTPUTS = (
    "sw.mem",
    "sw.txt",
    "sw64.mem",
    "sw_ddr.mem",
    "sw_ddr.txt",
    "frost.dts",
    "frost.dtb",
    "frost_boot_shim.S",
)
NFS_EXPORT = "192.0.2.1:/srv/nfs/debian"


def _synthetic_kernel_config(helper: ModuleType) -> str:
    """Use the same built-ins for the cached boot tree and the Debian package."""
    return "# CONFIG_MODVERSIONS is not set\n" + "".join(
        f"{name}=y\n" for name in helper.REQUIRED_KERNEL_CONFIG
    )


def _linux_boot_tree(tmp_path: Path) -> Path:
    """Build a temporary linux_boot tree and return its app directory.

    The symlinked Makefile resolves inputs relative to make's working directory.
    Synthetic Buildroot images, an OpenSBI helper stand-in, a cached Debian
    Image, and the driver modules avoid downloads and firmware or kernel builds.
    The boot shim needs the cross toolchain. All output stays under tmp_path.
    """
    packer = _load_module(SBI_PACKER)
    helper = _load_module(DEBIAN_KERNEL)
    app = tmp_path / "sw" / "apps" / "linux_boot"
    board = tmp_path / "linux" / "buildroot-external" / "board" / "frost"
    common = tmp_path / "sw" / "common"
    images = tmp_path / "linux" / "build-mmu" / "images"
    driver = tmp_path / "linux" / "frost-net10g"
    memerr = tmp_path / "linux" / "frost-memerr"
    for directory in (app, board, common, images, driver, memerr):
        directory.mkdir(parents=True)
    (app / "Makefile").symlink_to(LINUX_BOOT_MAKEFILE)
    (board / SBI_PACKER.name).symlink_to(SBI_PACKER)
    (common / DWORD_MEM_HELPER.name).symlink_to(DWORD_MEM_HELPER)
    (tmp_path / "linux" / DEBIAN_KERNEL.name).symlink_to(DEBIAN_KERNEL)
    for name in ("Makefile", "frost_net10g.c"):
        (driver / name).symlink_to(DRIVER_DIR / name)
    for name in ("Makefile", "frost_memerr.c"):
        (memerr / name).symlink_to(MEMERR_DIR / name)
    (images / "fw_jump.bin").write_bytes(bytes(range(256)))
    firmware = images / "opensbi" / "platform" / "generic" / "firmware"
    firmware.mkdir(parents=True)
    (firmware / "fw_jump.bin").write_bytes(bytes(range(256)))
    (firmware / "fw_jump.elf").write_bytes(b"synthetic ELF")
    (tmp_path / "linux" / "opensbi_build.py").write_text("")
    # A real newc archive, whose frost_stress carries the counter token that
    # debian_kernel.py's check_base_initramfs() requires.
    (images / "rootfs.cpio").write_bytes(_newc_archive(BASE_ENTRIES))
    # A complete Debian cache entry, so no make in these tests reaches the
    # network: the helper names the directory and says what has to be in it.
    cache = tmp_path / "debian-kernel"
    root = helper.sysroot(cache)
    for name, path in helper.required_files(root).items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(
            _linux_image(packer, image_size=0x1000)
            if name == "image"
            else f"# synthetic {name}\n".encode()
        )
    helper.required_files(root)["config"].write_text(_synthetic_kernel_config(helper))
    helper.write_manifest(root)
    (tmp_path / "frost_net10g.ko").write_bytes(bytes(range(97)) * 5)
    (tmp_path / "frost_memerr.ko").write_bytes(bytes(range(89)) * 3)
    return app


def _prebuilt_modules(tmp_path: Path) -> dict[str, Path]:
    """Write a stand-in module for each driver, as compose_initramfs takes them."""
    modules = {}
    for name in ("frost_net10g", "frost_memerr"):
        module = tmp_path / f"{name}.ko"
        module.write_bytes(b"ko")
        modules[name] = module
    return modules


def _linux_boot_env(app: Path, **variables: str) -> dict[str, str]:
    """Return an environment with only the supplied FROST_* variables.

    Use the packer's default cross prefix, the Makefile's default clock, and
    the synthetic cache and module from _linux_boot_tree.
    """
    tree = app.parents[2]
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("FROST_", "MAKE", "MFLAGS"))
        and key not in {"RISCV_PREFIX", "FPGA_CPU_CLK_FREQ"}
    }
    env["FROST_DEBIAN_KERNEL_CACHE"] = str(tree / "debian-kernel")
    env["FROST_NET10G_MODULE"] = str(tree / "frost_net10g.ko")
    env["FROST_MEMERR_MODULE"] = str(tree / "frost_memerr.ko")
    env.update(variables)
    return env


def _make_linux_boot(app: Path, **variables: str) -> subprocess.CompletedProcess[str]:
    """Clean and build with only the supplied FROST_* environment variables."""
    env = _linux_boot_env(app, **variables)
    subprocess.run(
        ["make", "-C", str(app), "clean"],
        env=env,
        capture_output=True,
        check=True,
        timeout=60,
    )
    return subprocess.run(
        ["make", "-C", str(app)], env=env, capture_output=True, text=True, timeout=120
    )


def _output_digests(app: Path) -> dict[str, str]:
    return {
        name: hashlib.sha256((app / name).read_bytes()).hexdigest()
        for name in LINUX_BOOT_OUTPUTS
    }


@pytest.mark.parametrize("stale", [False, True], ids=["empty", "stale"])
def test_install_root_module_uses_the_guest_filename(
    tmp_path: Path, stale: bool
) -> None:
    """Install a versioned prebuilt module at the path the guest loads."""
    hw = _load_script("hw_regression", REPO_ROOT / "fpga" / "hw_regression.py")
    module = tmp_path / "frost_memerr-1.4-7.3.4.ko"
    module.write_bytes(b"prebuilt module")
    module.chmod(0o600)
    export = tmp_path / "export"
    target = export / "usr/local/bin"
    target.mkdir(parents=True)
    installed = target / "frost_memerr.ko"
    if stale:
        installed.write_bytes(b"stale module")
        # A second link detects an in-place overwrite of the stale module.
        (tmp_path / "old.ko").hardlink_to(installed)

    note = hw.install_root_module(export, "", {"FROST_MEMERR_MODULE": str(module)})

    assert installed.read_bytes() == b"prebuilt module"
    assert stat.S_IMODE(installed.stat().st_mode) == 0o644
    assert list(target.iterdir()) == [installed]
    assert note == f"installed frost_memerr.ko in {target} (FROST_MEMERR_MODULE)"
    if stale:
        assert (tmp_path / "old.ko").read_bytes() == b"stale module"


def test_uboot_ramdisk_wraps_the_composed_modules(tmp_path: Path) -> None:
    """The ramdisk target passes the composed archive and RISC-V image type."""
    helper = _load_module(DEBIAN_KERNEL)
    app = _linux_boot_tree(tmp_path)
    mkimage = tmp_path / "image tool"
    mkimage.write_text(
        "#!/usr/bin/env python3\n"
        "from pathlib import Path\nimport sys\n"
        "assert sys.argv[1:10] == ['-A', 'riscv', '-O', 'linux', '-T', 'ramdisk', '-C', 'none', '-d']\n"
        "Path(sys.argv[-1]).write_bytes(Path(sys.argv[-2]).read_bytes())\n"
    )
    mkimage.chmod(0o755)
    result = subprocess.run(
        ["make", "-C", str(app), "rootfs.uimg", f"MKIMAGE={mkimage}"],
        env=_linux_boot_env(app),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    members = {
        name: data
        for name, _, data in helper.cpio_members((app / "rootfs.uimg").read_bytes())
    }
    for driver in helper.DRIVERS:
        assert f"lib/modules/{helper.KERNEL_RELEASE}/{driver.name}.ko" in members
        assert driver.init_script in members
    subprocess.run(
        ["make", "-C", str(app), "clean"], env=_linux_boot_env(app), check=True
    )
    assert not (app / "rootfs.uimg").exists()


def test_linux_boot_make_rebuilds_initrd_for_module_overrides(tmp_path: Path) -> None:
    """Prebuilt module overrides track literal names, digests, errors, and default return."""
    helper = _load_module(DEBIAN_KERNEL)
    app = _linux_boot_tree(tmp_path)
    mkimage = tmp_path / "mkimage"
    mkimage.write_text(
        "#!/usr/bin/env python3\n"
        "from pathlib import Path\nimport sys\n"
        "Path(sys.argv[-1]).write_bytes(Path(sys.argv[-2]).read_bytes())\n"
    )
    mkimage.chmod(0o755)

    net_a = tmp_path / "net_a.ko"
    net_b = tmp_path / "net_b.ko"
    mem_a = tmp_path / "mem_a.ko"
    net_a.write_bytes(b"net10g-build-A")
    net_b.write_bytes(b"net10g-build-B")
    mem_a.write_bytes(b"memerr-build-A")
    os.utime(net_b, (1_000_000, 1_000_000))

    def build(
        *,
        net: str | None,
        mem: str | None,
        target: str = "rootfs.uimg",
        extra: tuple[str, ...] = (),
        env_extra: dict[str, str] | None = None,
        expect_ok: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        env = _linux_boot_env(app)
        if net is None:
            env.pop("FROST_NET10G_MODULE", None)
        else:
            env["FROST_NET10G_MODULE"] = net
        if mem is None:
            env.pop("FROST_MEMERR_MODULE", None)
        else:
            env["FROST_MEMERR_MODULE"] = mem
        if env_extra:
            env.update(env_extra)
        result = subprocess.run(
            ["make", "-C", str(app), target, f"MKIMAGE={mkimage}", *extra],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if expect_ok:
            assert result.returncode == 0, result.stdout + result.stderr
        else:
            assert result.returncode != 0
        return result

    def member_bytes(path: Path, driver_name: str) -> bytes:
        members = {
            name: data for name, _, data in helper.cpio_members(path.read_bytes())
        }
        return members[f"lib/modules/{helper.KERNEL_RELEASE}/{driver_name}.ko"]

    # Dry run must not create the override stamp.
    build(net=str(net_a), mem=str(mem_a), extra=("-n",))
    assert not (app / ".initrd-modules.stamp").exists()

    build(net=str(net_a), mem=str(mem_a))
    assert member_bytes(app / "rootfs.cpio", "frost_net10g") == b"net10g-build-A"
    assert member_bytes(app / "rootfs.uimg", "frost_net10g") == b"net10g-build-A"
    assert member_bytes(app / "rootfs.cpio", "frost_memerr") == b"memerr-build-A"

    # Unchanged inputs must not rebuild rootfs.cpio.
    cpio_mtime = (app / "rootfs.cpio").stat().st_mtime_ns
    build(net=str(net_a), mem=str(mem_a))
    assert (app / "rootfs.cpio").stat().st_mtime_ns == cpio_mtime

    # Switching FROST_NET10G_MODULE to an older file must rebuild both archives.
    build(net=str(net_b), mem=str(mem_a))
    assert member_bytes(app / "rootfs.cpio", "frost_net10g") == b"net10g-build-B"
    assert member_bytes(app / "rootfs.uimg", "frost_net10g") == b"net10g-build-B"

    # Overwriting FROST_MEMERR_MODULE in place with an old mtime must also rebuild.
    mem_a.write_bytes(b"memerr-build-B")
    os.utime(mem_a, (1_000_000, 1_000_000))
    build(net=str(net_b), mem=str(mem_a))
    assert member_bytes(app / "rootfs.cpio", "frost_memerr") == b"memerr-build-B"

    # A literal '-' file must be hashed by redirection, not as stdin.
    dash = app / "-"
    dash.write_bytes(b"first")
    build(net="-", mem=str(mem_a), target=str(app / "rootfs.cpio"))
    assert member_bytes(app / "rootfs.cpio", "frost_net10g") == b"first"
    dash.write_bytes(b"second")
    os.utime(dash, (1_000_000, 1_000_000))
    build(net="-", mem=str(mem_a), target=str(app / "rootfs.cpio"))
    assert member_bytes(app / "rootfs.cpio", "frost_net10g") == b"second"

    # An inherited path containing '$' must not undergo Make variable expansion.
    dollar = tmp_path / "a$b.ko"
    dollar.write_bytes(b"dollar-v1")
    build(net=str(dollar), mem=str(mem_a))
    assert member_bytes(app / "rootfs.cpio", "frost_net10g") == b"dollar-v1"
    dollar.write_bytes(b"dollar-v2")
    os.utime(dollar, (1_000_000, 1_000_000))
    build(net=str(dollar), mem=str(mem_a))
    assert member_bytes(app / "rootfs.cpio", "frost_net10g") == b"dollar-v2"

    # A failing sha256sum must abort the stamp and preserve the previous stamp.
    stamp_before = (app / ".initrd-modules.stamp").read_bytes()
    bad_bin = tmp_path / "bad_bin"
    bad_bin.mkdir()
    bad_sha = bad_bin / "sha256sum"
    bad_sha.write_text("#!/bin/sh\nexit 1\n")
    bad_sha.chmod(0o755)
    build(
        net=str(net_a),
        mem=str(mem_a),
        target=".initrd-modules.stamp",
        env_extra={"PATH": f"{bad_bin}:{os.environ.get('PATH', '')}"},
        expect_ok=False,
    )
    assert (app / ".initrd-modules.stamp").read_bytes() == stamp_before

    # Unsetting overrides returns the stamp to default state.
    build(net=None, mem=None, target=".initrd-modules.stamp")
    assert (app / ".initrd-modules.stamp").read_text() == (
        "FROST_NET10G_MODULE=default\nFROST_MEMERR_MODULE=default\n"
    )

    # A missing override must fail repeatedly without corrupting the stamp.
    missing = tmp_path / "does_not_exist.ko"
    build(net=str(missing), mem=str(mem_a), expect_ok=False)
    build(net=str(missing), mem=str(mem_a), expect_ok=False)

    subprocess.run(
        ["make", "-C", str(app), "clean"], env=_linux_boot_env(app), check=True
    )
    assert not (app / ".initrd-modules.stamp").exists()

    # The stamp and its temporary files are ignored by git.
    gitignore = (REPO_ROOT / "sw/apps/linux_boot/.gitignore").read_text().splitlines()
    assert ".initrd-modules.stamp" in gitignore
    assert ".initrd-modules.stamp.*" in gitignore
    if (REPO_ROOT / ".git").exists():
        ignored = subprocess.run(
            [
                "git",
                "-C",
                str(REPO_ROOT),
                "check-ignore",
                "sw/apps/linux_boot/.initrd-modules.stamp",
                "sw/apps/linux_boot/.initrd-modules.stamp.tmp",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert ignored.returncode == 0, ignored.stderr


def test_linux_boot_make_substitutes_the_kernel_and_initramfs(tmp_path: Path) -> None:
    """Pass FROST_LINUX_KERNEL and FROST_LINUX_INITRD through to the packer.

    Identical substitutes must produce identical outputs. Other files use their
    Image header for DTB placement and retain default bootargs. Requires make,
    dtc, and the image's RISC-V toolchain.
    """
    packer = _load_module(SBI_PACKER)
    helper = _load_module(DEBIAN_KERNEL)
    app = _linux_boot_tree(tmp_path)
    result = _make_linux_boot(app)
    assert result.returncode == 0, result.stderr
    defaults = _output_digests(app)
    copies = tmp_path / "copies"
    copies.mkdir()
    debian_image = helper.kernel_image(tmp_path / "debian-kernel")
    (copies / "Image").write_bytes(debian_image.read_bytes())
    # The composed initramfs make just wrote; the next make clean removes it.
    (copies / "rootfs.cpio").write_bytes((app / "rootfs.cpio").read_bytes())
    result = _make_linux_boot(
        app,
        FROST_LINUX_KERNEL=str(copies / "Image"),
        FROST_LINUX_INITRD=str(copies / "rootfs.cpio"),
    )
    assert result.returncode == 0, result.stderr
    assert _output_digests(app) == defaults

    # A bss past +16 MiB puts the DTB at +18 MiB.
    kernel = _linux_image(packer, image_size=0xF03000) + bytes(range(256)) * 8
    initrd = bytes(range(3, 256)) * 9  # not a whole number of words
    (tmp_path / "vmlinux").write_bytes(kernel)
    (tmp_path / "initrd.img").write_bytes(initrd)
    result = _make_linux_boot(
        app,
        FROST_LINUX_KERNEL=str(tmp_path / "vmlinux"),
        FROST_LINUX_INITRD=str(tmp_path / "initrd.img"),
    )
    assert result.returncode == 0, result.stderr
    records = _ddr_records(app / "sw_ddr.mem")
    assert list(records) == [0, 0x20_0000, 0x120_0000, 0x121_0000]
    assert records[packer.PAYLOAD_OFFSET][: len(kernel)] == kernel
    assert records[0x121_0000][: len(initrd)] == initrd
    dts = (app / "frost.dts").read_text()
    assert f'bootargs = "{packer.DEFAULT_BOOTARGS}";' in dts
    assert "linux,initrd-start = <0x00000000 0x81210000>;" in dts
    assert f"linux,initrd-end = <0x00000000 0x{0x8121_0000 + len(initrd):08x}>;" in dts
    assert "li   a1, 0x81200000" in (app / "frost_boot_shim.S").read_text()


@pytest.mark.parametrize(
    ("variables", "initramfs", "ip"),
    [
        ({}, False, "dhcp"),
        ({"FROST_LINUX_IP": STATIC_IP}, False, STATIC_IP),
        ({"FROST_INITRD": "initrd.img"}, False, "dhcp"),
        ({"FROST_LINUX_INITRD": "initrd.img"}, True, "dhcp"),
        (
            {"FROST_LINUX_INITRD": "initrd.img", "FROST_LINUX_IP": STATIC_IP},
            True,
            STATIC_IP,
        ),
    ],
    ids=[
        "kernel-dhcp",
        "kernel-static",
        "kernel-packer-env",
        "initramfs-dhcp",
        "initramfs-static",
    ],
)
def test_linux_boot_make_nfsroot(
    tmp_path: Path, variables: dict[str, str], initramfs: bool, ip: str
) -> None:
    """FROST_LINUX_NFSROOT selects the export; FROST_LINUX_INITRD mounts it.

    Without FROST_LINUX_INITRD, omit the initramfs even if FROST_INITRD is set.
    With it, pack the initramfs and select boot=nfs. Requires make, dtc, and
    the image's RISC-V toolchain.
    """
    packer = _load_module(SBI_PACKER)
    app = _linux_boot_tree(tmp_path)
    initrd = bytes(range(5, 256)) * 11
    (tmp_path / "initrd.img").write_bytes(initrd)
    environment = {"FROST_LINUX_NFSROOT": NFS_EXPORT, **variables}
    for name in ("FROST_LINUX_INITRD", "FROST_INITRD"):
        if name in environment:
            environment[name] = str(tmp_path / "initrd.img")
    result = _make_linux_boot(app, **environment)
    assert result.returncode == 0, result.stderr
    dts = (app / "frost.dts").read_text()
    bootargs = packer.nfsroot_bootargs(NFS_EXPORT, ip, initramfs)
    assert f'bootargs = "{bootargs}";' in dts
    offsets = [packer.FW_OFFSET, packer.PAYLOAD_OFFSET, LOWEST_DTB_OFFSET]
    records = _ddr_records(app / "sw_ddr.mem")
    if initramfs:
        offsets.append(LOWEST_DTB_OFFSET + packer.DTB_SLOT_BYTES)
        assert records[offsets[-1]][: len(initrd)] == initrd
        assert "linux,initrd-start = <0x00000000 0x81010000>;" in dts
    else:
        assert "initrd" not in dts
    assert list(records) == offsets


@pytest.mark.parametrize(
    ("variables", "message"),
    [
        ({"FROST_LINUX_IP": STATIC_IP}, "--ip applies only with --nfsroot"),
        (
            {"FROST_LINUX_IP": "dhcp", "FROST_LINUX_INITRD": "rootfs.cpio"},
            "--ip applies only with --nfsroot",
        ),
        ({"FROST_LINUX_KERNEL": "missing"}, "No rule to make target"),
        (
            {"FROST_LINUX_NFSROOT": NFS_EXPORT, "FROST_LINUX_INITRD": "missing"},
            "No rule to make target",
        ),
    ],
    ids=["ip", "ip-initrd", "missing-kernel", "missing-initrd"],
)
def test_linux_boot_make_rejects(
    tmp_path: Path, variables: dict[str, str], message: str
) -> None:
    """Make packs nothing for ip= without an NFS root or a missing substitute."""
    app = _linux_boot_tree(tmp_path)
    images = tmp_path / "linux" / "build-mmu" / "images"
    paths = {"FROST_LINUX_KERNEL", "FROST_LINUX_INITRD"}
    environment = {
        name: str(images / value) if name in paths else value
        for name, value in variables.items()
    }
    result = _make_linux_boot(app, **environment)
    assert result.returncode != 0
    assert message in result.stderr
    assert not (app / "sw_ddr.mem").exists()


def test_linux_boot_make_refuses_a_build_directory_that_built_a_kernel(
    tmp_path: Path,
) -> None:
    """Reject a Buildroot tree configured to build a kernel before invoking it.

    Its BR2_GLOBAL_PATCH_DIR may name the absent board/frost/patches directory.
    Reapplying defconfig would leave deselected perf and elfutils in target/;
    require cleanup instead.
    """
    app = _linux_boot_tree(tmp_path)
    # A frost-stress source newer than the images, so the Buildroot stage runs.
    sources = (
        tmp_path / "linux" / "buildroot-external" / "package" / "frost-stress" / "src"
    )
    sources.mkdir(parents=True)
    (sources / "frost_stress.c").write_text("int main(void) { return 0; }\n")
    # Date the images at the epoch so the source is newer by construction: files written
    # within one filesystem timestamp tick share an mtime and make then skips the stage.
    for stale in (tmp_path / "linux" / "build-mmu" / "images").iterdir():
        if stale.is_file():
            os.utime(stale, ns=(1, 1))
    # A Buildroot that shouts if it is invoked at all.
    buildroot = tmp_path / "linux" / "buildroot"
    buildroot.mkdir()
    (buildroot / "Makefile").write_text("%:\n\t@echo BUILDROOT_INVOKED\n")
    external = tmp_path / "linux" / "buildroot-external"
    (tmp_path / "linux" / "build-mmu" / ".config").write_text(
        f'BR2_EXTERNAL_FROST_PATH="{external}"\n'
        "BR2_LINUX_KERNEL=y\n"
        f'BR2_GLOBAL_PATCH_DIR="{external}/board/frost/patches"\n'
    )

    result = _make_linux_boot(app)
    assert result.returncode != 0
    assert "is configured to build a kernel" in result.stdout
    assert "make -C sw/apps/linux_boot distclean" in result.stdout
    assert "BUILDROOT_INVOKED" not in result.stdout
    assert not (app / "sw_ddr.mem").exists()


def test_linux_boot_make_rebuilds_firmware_after_an_opensbi_change(
    tmp_path: Path,
) -> None:
    """Check firmware inputs on every make without rebuilding the userspace."""
    app = _linux_boot_tree(tmp_path)
    linux = tmp_path / "linux"
    firmware = linux / "build-mmu" / "images" / "fw_jump.bin"
    defconfig = linux / "opensbi_frost_defconfig"
    defconfig.write_text("CONFIG_FDT_IRQCHIP_PLIC=y\n")
    builder = linux / "opensbi_build.py"
    revision = linux / "source-revision"
    revision.write_text("revision one\n")
    toolchain = linux / "toolchain-version"
    toolchain.write_text("compiler one\n")
    builder.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "linux = Path(__file__).parent\n"
        "out = Path(sys.argv[sys.argv.index('--out') + 1])\n"
        "firmware = out / 'platform/generic/firmware'\n"
        "data = b''.join((linux / name).read_bytes() for name in "
        "('opensbi_frost_defconfig', 'source-revision', 'toolchain-version', 'opensbi_build.py'))\n"
        "for ext in ('bin', 'elf'):\n"
        "    path = firmware / ('fw_jump.' + ext)\n"
        "    if path.read_bytes() != data: path.write_bytes(data)\n"
        "with (linux / 'firmware-checks').open('a') as log: log.write('check\\n')\n"
    )
    for path in (defconfig, builder):
        os.utime(path, ns=(1, 1))
    (linux / "build-mmu" / ".config").write_text(
        f'BR2_EXTERNAL_FROST_PATH="{linux / "buildroot-external"}"\n'
    )
    runs = tmp_path / "buildroot-runs"
    buildroot = linux / "buildroot"
    buildroot.mkdir()
    (buildroot / "Makefile").write_text(f"all:\n\ttouch '{runs}'\n\texit 1\n")
    command = ["make", "--no-print-directory", "-C", str(app), str(firmware)]
    env = _linux_boot_env(app)

    before = None
    for check_count, changed in enumerate(
        (None, None, defconfig, revision, toolchain, builder), start=1
    ):
        if changed is not None:
            changed.write_text(changed.read_text() + "# changed\n")
            os.utime(changed, ns=(1, 1))
        result = subprocess.run(
            command, env=env, capture_output=True, text=True, timeout=60
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert not runs.exists()
        expected = b"".join(
            path.read_bytes() for path in (defconfig, revision, toolchain, builder)
        )
        assert firmware.read_bytes() == expected
        assert (linux / "firmware-checks").read_text().splitlines() == [
            "check"
        ] * check_count
        if check_count == 2:
            assert firmware.stat().st_mtime_ns == before
        before = firmware.stat().st_mtime_ns


@pytest.mark.parametrize("hybrid", ("0", "1"))
def test_linux_boot_make_builds_the_firmware_of_the_named_design(
    tmp_path: Path, hybrid: str
) -> None:
    """FROST_LINUX_RVY_HYBRID=1 reaches the OpenSBI build as --rvy-hybrid."""
    app = _linux_boot_tree(tmp_path)
    firmware = tmp_path / "linux" / "build-mmu" / "images" / "fw_jump.bin"
    result = subprocess.run(
        ["make", "--no-print-directory", "-n", "-C", str(app), str(firmware)],
        env=_linux_boot_env(app, FROST_LINUX_RVY_HYBRID=hybrid),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "opensbi_build.py" in result.stdout
    assert ("--rvy-hybrid" in result.stdout.split()) == (hybrid == "1")


def test_linux_boot_make_reuses_packed_images_when_firmware_matches(
    tmp_path: Path,
) -> None:
    """An unchanged firmware check preserves the packed Linux images."""
    app = _linux_boot_tree(tmp_path)
    result = _make_linux_boot(app)
    assert result.returncode == 0, result.stdout + result.stderr
    before = (app / "sw_ddr.mem").stat().st_mtime_ns
    result = subprocess.run(
        ["make", "-C", str(app)],
        env=_linux_boot_env(app),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (app / "sw_ddr.mem").stat().st_mtime_ns == before


def test_linux_boot_make_repacks_for_the_dot4_switch(tmp_path: Path) -> None:
    """Changing only FROST_VECTOR_DOT4 repacks the generated device tree."""
    app = _linux_boot_tree(tmp_path)
    result = _make_linux_boot(app)
    assert result.returncode == 0, result.stdout + result.stderr
    original = (app / "frost.dtb").read_bytes()
    assert b"zvdot4a8i\0" in original and b"zvqdotq\0" in original
    result = subprocess.run(
        ["make", "-C", str(app)],
        env=_linux_boot_env(app, FROST_VECTOR_DOT4="0"),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    repacked = (app / "frost.dtb").read_bytes()
    assert b"zvdot4a8i" not in repacked and b"zvqdotq" not in repacked


def test_linux_pack_stamp_dry_run_preserves_files(tmp_path: Path) -> None:
    """An existing or missing stamp stays unchanged during a Make preview."""
    app = _linux_boot_tree(tmp_path)
    stamp = app / ".pack-config.stamp"
    env = _linux_boot_env(app, FROST_LINUX_NFSROOT="host:/guest's root")
    command = ["make", "-C", str(app), stamp.name]

    def run(*options: str) -> None:
        result = subprocess.run(
            [*command, *options], env=env, capture_output=True, text=True, timeout=30
        )
        assert result.returncode == 0, result.stdout + result.stderr

    run("-n")
    assert list(app.glob(f"{stamp.name}*")) == [], "dry run created a stamp file"

    run()
    content = stamp.read_bytes()
    mtime = stamp.stat().st_mtime_ns
    assert b"""--nfsroot "host:/guest's root" """ in content
    run()
    assert stamp.stat().st_mtime_ns == mtime

    env["FROST_LINUX_NFSROOT"] = "host:/different"
    run("-n")
    assert list(app.glob(f"{stamp.name}*")) == [stamp]
    assert (stamp.read_bytes(), stamp.stat().st_mtime_ns) == (content, mtime)


def test_linux_boot_make_repacks_for_shim_flags_and_rejects_empty_dot4(
    tmp_path: Path,
) -> None:
    """Pack stamp tracks FROST_SHIM_MARCH/MABI and distinguishes unset vs empty DOT4."""
    app = _linux_boot_tree(tmp_path)
    shim_log = tmp_path / "shim_gcc.log"
    for name, script in (
        (
            "shim-gcc",
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> "{shim_log}"\n'
            'while [ "$#" -gt 1 ]; do\n'
            '    if [ "$1" = -o ]; then echo shim > "$2"; exit 0; fi\n'
            "    shift\n"
            "done\n"
            "exit 1\n",
        ),
        ("shim-objcopy", '#!/bin/sh\ncp "$3" "$4"\n'),
    ):
        (tmp_path / name).write_text(script)
        (tmp_path / name).chmod(0o755)

    def run_make(**extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["make", "-C", str(app)],
            env=_linux_boot_env(app, RISCV_PREFIX=str(tmp_path / "shim-"), **extra),
            capture_output=True,
            text=True,
            timeout=60,
        )

    res = run_make()
    assert res.returncode == 0, res.stdout + res.stderr
    calls = shim_log.read_text().splitlines()
    assert len(calls) == 1
    assert "-march=rv64i_zicsr" in calls[-1] and "-mabi=lp64" in calls[-1]
    mtime = (app / "sw_ddr.mem").stat().st_mtime_ns

    res = run_make()
    assert res.returncode == 0, res.stdout + res.stderr
    assert len(shim_log.read_text().splitlines()) == 1
    assert (app / "sw_ddr.mem").stat().st_mtime_ns == mtime

    # Explicit empty FROST_VECTOR_DOT4 must fail instead of reusing the unset build.
    for _ in range(2):
        bad = run_make(FROST_VECTOR_DOT4="")
        assert bad.returncode != 0
        assert "FROST_VECTOR_DOT4 must be 0 or 1" in bad.stderr

    # Restoring unset FROST_VECTOR_DOT4 repacks cleanly.
    res = run_make()
    assert res.returncode == 0, res.stdout + res.stderr
    assert len(shim_log.read_text().splitlines()) == 2

    # Direct unset -> empty -> unset round trips plus non-empty overrides for
    # FROST_SHIM_MARCH / FROST_SHIM_MABI must repack and pass/omit flags.
    for extra, expect_in, expect_out in (
        ({"FROST_SHIM_MARCH": ""}, ["-mabi=lp64"], ["-march="]),
        ({}, ["-march=rv64i_zicsr", "-mabi=lp64"], []),
        ({"FROST_SHIM_MABI": ""}, ["-march=rv64i_zicsr"], ["-mabi="]),
        ({}, ["-march=rv64i_zicsr", "-mabi=lp64"], []),
        ({"FROST_SHIM_MARCH": "rv64imac"}, ["-march=rv64imac", "-mabi=lp64"], []),
        ({"FROST_SHIM_MARCH": ""}, ["-mabi=lp64"], ["-march="]),
        ({"FROST_SHIM_MABI": "lp64d"}, ["-march=rv64i_zicsr", "-mabi=lp64d"], []),
        ({"FROST_SHIM_MABI": ""}, ["-march=rv64i_zicsr"], ["-mabi="]),
    ):
        before_calls = len(shim_log.read_text().splitlines())
        res = run_make(**extra)
        assert res.returncode == 0, res.stdout + res.stderr
        calls = shim_log.read_text().splitlines()
        assert len(calls) == before_calls + 1
        for tok in expect_in:
            assert tok in calls[-1], (extra, calls[-1])
        for tok in expect_out:
            assert tok not in calls[-1], (extra, calls[-1])
        res_again = run_make(**extra)
        assert res_again.returncode == 0, res_again.stdout + res_again.stderr
        assert len(shim_log.read_text().splitlines()) == before_calls + 1


def _wait_fs_tick(directory: Path, ref_mtime_ns: int) -> None:
    """Wait until a new file in directory receives an mtime strictly past ref_mtime_ns."""
    probe = directory / ".mtime-probe"
    for _ in range(200):
        probe.write_bytes(b"")
        mtime_ns = probe.stat().st_mtime_ns
        probe.unlink()
        if mtime_ns > ref_mtime_ns:
            return
        time.sleep(0.005)


def _setup_incremental_pack_app(
    tmp_path: Path, app: str
) -> tuple[Path, Path, Path, Any]:
    """Build a hermetic incremental make fixture for linux_boot or opensbi_smoke."""
    shim_log = tmp_path / "shim_gcc.log"
    for name, script in (
        (
            "shim-gcc",
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> "{shim_log}"\n'
            'while [ "$#" -gt 1 ]; do\n'
            '    if [ "$1" = -o ]; then echo shim > "$2"; exit 0; fi\n'
            "    shift\n"
            "done\n"
            "exit 1\n",
        ),
        ("shim-objcopy", '#!/bin/sh\ncp "$3" "$4"\n'),
    ):
        (tmp_path / name).write_text(script)
        (tmp_path / name).chmod(0o755)

    if app == "linux_boot":
        app_dir = _linux_boot_tree(tmp_path)
        stamp_path = app_dir / ".pack-config.stamp"

        def run_linux_boot(**extra: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["make", "-C", str(app_dir)],
                env=_linux_boot_env(
                    app_dir, RISCV_PREFIX=str(tmp_path / "shim-"), **extra
                ),
                capture_output=True,
                text=True,
                timeout=60,
            )

        return app_dir, stamp_path, shim_log, run_linux_boot

    assert app == "opensbi_smoke"
    app_dir = tmp_path / "opensbi_smoke"
    app_dir.mkdir()
    shutil.copy2(APPS / "opensbi_smoke" / "Makefile", app_dir / "Makefile")
    (app_dir / "payload.bin").write_bytes(b"data")
    (app_dir / "firmware.bin").write_bytes(b"firm")
    stamp_path = app_dir / ".config.stamp"
    base_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("FROST_", "MAKE", "MFLAGS"))
        and key not in {"FPGA_CPU_CLK_FREQ", "RISCV_PREFIX"}
    }
    command = [
        "make",
        "--no-print-directory",
        "-o",
        "payload.bin",
        "-o",
        str(app_dir / "firmware.bin"),
        f"FROST_ROOT={REPO_ROOT}",
        "FROST_LINUX_VECTOR=1",
        f"FW_BIN={app_dir / 'firmware.bin'}",
        f"RISCV_PREFIX={tmp_path / 'shim-'}",
        "sw_ddr.mem",
    ]

    def run_opensbi_smoke(**extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command,
            cwd=app_dir,
            env={**base_env, **extra},
            capture_output=True,
            text=True,
            timeout=60,
        )

    return app_dir, stamp_path, shim_log, run_opensbi_smoke


@pytest.mark.parametrize("app", ["linux_boot", "opensbi_smoke"])
@pytest.mark.parametrize(
    ("switch", "stamp_key", "transitions"),
    [
        pytest.param(
            "FROST_ZFBFMIN",
            "zfbfmin",
            (
                (
                    {"FROST_ZFBFMIN": "0", "FROST_VECTOR_ZVFBFWMA": "0"},
                    {"zvfbfmin"},
                    True,
                ),
                (
                    {"FROST_ZFBFMIN": "1", "FROST_VECTOR_ZVFBFWMA": "0"},
                    {"zfbfmin", "zvfbfmin"},
                    True,
                ),
            ),
            id="zfbfmin",
        ),
        pytest.param(
            "FROST_VECTOR_ZVFBFMIN",
            "zvfbfmin",
            (
                (
                    {"FROST_VECTOR_ZVFBFMIN": "0", "FROST_VECTOR_ZVFBFWMA": "0"},
                    {"zfbfmin"},
                    True,
                ),
                (
                    {"FROST_VECTOR_ZVFBFMIN": "1", "FROST_VECTOR_ZVFBFWMA": "0"},
                    {"zfbfmin", "zvfbfmin"},
                    True,
                ),
            ),
            id="zvfbfmin",
        ),
        pytest.param(
            "FROST_VECTOR_ZVFBFWMA",
            "zvfbfwma",
            (
                ({"FROST_VECTOR_ZVFBFWMA": "0"}, {"zfbfmin", "zvfbfmin"}, True),
                (
                    {"FROST_VECTOR_ZVFBFWMA": "1"},
                    {"zfbfmin", "zvfbfmin", "zvfbfwma"},
                    True,
                ),
            ),
            id="zvfbfwma",
        ),
        pytest.param(
            "FROST_VECTOR_BF16_ROLLING",
            "bf16_rolling",
            (
                (
                    {"FROST_VECTOR_BF16_ROLLING": "1"},
                    {"zfbfmin", "zvfbfmin", "zvfbfwma"},
                    True,
                ),
                (
                    {"FROST_VECTOR_BF16_ROLLING": "0"},
                    {"zfbfmin", "zvfbfmin", "zvfbfwma"},
                    True,
                ),
            ),
            id="bf16_rolling",
        ),
        pytest.param(
            "FROST_VECTOR_ZVFH",
            "zvfh",
            (
                (
                    {"FROST_VECTOR_ZVFH": "0"},
                    {"zfbfmin", "zvfbfmin", "zvfbfwma"},
                    False,
                ),
                ({"FROST_VECTOR_ZVFH": "1"}, {"zfbfmin", "zvfbfmin", "zvfbfwma"}, True),
            ),
            id="zvfh",
        ),
    ],
)
def test_make_bf16_stamp_incremental_round_trips(
    tmp_path: Path,
    app: str,
    switch: str,
    stamp_key: str,
    transitions: tuple[tuple[dict[str, str], set[str], bool], ...],
) -> None:
    """BF16/Zvfh stamps distinguish unset vs empty and track legal 0/1 transitions."""
    packer = _load_module(SBI_PACKER)
    bf16_all = {"zfbfmin", "zvfbfmin", "zvfbfwma"}
    app_dir, stamp_path, shim_log, run_make = _setup_incremental_pack_app(tmp_path, app)

    def assert_dtb(expected_bf16: set[str], expect_zvfh: bool) -> None:
        props = packer.fdt_cpu_isa_info((app_dir / "frost.dtb").read_bytes())[
            "properties"
        ]
        assert set(props) == {"riscv,isa", "riscv,isa-extensions"}
        for prop_name, tokens in props.items():
            token_set = set(tokens)
            assert token_set & bf16_all == expected_bf16, prop_name
            assert ("zvfh" in token_set) is expect_zvfh, prop_name
            assert "zvfhmin" in token_set, prop_name

    def assert_stamp_value(value: str) -> None:
        prefix = f"{stamp_key}="
        tokens = stamp_path.read_text().split()
        assert [token for token in tokens if token.startswith(prefix)] == [
            prefix + value
        ]

    # 1. Unset twice: builds once, second run reuses with unchanged mtime.
    res = run_make()
    assert res.returncode == 0, res.stdout + res.stderr
    assert len(shim_log.read_text().splitlines()) == 1
    assert_stamp_value("unset")
    assert_dtb(bf16_all, True)
    mtime = (app_dir / "sw_ddr.mem").stat().st_mtime_ns

    res_repeat = run_make()
    assert res_repeat.returncode == 0, res_repeat.stdout + res_repeat.stderr
    assert len(shim_log.read_text().splitlines()) == 1
    assert (app_dir / "sw_ddr.mem").stat().st_mtime_ns == mtime

    # 2. Empty twice: stamp does not alias unset; both invocations fail validation.
    _wait_fs_tick(tmp_path, mtime)
    for _ in range(2):
        bad = run_make(**{switch: ""})
        assert bad.returncode != 0
        assert "BF16 and Zvfh switches must be 0 or 1" in bad.stderr
        assert_stamp_value("set:")
    assert len(shim_log.read_text().splitlines()) == 1

    # 3. Restored unset: rebuilds cleanly, then reuses on an identical repeat.
    res_restored = run_make()
    assert res_restored.returncode == 0, res_restored.stdout + res_restored.stderr
    assert len(shim_log.read_text().splitlines()) == 2
    assert_stamp_value("unset")
    assert_dtb(bf16_all, True)
    mtime = (app_dir / "sw_ddr.mem").stat().st_mtime_ns

    res_restored_repeat = run_make()
    assert res_restored_repeat.returncode == 0, (
        res_restored_repeat.stdout + res_restored_repeat.stderr
    )
    assert len(shim_log.read_text().splitlines()) == 2
    assert (app_dir / "sw_ddr.mem").stat().st_mtime_ns == mtime

    # 4. Legal 0/1 transitions with valid dependencies rebuild once and reuse on repeat.
    expected_calls = 2
    for env_vars, expected_bf16, expect_zvfh in transitions:
        _wait_fs_tick(tmp_path, mtime)
        res_step = run_make(**env_vars)
        assert res_step.returncode == 0, res_step.stdout + res_step.stderr
        expected_calls += 1
        assert len(shim_log.read_text().splitlines()) == expected_calls
        assert_stamp_value(f"set:{env_vars[switch]}")
        assert_dtb(expected_bf16, expect_zvfh)
        new_mtime = (app_dir / "sw_ddr.mem").stat().st_mtime_ns
        assert new_mtime != mtime
        mtime = new_mtime

        res_step_repeat = run_make(**env_vars)
        assert res_step_repeat.returncode == 0, (
            res_step_repeat.stdout + res_step_repeat.stderr
        )
        assert len(shim_log.read_text().splitlines()) == expected_calls
        assert (app_dir / "sw_ddr.mem").stat().st_mtime_ns == mtime


@pytest.mark.parametrize("app", ["linux_boot", "opensbi_smoke"])
def test_make_bf16_stamp_rejects_mac_without_minima(tmp_path: Path, app: str) -> None:
    """Invalid MAC-without-minima combinations never reuse a cached build."""
    packer = _load_module(SBI_PACKER)
    bf16_all = {"zfbfmin", "zvfbfmin", "zvfbfwma"}
    app_dir, _, shim_log, run_make = _setup_incremental_pack_app(tmp_path, app)

    res = run_make()
    assert res.returncode == 0, res.stdout + res.stderr
    assert len(shim_log.read_text().splitlines()) == 1
    mtime = (app_dir / "sw_ddr.mem").stat().st_mtime_ns

    res_repeat = run_make()
    assert res_repeat.returncode == 0, res_repeat.stdout + res_repeat.stderr
    assert len(shim_log.read_text().splitlines()) == 1
    assert (app_dir / "sw_ddr.mem").stat().st_mtime_ns == mtime

    _wait_fs_tick(tmp_path, mtime)
    for bad_env in (
        {"FROST_ZFBFMIN": "0"},
        {"FROST_VECTOR_ZVFBFMIN": "0"},
        {
            "FROST_ZFBFMIN": "0",
            "FROST_VECTOR_ZVFBFMIN": "0",
            "FROST_VECTOR_ZVFBFWMA": "1",
        },
    ):
        for _ in range(2):
            bad = run_make(**bad_env)
            assert bad.returncode != 0
            assert "Zvfbfwma needs both BF16 minimum extensions" in bad.stderr
    assert len(shim_log.read_text().splitlines()) == 1

    res_restored = run_make()
    assert res_restored.returncode == 0, res_restored.stdout + res_restored.stderr
    assert len(shim_log.read_text().splitlines()) == 2
    props = packer.fdt_cpu_isa_info((app_dir / "frost.dtb").read_bytes())["properties"]
    for tokens in props.values():
        assert set(tokens) & bf16_all == bf16_all


def test_validate_platform_dtb_rejects_nul_separated_riscv_isa(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject a multi-string riscv,isa that advertises the draft dot products."""
    packer = _load_module(SBI_PACKER)
    plain = packer.gen_dts(
        clk_hz=packer.X3_CLK_HZ,
        initrd_range=None,
        bootargs="",
        model="x3",
        board="x3",
        vector=True,
        dot4=False,
    )
    assert 'riscv,isa = "' in plain
    edited = re.sub(
        r'riscv,isa = "([^"]+)";',
        r'riscv,isa = "\1_zvqdotq", "extra";',
        plain,
        count=1,
    )
    assert edited != plain
    dtb = packer.compile_dtb(edited, tmp_path, "dtc")
    with pytest.raises(ValueError, match="riscv,isa must be a single"):
        packer.fdt_cpu_isa_info(dtb)
    for dot4 in ("0", "1"):
        monkeypatch.setenv("FROST_VECTOR_DOT4", dot4)
        with pytest.raises(ValueError, match="riscv,isa must be a single"):
            packer.validate_platform_dtb(
                dtb,
                board="x3",
                vector=True,
                vlen=256,
                clk_hz=packer.X3_CLK_HZ,
                mem_limit=packer.MEM_SIZE,
                source="t",
            )


@pytest.mark.parametrize(
    ("board", "vector", "clock"),
    [
        ("x3", "1", 322_265_625),
        ("vcu118", "0", 200_000_000),
        ("vcu118", "1", 100_000_000),
    ],
)
def test_linux_boot_clock_defaults(
    tmp_path: Path, board: str, vector: str, clock: int
) -> None:
    """Standalone make and direct packing select the same board clock."""
    app = _linux_boot_tree(tmp_path)
    result = _make_linux_boot(app, FROST_LINUX_BOARD=board, FROST_LINUX_VECTOR=vector)
    assert result.returncode == 0, result.stderr
    packer = _load_module(SBI_PACKER)
    out = tmp_path / "direct"
    env = _linux_boot_env(app)
    result = subprocess.run(
        [
            sys.executable,
            SBI_PACKER,
            "--board",
            board,
            "--vector" if vector == "1" else "--no-vector",
            "--firmware",
            tmp_path / "linux/build-mmu/images/fw_jump.bin",
            "--payload",
            _load_module(DEBIAN_KERNEL).kernel_image(tmp_path / "debian-kernel"),
            "--out",
            out,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    for tree in (app / "frost.dtb", out / "frost.dtb"):
        for node, prop in (
            ("/cpus", "timebase-frequency"),
            (f"/soc@0/serial@{packer.UART_BASE:x}", "clock-frequency"),
            (f"/soc@0/ethernet@{packer.NIC_BASE:x}", "clock-frequency"),
        ):
            assert _fdt_cells(tree, node, prop) == [clock]


@pytest.mark.parametrize("vector", ["0", "1"])
def test_linux_boot_make_rejects_foreign_clock(tmp_path: Path, vector: str) -> None:
    """An exported clock for another board cannot configure VCU118."""
    app = _linux_boot_tree(tmp_path)
    result = _make_linux_boot(
        app,
        FROST_LINUX_BOARD="vcu118",
        FROST_LINUX_VECTOR=vector,
        FPGA_CPU_CLK_FREQ="322265625",
    )
    assert result.returncode != 0
    assert "VCU118" in result.stderr and "clock" in result.stderr
    assert not (app / "sw_ddr.txt").exists()


# --- Debian's kernel ------------------------------------------------------------


def test_debian_kernel_pin_is_self_consistent() -> None:
    """Require pinned package names, versions, sizes, and hashes to agree.

    Reject filename/release mismatches before a download can select the wrong
    kernel.
    """
    helper = _load_module(DEBIAN_KERNEL)
    assert helper.KERNEL_RELEASE.startswith(helper.KERNEL_ABI + "-")
    # The banner ends at the release: the kernel prints "Linux version <release>
    # (<builder>) ...", and without the trailing space the marker would also
    # match a release this one is only a prefix of.
    assert helper.KERNEL_BANNER == f"Linux version {helper.KERNEL_RELEASE} "
    assert not f"Linux version {helper.KERNEL_RELEASE}-debug (x)".startswith(
        helper.KERNEL_BANNER
    )
    assert f"Linux version {helper.KERNEL_RELEASE} (deb)".startswith(
        helper.KERNEL_BANNER
    )
    assert helper.SOURCE_VERSION.split("-")[0] == helper.KERNEL_ABI.split("+")[0]
    assert re.fullmatch(r"\d{8}T\d{6}Z", helper.SNAPSHOT)
    names = set()
    for package in helper.PACKAGES:
        assert re.fullmatch(r"[0-9a-f]{64}", package.sha256), package.name
        assert package.size > 0
        assert package.members
        assert package.filename.endswith(f"_{helper.SOURCE_VERSION}_{package.arch}.deb")
        assert package.url.startswith(helper.SNAPSHOT_BASE + "/")
        assert helper.SNAPSHOT in package.url
        names.add(package.name)
    assert helper.KERNEL_PACKAGE.name == f"linux-binary-{helper.KERNEL_RELEASE}"
    assert helper.KERNEL_BASE_PACKAGE.name == f"linux-base-{helper.KERNEL_RELEASE}"
    assert f"linux-headers-{helper.KERNEL_RELEASE}" in names
    assert f"linux-headers-{helper.KERNEL_ABI}-common" in names
    # linux-kbuild is Multi-Arch: foreign, so the host build of it drives the
    # riscv64 headers tree; every other package is riscv64 or architecture-less.
    kbuild = next(p for p in helper.PACKAGES if p.name.startswith("linux-kbuild"))
    assert kbuild.arch == "amd64"
    assert {p.arch for p in helper.PACKAGES} == {"riscv64", "all", "amd64"}


def test_debian_kernel_paths_need_no_network() -> None:
    """Resolve cache paths without downloads and honor the cache override.

    Input digests name directories, so changed inputs cannot overwrite one
    that a concurrent reader is using.
    """
    helper = _load_module(DEBIAN_KERNEL)
    cache = Path("/tmp/frost-debian-cache")
    assert helper.cache_dir(cache) == cache
    key = helper.pin_digest()
    assert re.fullmatch(r"[0-9a-f]{16}", key)
    assert helper.sysroot(cache) == cache / f"sysroot-{key}"
    assert helper.kernel_image(cache) == (
        helper.sysroot(cache)
        / "usr"
        / "lib"
        / "modules"
        / helper.KERNEL_RELEASE
        / "vmlinuz"
    )
    assert helper.kernel_build_dir(cache) == (
        helper.sysroot(cache) / "usr" / "src" / f"linux-headers-{helper.KERNEL_RELEASE}"
    )
    assert helper.symvers(cache) == helper.kernel_build_dir(cache) / "Module.symvers"


def test_debian_kernel_entries_are_keyed_on_their_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Change cache directories when the pin, extraction revision, or toolchain changes.

    kbuild records the compiler name and header path, not toolchain contents;
    changing the cache directory prevents reuse of stale objects.
    """
    helper = _load_module(DEBIAN_KERNEL)
    cache = Path("/tmp/frost-debian-cache")
    monkeypatch.setattr(
        helper, "toolchain_identity", lambda cross=None: (Path("gcc"), "A")
    )
    first_sysroot, first_module = helper.sysroot(cache), helper.module_dir(cache)
    monkeypatch.setattr(
        helper, "toolchain_identity", lambda cross=None: (Path("gcc"), "B")
    )
    assert helper.sysroot(cache) == first_sysroot  # the pin did not change
    assert helper.module_dir(cache) != first_module  # the toolchain did
    monkeypatch.setattr(helper, "EXTRACT_VERSION", helper.EXTRACT_VERSION + 1)
    assert helper.sysroot(cache) != first_sysroot
    assert helper.module_dir(cache) != first_module


# --- a cold cache, offline ------------------------------------------------------
# Synthetic packages exercise cold-cache behavior without downloads.


def _ar_archive(members: list[tuple[str, bytes]]) -> bytes:
    """Return an ar archive of (name, bytes), the container format of a .deb."""
    out = b"!<arch>\n"
    for name, data in members:
        header = (
            f"{name:<16}{0:<12}{0:<6}{0:<6}{0o100644:<8o}{len(data):<10}".encode()
            + b"`\n"
        )
        assert len(header) == 60, len(header)
        out += header + data + (b"\n" if len(data) % 2 else b"")
    return out


def _data_tar(entries: list[tuple[str, str, bytes]]) -> bytes:
    """Return a data.tar.xz of (kind, name, payload); kinds: dir, file, link."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:xz") as tar:
        for kind, name, payload in entries:
            info = tarfile.TarInfo("./" + name)  # Debian's own spelling
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tar.addfile(info)
            elif kind == "link":
                info.type = tarfile.SYMTYPE
                info.linkname = payload.decode()
                tar.addfile(info)
            else:
                info.size = len(payload)
                info.mode = 0o755 if name.endswith(("fixdep", "modpost")) else 0o644
                tar.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def _synthetic_packages(helper: ModuleType) -> dict[str, bytes]:
    """Return synthetic pinned .debs keyed by filename.

    Include the members that extraction selects and fixups rewrite, so a cold
    run exercises both.
    """
    release, abi = helper.KERNEL_RELEASE, helper.KERNEL_ABI
    headers = f"usr/src/linux-headers-{release}"
    common = f"usr/src/linux-headers-{abi}-common"
    kbuild = f"usr/lib/linux-kbuild-{abi}"
    contents: dict[str, list[tuple[str, str, bytes]]] = {
        f"linux-binary-{release}": [
            ("dir", f"usr/lib/modules/{release}", b""),
            ("file", f"usr/lib/modules/{release}/vmlinuz", b"Image" * 100),
            # Skipped by the member filter: anything outside vmlinuz.
            ("file", f"usr/lib/modules/{release}/kernel/drivers/x.ko", b"x" * 1000),
        ],
        f"linux-base-{release}": [
            ("dir", f"usr/lib/modules/{release}", b""),
            (
                "file",
                f"usr/lib/modules/{release}/config",
                _synthetic_kernel_config(helper).encode(),
            ),
            ("file", f"usr/lib/modules/{release}/System.map", b"0 T _start\n"),
        ],
        f"linux-headers-{abi}-common": [
            ("dir", common, b""),
            ("file", f"{common}/Makefile", b"VERSION = 7\n"),
            ("dir", f"{common}/include", b""),
            ("file", f"{common}/include/linux/kernel.h", b"/* h */\n"),
        ],
        f"linux-headers-{release}": [
            ("dir", headers, b""),
            (
                "file",
                f"{headers}/Makefile",
                (
                    f"KBUILD_OUTPUT=/usr/src/linux-headers-{release}\n"
                    f"include /usr/src/linux-headers-{abi}-common/Makefile\n"
                ).encode(),
            ),
            (
                "file",
                f"{headers}/.kernelvariables",
                f"override ARCH = riscv\noverride CROSS_COMPILE = "
                f"{helper.DEBIAN_CROSS_COMPILE}\n".encode(),
            ),
            ("file", f"{headers}/.config", b"# CONFIG_MODVERSIONS is not set\n"),
            ("file", f"{headers}/Module.symvers", b"0x12345678\tfoo\tvmlinux\n"),
            ("dir", f"{headers}/arch", b""),
            ("file", f"{headers}/arch/riscv/Makefile", b"# arch\n"),
            ("dir", f"{headers}/include", b""),
            ("file", f"{headers}/include/generated/autoconf.h", b"/* c */\n"),
            (
                "link",
                f"{headers}/scripts",
                f"../../lib/linux-kbuild-{abi}/scripts".encode(),
            ),
            (
                "link",
                f"{headers}/tools",
                f"../../lib/linux-kbuild-{abi}/tools".encode(),
            ),
            # Deliberately not selected: the BTF base, whose absence makes
            # kbuild skip module BTF instead of demanding pahole.
            ("file", f"{headers}/vmlinux", b"btf-base"),
        ],
        f"linux-kbuild-{abi}": [
            ("dir", kbuild, b""),
            ("file", f"{kbuild}/scripts/basic/fixdep", b"\x7fELF-fixdep"),
            ("file", f"{kbuild}/scripts/mod/modpost", b"\x7fELF-modpost"),
        ],
    }
    debs = {}
    for package in helper.PACKAGES:
        debs[package.filename] = _ar_archive(
            [
                ("debian-binary", b"2.0\n"),
                ("control.tar.xz", _data_tar([("file", "control", b"Package: x\n")])),
                ("data.tar.xz", _data_tar(contents[package.name])),
            ]
        )
    return debs


def _offline_download(helper: ModuleType, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Serve the synthetic packages in place of the network; return a fetch log."""
    debs = _synthetic_packages(helper)
    fetched: list[str] = []

    def download(package: Any, dl_dir: Path) -> Path:
        dl_dir.mkdir(parents=True, exist_ok=True)
        path = dl_dir / package.filename
        if not path.exists():
            fetched.append(package.filename)
            path.write_bytes(debs[package.filename])
        return path

    monkeypatch.setattr(helper, "download", download)
    return fetched


def test_debian_kernel_cli_prints_only_the_path_on_a_cold_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Keep stdout to one path, including on a cold cache; send progress to stderr.

    Buildroot captures the image command's stdout as a filename.
    """
    helper = _load_module(DEBIAN_KERNEL)
    fetched = _offline_download(helper, monkeypatch)
    cache = tmp_path / "cache"
    assert helper.main(["--cache", str(cache), "image"]) == 0
    captured = capsys.readouterr()
    assert captured.out == f"{helper.kernel_image(cache)}\n"
    assert Path(captured.out.strip()).is_file()
    assert len(fetched) == len(helper.PACKAGES)  # it really was cold
    assert "extracted into" in captured.err  # the progress went the other way

    # Warm: same single line, no work, and no re-download.
    assert helper.main(["--cache", str(cache), "image"]) == 0
    warm = capsys.readouterr()
    assert warm.out == f"{helper.kernel_image(cache)}\n"
    assert warm.err == ""
    assert len(fetched) == len(helper.PACKAGES)

    for command in (["fetch"], ["release"], ["image", "--no-fetch"]):
        assert helper.main(["--cache", str(cache), *command]) == 0
        assert len(capsys.readouterr().out.splitlines()) == 1, command


def test_debian_kernel_cold_extraction_selects_and_fixes_the_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extraction keeps what the module build needs and drops the rest.

    The arch Makefile's absolute include is rewritten relative to itself, so the
    tree builds outside /usr/src, and the BTF-base vmlinux is left out so kbuild
    skips module BTF rather than demanding pahole.
    """
    helper = _load_module(DEBIAN_KERNEL)
    _offline_download(helper, monkeypatch)
    cache = tmp_path / "cache"
    root = helper.fetch(cache)
    assert root == helper.sysroot(cache)
    for path in helper.required_files(root).values():
        assert path.is_file(), path
    build = helper.kernel_build_dir(cache)
    assert not (build / "vmlinux").exists()
    assert not (
        root / "usr" / "lib" / "modules" / helper.KERNEL_RELEASE / "kernel"
    ).exists()
    assert not (
        root / "usr" / "lib" / "modules" / helper.KERNEL_RELEASE / "System.map"
    ).exists()
    makefile = (build / "Makefile").read_text()
    assert "/usr/src/" not in makefile
    assert "KBUILD_OUTPUT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))" in makefile
    assert "$(dir $(lastword $(MAKEFILE_LIST)))" in makefile
    # The relative include resolves, and the kbuild symlinks resolve inside.
    assert (build / makefile.split("include ", 1)[1].strip().split(")))")[1]).exists()
    assert (build / "scripts" / "basic" / "fixdep").exists()


def test_debian_kernel_rejects_packaging_that_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed include line, KBUILD_OUTPUT, or cross prefix fails loudly."""
    helper = _load_module(DEBIAN_KERNEL)
    _offline_download(helper, monkeypatch)
    root = tmp_path / "root"
    headers = root / "usr" / "src" / f"linux-headers-{helper.KERNEL_RELEASE}"
    headers.mkdir(parents=True)
    (headers / "Makefile").write_text("include /somewhere/else/Makefile\n")
    (headers / ".kernelvariables").write_text(
        "override CROSS_COMPILE = riscv64-linux-\n"
    )
    with pytest.raises(RuntimeError, match="expected an include"):
        helper.fix_headers_tree(root)
    (headers / "Makefile").write_text(
        f"include /usr/src/linux-headers-{helper.KERNEL_ABI}-common/Makefile\n"
    )
    with pytest.raises(RuntimeError, match="KBUILD_OUTPUT"):
        helper.fix_headers_tree(root)
    (headers / "Makefile").write_text(
        f"KBUILD_OUTPUT=/usr/src/linux-headers-{helper.KERNEL_RELEASE}\n"
        f"include /usr/src/linux-headers-{helper.KERNEL_ABI}-common/Makefile\n"
    )
    with pytest.raises(RuntimeError, match="DEBIAN_CROSS_COMPILE"):
        helper.fix_headers_tree(root)


def test_debian_kernel_revalidates_a_damaged_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validate published entries against their manifests before reuse.

    Replace incomplete or damaged trees; directory existence is insufficient.
    """
    helper = _load_module(DEBIAN_KERNEL)
    fetched = _offline_download(helper, monkeypatch)
    cache = tmp_path / "cache"
    root = helper.fetch(cache)
    assert helper.manifest_holds(root)
    downloads = len(fetched)

    image = helper.kernel_image(cache)
    image.write_bytes(image.read_bytes()[:-1])  # truncated
    assert not helper.manifest_holds(root)
    assert helper.fetch(cache) == root
    assert helper.manifest_holds(root)
    assert len(fetched) == downloads  # the verified .debs were reused

    (root / helper.MANIFEST_NAME).unlink()  # an interrupted publish
    assert not helper.manifest_holds(root)
    helper.fetch(cache)
    assert helper.manifest_holds(root)

    image.unlink()
    assert not helper.manifest_holds(root)
    helper.fetch(cache)
    assert helper.kernel_image(cache).is_file()


@pytest.mark.parametrize(
    "damage",
    ["partial", "utf8", "duplicate", "directory"],
)
def test_debian_kernel_recovers_from_malformed_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    """Malformed records, invalid UTF-8, duplicate keys, or a directory re-extract cleanly."""
    helper = _load_module(DEBIAN_KERNEL)
    fetched = _offline_download(helper, monkeypatch)
    cache = tmp_path / "cache"
    root = helper.fetch(cache)
    assert helper.manifest_holds(root)
    downloads = len(fetched)

    manifest = root / helper.MANIFEST_NAME
    original = manifest.read_bytes()
    if damage == "partial":
        manifest.write_bytes(original + b"image\n")
    elif damage == "utf8":
        manifest.write_bytes(original + b"\xff")
    elif damage == "duplicate":
        manifest.write_bytes(original + original)
    else:
        manifest.unlink()
        manifest.mkdir()

    assert not helper.manifest_holds(root)
    assert helper.fetch(cache) == root
    assert helper.manifest_holds(root)
    assert len(fetched) == downloads


def test_debian_kernel_rebuilds_an_incomplete_toolchain_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wrapper directory without its completion marker is rebuilt, not trusted.

    Publishing renames the new staging onto the entry, which cannot replace a
    directory that still holds files, so the incomplete one must go first.
    """
    helper = _load_module(DEBIAN_KERNEL)
    tools = tmp_path / "toolchain"
    tools.mkdir()
    for name in ("gcc", "objcopy", "ld"):
        tool = tools / f"riscv64-test-linux-{name}"
        tool.write_text("#!/bin/sh\nexit 0\n")
        tool.chmod(0o755)
    prefix = str(tools / "riscv64-test-linux-")
    monkeypatch.setattr(
        helper,
        "toolchain_identity",
        lambda cross=None: (tools / "riscv64-test-linux-gcc", "test toolchain"),
    )
    cache = tmp_path / "cache"
    out = helper.toolchain_bin(cache, prefix)
    objcopy = out / f"{helper.DEBIAN_CROSS_COMPILE}objcopy"
    assert (out / ".complete").is_file() and objcopy.is_file()

    (out / ".complete").unlink()  # a partial delete
    objcopy.unlink()
    assert helper.toolchain_bin(cache, prefix) == out
    assert (out / ".complete").is_file() and objcopy.is_file()
    assert list((cache / "staging").iterdir()) == []


def test_debian_kernel_publishes_whole_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader sees a complete entry or none: staging is private and renamed.

    A failure part-way leaves nothing published, and nothing under staging.
    """
    helper = _load_module(DEBIAN_KERNEL)
    _offline_download(helper, monkeypatch)
    cache = tmp_path / "cache"

    def boom(root: Path) -> None:
        raise RuntimeError("extraction interrupted")

    monkeypatch.setattr(helper, "fix_headers_tree", boom)
    with pytest.raises(RuntimeError, match="interrupted"):
        helper.fetch(cache)
    assert not helper.sysroot(cache).exists()
    assert list((cache / "staging").iterdir()) == []
    # No stray partial downloads either.
    assert [p.name for p in (cache / "dl").iterdir() if p.name.startswith(".")] == []


def test_debian_kernel_download_rejects_a_wrong_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A complete but substituted download fails validation without retrying."""
    helper = _load_module(DEBIAN_KERNEL)
    package = helper.KERNEL_PACKAGE
    dl_dir = tmp_path / "dl"

    class Response(io.BytesIO):
        length = len(b"not it")

        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *_: object) -> None:
            return None

    monkeypatch.setattr(
        helper.urllib.request, "urlopen", lambda url, timeout=0: Response(b"not it")
    )
    delays: list[int] = []
    monkeypatch.setattr(helper.time, "sleep", delays.append)
    with pytest.raises(RuntimeError, match=f"expected {package.size} bytes"):
        helper.download(package, dl_dir)
    assert list(dl_dir.iterdir()) == []
    assert not delays


def test_debian_kernel_verifies_the_module_it_builds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Publish modules only when metadata matches the pin's release and ABI mode.

    When CONFIG_MODVERSIONS is enabled, require both the release and matching
    symbol CRCs against Module.symvers. When CONFIG_MODVERSIONS is disabled
    (the 7.3 pin), require exact vermagic release matching and reject
    modversions modules.
    """
    helper = _load_module(DEBIAN_KERNEL)
    release = helper.KERNEL_RELEASE
    plain_magic = f"{release} SMP preempt mod_unload riscv"
    modver_magic = f"{release} SMP mod_unload modversions riscv"
    symvers = tmp_path / "Module.symvers"
    symvers.write_text("0x0800473f\t__cond_resched\tvmlinux\tEXPORT_SYMBOL\t\n")
    monkeypatch.setattr(helper, "symvers", lambda cache=None: symvers)
    assert helper.kernel_symbol_crcs(symvers) == {"__cond_resched": 0x0800473F}

    def stub(magic: str, crcs: dict[str, int], name: str = "frost_net10g") -> None:
        monkeypatch.setattr(
            helper,
            "module_info",
            lambda module, objcopy: {"name": [name], "vermagic": [magic]},
        )
        monkeypatch.setattr(helper, "module_symbol_crcs", lambda module, objcopy: crcs)

    module = tmp_path / "frost_net10g.ko"
    module.write_bytes(b"ko")

    # Mode 1: CONFIG_MODVERSIONS disabled (Debian 7.3 pin).
    monkeypatch.setattr(helper, "kernel_uses_modversions", lambda cache=None: False)
    stub(plain_magic, {})
    helper.verify_module(module, None, "objcopy")
    stub(f"{release}-debug SMP preempt mod_unload riscv", {})
    with pytest.raises(RuntimeError, match="is not .*'s"):
        helper.verify_module(module, None, "objcopy")
    stub("6.12.113+deb13-riscv64 SMP mod_unload riscv", {})
    with pytest.raises(RuntimeError, match="is not"):
        helper.verify_module(module, None, "objcopy")
    stub(modver_magic, {})
    with pytest.raises(RuntimeError, match="disables CONFIG_MODVERSIONS"):
        helper.verify_module(module, None, "objcopy")
    stub(plain_magic, {}, name="something_else")
    with pytest.raises(RuntimeError, match="modinfo name"):
        helper.verify_module(module, None, "objcopy")

    # Mode 2: CONFIG_MODVERSIONS enabled.
    monkeypatch.setattr(helper, "kernel_uses_modversions", lambda cache=None: True)
    stub(modver_magic, {"__cond_resched": 0x0800473F})
    helper.verify_module(module, None, "objcopy")
    stub(f"{release}-debug SMP mod_unload modversions riscv", {})
    with pytest.raises(RuntimeError, match="is not .*'s"):
        helper.verify_module(module, None, "objcopy")
    stub("6.18.7 SMP mod_unload modversions riscv", {})
    with pytest.raises(RuntimeError, match="is not"):
        helper.verify_module(module, None, "objcopy")
    stub(plain_magic, {})
    with pytest.raises(RuntimeError, match="modversions"):
        helper.verify_module(module, None, "objcopy")
    stub(modver_magic, {"__cond_resched": 0xDEADBEEF})
    with pytest.raises(RuntimeError, match="symbol CRCs do not match"):
        helper.verify_module(module, None, "objcopy")
    stub(modver_magic, {"not_exported": 0x1})
    with pytest.raises(RuntimeError, match="symbol CRCs do not match"):
        helper.verify_module(module, None, "objcopy")
    stub(modver_magic, {"__cond_resched": 0x0800473F}, name="something_else")
    with pytest.raises(RuntimeError, match="modinfo name"):
        helper.verify_module(module, None, "objcopy")


def _parse_versions(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, blob: bytes
) -> dict[str, int]:
    """Run module_symbol_crcs over a given __versions section."""
    monkeypatch.setattr(helper, "elf_section", lambda module, section, objcopy: blob)
    return dict(helper.module_symbol_crcs(Path("x.ko"), "objcopy"))


@pytest.mark.parametrize("blob", [b"", b"\x00" * 65], ids=["empty", "truncated"])
def test_debian_kernel_module_versions_section_must_parse(
    blob: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A module with no symbol CRCs, or a truncated section, is refused."""
    helper = _load_module(DEBIAN_KERNEL)
    with pytest.raises(RuntimeError, match="__versions"):
        _parse_versions(helper, monkeypatch, blob)


def test_debian_kernel_module_versions_entries_decode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A well-formed __versions section decodes to name/CRC pairs.

    The layout is struct modversion_info: an unsigned long CRC then a 56-byte
    name, which is what the pinned kernel's modpost emits.
    """
    helper = _load_module(DEBIAN_KERNEL)
    names = ("__platform_driver_register", "memcpy")
    blob = b"".join(
        struct.pack("<Q", crc) + name.encode().ljust(56, b"\0")
        for crc, name in zip((0xF5150B14, 0x69ACDF38), names)
    )
    assert _parse_versions(helper, monkeypatch, blob) == {
        "__platform_driver_register": 0xF5150B14,
        "memcpy": 0x69ACDF38,
    }
    assert helper.MODVERSION_ENTRY == 64


def _newc_archive(entries: list[tuple[str, int, bytes]]) -> bytes:
    """Return a real newc cpio archive, padded to 512 as GNU cpio writes one."""
    helper = _load_module(DEBIAN_KERNEL)
    out = b""
    for index, (name, mode, data) in enumerate(entries, start=1):
        out += helper.cpio_entry(name, mode, data, ino=index)
    out += helper.cpio_entry(helper.CPIO_TRAILER, 0)
    return out + b"\0" * (-len(out) % helper.CPIO_BLOCK)


# A base archive shaped like Buildroot's, with the frost_stress that
# check_base_initramfs() looks inside.
BASE_ENTRIES = [
    ("etc", 0o040755, b""),
    ("etc/init.d", 0o040755, b""),
    ("etc/init.d/rcS", 0o100755, b"#!/bin/sh\nfor i in /etc/init.d/S??*; do\n"),
    ("usr", 0o040755, b""),
    ("usr/bin", 0o040755, b""),
    (
        "usr/bin/frost_stress",
        0o100755,
        b"ELF...FROST_COUNTERS...FROST_USERSPACE_STRESS",
    ),
]


def test_debian_kernel_initramfs_appends_a_second_real_archive(
    tmp_path: Path,
) -> None:
    """Append a module cpio archive without changing the base archive's bytes.

    The kernel unpacks concatenated archives in order, adding the module to
    Buildroot userspace without rebuilding it. Both archives must still parse.
    """
    helper = _load_module(DEBIAN_KERNEL)
    base_bytes = _newc_archive(BASE_ENTRIES)
    base = tmp_path / "rootfs.cpio"
    base.write_bytes(base_bytes)
    module = tmp_path / "frost_net10g.ko"
    module.write_bytes(bytes(range(211)) * 3)
    memerr = tmp_path / "frost_memerr.ko"
    memerr.write_bytes(bytes(range(131)) * 2)
    out = helper.compose_initramfs(
        base,
        tmp_path / "composed.cpio",
        modules={"frost_net10g": module, "frost_memerr": memerr},
    )
    composed = out.read_bytes()
    assert composed.startswith(base_bytes)
    assert len(composed) % helper.CPIO_ALIGN == 0

    members = dict(
        (name, (mode, data)) for name, mode, data in helper.cpio_members(composed)
    )
    # Both archives' members are visible, in one walk.
    for name, mode, data in BASE_ENTRIES:
        assert members[name] == (mode, data)
    release = helper.KERNEL_RELEASE
    assert members[f"lib/modules/{release}/frost_net10g.ko"] == (
        0o100644,
        module.read_bytes(),
    )
    assert members[f"lib/modules/{release}/frost_memerr.ko"] == (
        0o100644,
        memerr.read_bytes(),
    )
    assert (
        members[f"lib/modules/{release}/modules.dep"][1]
        == b"frost_net10g.ko:\nfrost_memerr.ko:\n"
    )
    for driver in helper.DRIVERS:
        mode, script = members[driver.init_script]
        assert mode == 0o100755, "rcS runs /etc/init.d/S??* as programs"
        assert f"MODULE=/lib/modules/{release}/{driver.name}.ko" in script.decode()
        assert driver.pass_token in script.decode()
    for directory in ("lib", "lib/modules", f"lib/modules/{release}"):
        assert members[directory][0] == 0o040755, directory


def test_debian_kernel_snapshots_modules_before_unlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second build can update the same output as soon as the lock drops."""
    helper = _load_module(DEBIAN_KERNEL)
    base = tmp_path / "base.cpio"
    base.write_bytes(_newc_archive(BASE_ENTRIES))
    cache = tmp_path / "cache"
    for driver in helper.DRIVERS:
        monkeypatch.delenv(driver.env, raising=False)

    @contextlib.contextmanager
    def unlock_then_replace(root: Path) -> Iterator[None]:
        yield
        for module in root.glob("*/*.ko"):
            module.write_bytes(b"next build")

    def finish_build(module: Path, root: Path, objcopy: str, name: str) -> None:
        module.write_bytes(name.encode())

    monkeypatch.setattr(helper, "cache_lock", unlock_then_replace)
    monkeypatch.setattr(helper, "fetch", lambda root: root)
    monkeypatch.setattr(helper, "toolchain_bin", lambda root, cross: root)
    monkeypatch.setattr(
        helper, "module_dir", lambda root, cross, driver: root / driver.name
    )
    monkeypatch.setattr(helper, "run_logged", lambda command, env: None)
    monkeypatch.setattr(helper, "verify_module", finish_build)
    out = helper.compose_initramfs(base, tmp_path / "out.cpio", cache)
    members = {n: data for n, _, data in helper.cpio_members(out.read_bytes())}
    for driver in helper.DRIVERS:
        name = f"{driver.name}.ko"
        assert (cache / driver.name / name).read_bytes() == b"next build"
        packed = members[f"lib/modules/{helper.KERNEL_RELEASE}/{name}"]
        assert packed == driver.name.encode()


def test_debian_kernel_loader_script_checks_the_running_release(
    tmp_path: Path,
) -> None:
    """Check uname -r before insmod and report mismatches.

    With symbol CRCs and CONFIG_MODVERSIONS, insmod ignores vermagic's release
    field; successful loading alone cannot identify the running kernel.
    """
    helper = _load_module(DEBIAN_KERNEL)
    members = dict(
        (name, data)
        for name, _, data in helper.cpio_members(
            helper.module_cpio({driver: b"ko" for driver in helper.DRIVERS})
        )
    )
    script = members[helper.MODULE_INIT_SCRIPT].decode()
    assert script.startswith("#!/bin/sh\n")
    assert "$(uname -r)" in script
    assert f"EXPECT={helper.KERNEL_RELEASE}" in script
    assert '"$RUNNING" != "$EXPECT"' in script
    assert f'echo "{helper.MODULE_PASS_TOKEN} $RUNNING"' in script
    assert helper.MODULE_FAIL_TOKEN in script
    assert helper.MODULE_PASS_LINE == (
        f"{helper.MODULE_PASS_TOKEN} {helper.KERNEL_RELEASE}"
    )
    # It is a shell script the target's /bin/sh will run, and it never fails rcS.
    path = tmp_path / "S03frost-net10g"
    path.write_text(script)
    subprocess.run(["sh", "-n", str(path)], check=True)

    # Run it with a stub uname on PATH: a mismatch prints the fail token and the
    # release it saw, and never reaches insmod.
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "uname").write_text(f"#!/bin/sh\necho {helper.KERNEL_RELEASE}-debug\n")
    (stubs / "insmod").write_text("#!/bin/sh\necho INSMOD-RAN\n")
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    path.chmod(0o755)
    done = subprocess.run(
        ["sh", str(path), "start"],
        capture_output=True,
        text=True,
        env={"PATH": f"{stubs}:/usr/bin:/bin"},
        check=True,
    )
    assert helper.MODULE_FAIL_TOKEN in done.stdout
    assert f"{helper.KERNEL_RELEASE}-debug" in done.stdout
    assert "INSMOD-RAN" not in done.stdout
    assert helper.MODULE_PASS_TOKEN not in done.stdout


def test_debian_kernel_initramfs_rejects_an_unaligned_base(tmp_path: Path) -> None:
    """A base whose length is not a multiple of four breaks the kernel's padding.

    init/initramfs.c's do_reset walks the NULs between two archives and then
    requires the remainder to be four-byte aligned: four, not the 512 that GNU
    cpio happens to pad a whole archive to.
    """
    helper = _load_module(DEBIAN_KERNEL)
    assert helper.CPIO_ALIGN == 4
    modules = _prebuilt_modules(tmp_path)
    base = tmp_path / "rootfs.cpio"

    # newc members require four-byte alignment; 512-byte archive padding is
    # optional and must not be required here.
    unpadded = _newc_archive(BASE_ENTRIES).rstrip(b"\0")
    unpadded += b"\0" * (-len(unpadded) % helper.CPIO_ALIGN)
    assert len(unpadded) % helper.CPIO_ALIGN == 0
    assert len(unpadded) % helper.CPIO_BLOCK != 0
    base.write_bytes(unpadded)
    composed = helper.compose_initramfs(base, tmp_path / "ok.cpio", modules=modules)
    assert composed.read_bytes().startswith(unpadded)

    # One byte more is not aligned, and the kernel's unpacker would reject it.
    base.write_bytes(unpadded + b"\0")
    with pytest.raises(RuntimeError, match="multiple of 4"):
        helper.compose_initramfs(base, tmp_path / "no.cpio", modules=modules)


def test_default_bootargs_disable_ipv6() -> None:
    """The default bootargs disable IPv6 and set rdinit.

    Debian's kernel builds IPv6 in, and its frames would fail frost_nettest's
    idle checks.
    """
    packer = _load_module(SBI_PACKER)
    assert "ipv6.disable=1" in packer.DEFAULT_BOOTARGS
    assert "rdinit=/sbin/init" in packer.DEFAULT_BOOTARGS


def test_post_image_packs_debian_kernel_and_the_composed_initramfs() -> None:
    """Buildroot's post-image hook packs Debian's Image and the NIC module with it.

    ``Image`` is what a Buildroot kernel would be called, and this tree builds
    none, so the payload has to stay the staged ``Image-debian``.
    """
    text = POST_IMAGE.read_text()
    assert "debian_kernel.py" in text
    assert '--payload "${BINARIES_DIR}/Image-debian"' in text
    assert '--initrd "${BINARIES_DIR}/rootfs-frost.cpio"' in text
    assert '--payload "${BINARIES_DIR}/Image"' not in text


def test_qemu_ci_job_boots_the_packed_debian_pair() -> None:
    """CI's QEMU job boots the post-image hook's own files with its bootargs.

    The -append string has to stay the packer's DEFAULT_BOOTARGS, or the job
    stops testing the boot the board gets.
    """
    packer = _load_module(SBI_PACKER)
    text = CI_WORKFLOW.read_text()
    assert "-kernel /img/Image-debian" in text
    assert "-initrd /img/rootfs-frost.cpio" in text
    assert f'-append "{packer.DEFAULT_BOOTARGS}"' in text
    assert "tests/ci_qemu_boot.py:/workspace/tests/ci_qemu_boot.py:ro" in text
    assert "ssnpm=true" in text
    assert "images/Image-debian" in text and "images/rootfs-frost.cpio" in text
    # The Debian packages are cached like Buildroot's downloads.
    assert "linux/debian-kernel/dl" in text
    # The probes are built and installed in frost-stress and run by inittab.
    mk = (
        REPO_ROOT / "linux/buildroot-external/package/frost-stress/frost-stress.mk"
    ).read_text()
    inittab = (
        REPO_ROOT
        / "linux/buildroot-external/board/frost/rootfs-overlay-mmu/etc/inittab"
    ).read_text()
    for program in ("frost_sigprobe", "frost_supm_probe"):
        assert f"{program}.c" in mk
        assert f"$(TARGET_DIR)/usr/bin/{program}" in mk
        assert f"::sysinit:/usr/bin/{program}" in inittab


def test_debian_kernel_refuses_a_base_that_cannot_drive_the_gates(
    tmp_path: Path,
) -> None:
    """Reject base archives with no frost_stress or no counter-mode token.

    Buildroot does not detect package source edits, so cached payloads can be
    stale. Report how to rebuild them.
    """
    helper = _load_module(DEBIAN_KERNEL)
    modules = _prebuilt_modules(tmp_path)
    base = tmp_path / "rootfs.cpio"

    stale = [
        (
            name,
            mode,
            b"ELF...FROST_USERSPACE_STRESS" if "frost_stress" in name else data,
        )
        for name, mode, data in BASE_ENTRIES
    ]
    base.write_bytes(_newc_archive(stale))
    with pytest.raises(RuntimeError, match="predates FROST_COUNTERS"):
        helper.compose_initramfs(base, tmp_path / "out.cpio", modules=modules)
    try:
        helper.compose_initramfs(base, tmp_path / "out.cpio", modules=modules)
    except RuntimeError as refused:
        assert "frost-stress-rebuild" in str(refused)

    without = [entry for entry in BASE_ENTRIES if "frost_stress" not in entry[0]]
    base.write_bytes(_newc_archive(without))
    with pytest.raises(RuntimeError, match="holds no /usr/bin/frost_stress"):
        helper.compose_initramfs(base, tmp_path / "out.cpio", modules=modules)

    # A later archive replaces files of an earlier one, so a stale copy after
    # (or before) a current one is refused as well.
    current, outdated = _newc_archive(BASE_ENTRIES), _newc_archive(stale)
    for layers in (current + outdated, outdated + current):
        base.write_bytes(layers)
        with pytest.raises(RuntimeError, match="predates FROST_COUNTERS"):
            helper.compose_initramfs(base, tmp_path / "out.cpio", modules=modules)

    # The kernel resolves other spellings of the path to the same file.
    for spelled in (
        "./usr/bin/frost_stress",
        "/usr/bin/frost_stress",
        "usr//bin/frost_stress",
        "usr/bin/../bin/frost_stress",
    ):
        base.write_bytes(current + _newc_archive([(spelled, 0o100755, b"ELF...old")]))
        with pytest.raises(RuntimeError, match="predates FROST_COUNTERS"):
            helper.compose_initramfs(base, tmp_path / "out.cpio", modules=modules)

    # A symbolic link's data is its target path, which can contain the token.
    link = ("usr/bin/frost_stress", 0o120777, b"/tmp/FROST_COUNTERS")
    base.write_bytes(current + _newc_archive([link]))
    with pytest.raises(RuntimeError, match="is not a regular file"):
        helper.compose_initramfs(base, tmp_path / "out.cpio", modules=modules)

    # The current archive passes, and nothing was written for the refusals.
    base.write_bytes(_newc_archive(BASE_ENTRIES))
    assert helper.compose_initramfs(
        base, tmp_path / "out.cpio", modules=modules
    ).exists()


def test_counter_token_matches_the_program_that_prints_it() -> None:
    """The token the initramfs check looks for is the one frost_stress prints."""
    helper = _load_module(DEBIAN_KERNEL)
    source = (
        REPO_ROOT
        / "linux"
        / "buildroot-external"
        / "package"
        / "frost-stress"
        / "src"
        / "frost_stress.c"
    ).read_text()
    assert f'printf("{helper.INITRAMFS_COUNTER_TOKEN}:' in source
    assert helper.INITRAMFS_COUNTER_PROGRAM.endswith("frost_stress")
    # The mode the stage types is implemented, and it counts a child from its exec.
    assert '"--counters"' in source
    assert "enable_on_exec = 1" in source
    assert "attr.inherit = 1" in source


def test_linux_boot_make_rebuilds_a_stale_test_userspace() -> None:
    """Changes to the package recipe or sources must rebuild the archive.

    Without explicit prerequisites the cached rootfs.cpio keeps the old programs.
    """
    text = LINUX_BOOT_MAKEFILE.read_text()
    assert "FROST_STRESS_SRC := $(wildcard" in text
    assert "package/frost-stress/src/*.c" in text
    assert "package/frost-stress/frost-stress.mk" in text
    assert "$(BR2_INITRD): $(FROST_STRESS_SRC)" in text
    assert "frost-stress-rebuild" in text
    # The cold path runs the defconfig; a warm one must not, or it would discard
    # what the build directory already carries (CI appends to that config).
    assert 'if [ ! -f "$(BR2_OUT)/.config" ]' in text
    # A build directory configured for another view of the checkout is reported,
    # not reconfigured: its .config stores that path.
    assert 'elif [ "$(BR2_RECORDED)" != "$(BR2_EXTERNAL)" ]' in text
    assert "BR2_EXTERNAL_FROST_PATH" in text


def test_linux_boot_make_passes_br2_external_to_every_buildroot_call() -> None:
    """Pass BR2_EXTERNAL on every call, independent of the value saved by defconfig."""
    text = LINUX_BOOT_MAKEFILE.read_text()
    calls = [line for line in text.splitlines() if '$(MAKE) -C "$(BR2_SRC)"' in line]
    assert len(calls) == 3, calls  # defconfig, frost-stress-rebuild, the build
    for call in calls:
        assert 'BR2_EXTERNAL="$(BR2_EXTERNAL)"' in call, call


@pytest.mark.parametrize("missing", _load_module(DEBIAN_KERNEL).REQUIRED_KERNEL_CONFIG)
@pytest.mark.parametrize("value", ["m", "n"])
def test_debian_kernel_rejects_missing_builtin_irqchips_and_platform_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str, value: str
) -> None:
    """Even a cache entry with a valid manifest must have each option built in."""
    helper = _load_module(DEBIAN_KERNEL)
    fetched = _offline_download(helper, monkeypatch)
    root = helper.fetch(tmp_path)
    assert len(fetched) == len(helper.PACKAGES)
    config = helper.required_files(root)["config"]
    config.write_text(config.read_text().replace(f"{missing}=y", f"{missing}={value}"))
    helper.write_manifest(root)
    assert helper.manifest_holds(root)
    with pytest.raises(
        RuntimeError, match=f"missing required built-in kernel options: {missing}$"
    ):
        helper.fetch(tmp_path)
    assert len(fetched) == len(helper.PACKAGES)


@pytest.mark.parametrize(
    "option",
    ["CONFIG_SERIAL_8250", "CONFIG_SERIAL_8250_CONSOLE", "CONFIG_SERIAL_OF_PLATFORM"],
)
def test_debian_kernel_requires_ttys0_console(tmp_path: Path, option: str) -> None:
    """The driver, kernel console and device-tree probe must all work at boot."""
    helper = _load_module(DEBIAN_KERNEL)
    config = helper.required_files(tmp_path)["config"]
    config.parent.mkdir(parents=True)
    settings = _synthetic_kernel_config(helper)
    config.write_text(settings.replace(f"{option}=y", f"# {option} is not set"))
    with pytest.raises(
        RuntimeError, match=f"missing required built-in kernel options: {option}$"
    ):
        helper.check_interrupt_config(tmp_path)


def test_debian_kernel_reports_all_missing_options(tmp_path: Path) -> None:
    """Report absent, modular and disabled options together by name."""
    helper = _load_module(DEBIAN_KERNEL)
    config = helper.required_files(tmp_path)["config"]
    config.parent.mkdir(parents=True)
    settings = _synthetic_kernel_config(helper)
    settings = settings.replace("CONFIG_RISCV_ISA_ZICBOM=y\n", "")
    settings = settings.replace("CONFIG_NET_DEVLINK=y", "CONFIG_NET_DEVLINK=m")
    settings = settings.replace(
        "CONFIG_STRICT_DEVMEM=y", "# CONFIG_STRICT_DEVMEM is not set"
    )
    config.write_text(settings)
    with pytest.raises(RuntimeError) as error:
        helper.check_interrupt_config(tmp_path)
    assert str(error.value) == (
        f"{config}: missing required built-in kernel options: "
        "CONFIG_RISCV_ISA_ZICBOM, CONFIG_NET_DEVLINK, CONFIG_STRICT_DEVMEM"
    )


@pytest.mark.parametrize("board", ["x3", "vcu118"])
def test_board_nics_in_boot_tree(tmp_path: Path, board: str) -> None:
    """Only the VCU118 tree advertises the RJ-45 NIC and its separate interrupt."""
    packer = _load_module(SBI_PACKER)
    dts = packer.gen_dts(
        clk_hz=200_000_000, initrd_range=None, bootargs="", model="t", board=board
    )
    packer.compile_dtb(dts, tmp_path, "dtc")
    node = "/soc@0/ethernet@40022000"
    result = subprocess.run(
        ["fdtget", str(tmp_path / "frost.dtb"), node, "interrupts"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == (0 if board == "vcu118" else 1)
    if board == "vcu118":
        assert result.stdout.strip() == "2 4"
    assert dts.count('compatible = "frost,net10g"') == (2 if board == "vcu118" else 1)


@pytest.mark.parametrize(
    "present,configured", [(False, False), (True, False), (True, True)]
)
def test_rj45_dhcp_uses_device_identity(
    tmp_path: Path, present: bool, configured: bool
) -> None:
    """Interface numbering and a configured NFS address do not redirect DHCP."""
    net = tmp_path / "net"
    net.mkdir()
    (net / "eth0").mkdir()
    (net / "renamed").mkdir()
    commands = tmp_path / "commands"
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for name, code in {
        "readlink": 'case "$2" in */renamed/device) echo /devices/40022000.ethernet;; *) echo /devices/40030000.ethernet;; esac'
        if present
        else "echo /devices/40030000.ethernet",
        "ip": f'echo "ip $*" >> "{commands}"\n'
        + ('[ "$1" != -4 ] || echo "inet 192.0.2.2"' if configured else "exit 0"),
        "udhcpc": f'echo "udhcpc $*" >> "{commands}"',
    }.items():
        executable = binaries / name
        executable.write_text("#!/bin/sh\n" + code + "\n")
        executable.chmod(0o755)
    source = (
        REPO_ROOT
        / "linux/buildroot-external/board/frost/rootfs-overlay-mmu/etc/init.d/S45frost-net"
    )
    script = tmp_path / "init"
    script.write_text(source.read_text().replace("/sys/class/net", str(net)))
    subprocess.run(
        ["sh", str(script), "start"],
        check=True,
        env={**os.environ, "PATH": str(binaries) + os.pathsep + os.environ["PATH"]},
    )
    calls = commands.read_text() if commands.exists() else ""
    assert ("udhcpc -i renamed" in calls) == (present and not configured)
    assert "eth0" not in calls


@pytest.mark.parametrize("empty", ["firmware", "payload", "initrd"])
def test_sbi_packer_rejects_empty_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, empty: str
) -> None:
    """A declared memory footprint cannot stand in for file data."""
    packer = _load_module(SBI_PACKER)
    args = ["--out", str(tmp_path), "--payload-footprint", "1"]
    for name in ("firmware", "payload", "initrd"):
        path = tmp_path / name
        path.write_bytes(b"" if name == empty else b"X")
        args.extend([f"--{name}", str(path)])
    # Reject before replacing a staged DTB or invoking a cross compiler.
    monkeypatch.setattr(packer, "compile_dtb", lambda *_: pytest.fail("compiled DTB"))
    with pytest.raises(ValueError, match=rf"{empty}.*nonempty"):
        packer.main(args)


@pytest.mark.parametrize("missing", ["firmware", "payload"])
def test_prebuilt_entry_words(tmp_path: Path, missing: str) -> None:
    """The sparse loader must find both entry words before the handoff DTB."""
    packer = _load_module(SBI_PACKER)
    layout = packer.plan_layout(4)
    shim = packer.build_shim(tmp_path, layout, "riscv64-linux-", "rv64i_zicsr", "lp64")
    (tmp_path / "sw.mem").write_text("@0\n" + "\n".join(packer.to_words(shim)) + "\n")
    path = tmp_path / "sw_ddr.mem"
    limit = 64 << 20
    dtb = packer.compile_dtb(
        packer.gen_dts(
            clk_hz=packer.X3_CLK_HZ,
            initrd_range=None,
            bootargs="",
            model="FROST",
            mem_size=limit,
        ),
        tmp_path,
        "dtc",
    )
    # An entry word may be in the middle of a line. A later word in the
    # same region cannot replace the one the processor jumps to.
    tree = f"@{layout.dtb_offset // 4:x}\n" + "\n".join(packer.to_words(dtb)) + "\n"
    firmware = "@0\n00000013 00000013\n"
    payload = "@7ffff\n00000000 00000013 00000013\n"
    path.write_text(firmware + payload + tree)
    assert packer.read_prebuilt_dtb(path, limit) == dtb
    if missing == "firmware":
        firmware = "@1\n00000013\n"
    else:
        payload = "@7ffff\n00000000\n@80001\n00000013\n"
    path.write_text(firmware + payload + tree)
    with pytest.raises(ValueError, match=f"missing {missing} entry word"):
        packer.read_prebuilt_dtb(path, limit)


@pytest.mark.parametrize("damage", ["first", "middle", "early", "late"])
def test_prebuilt_initrd_coverage(tmp_path: Path, damage: str) -> None:
    """A matching last word alone cannot establish a valid initramfs range."""
    packer = _load_module(SBI_PACKER)
    layout = packer.plan_layout(4)
    shim = packer.build_shim(tmp_path, layout, "riscv64-linux-", "rv64i_zicsr", "lp64")
    (tmp_path / "sw.mem").write_text("@0\n" + "\n".join(packer.to_words(shim)) + "\n")
    path = tmp_path / "sw_ddr.mem"
    base = packer.DDR_BASE + layout.initrd_offset
    limit = 64 << 20

    def stage(shift: int, missing: int | None) -> bytes:
        dts = packer.gen_dts(
            clk_hz=packer.X3_CLK_HZ,
            initrd_range=(base + shift, base + 9),
            bootargs="",
            model="FROST",
            mem_size=limit,
        )
        dtb = packer.compile_dtb(dts, tmp_path, "dtc")
        # Nine bytes occupy three words. Adjacent address records are legal.
        records = ["@0", "00000013", "@80000", "00000013"]
        records.append(f"@{layout.dtb_offset // 4:x}")
        records.extend(packer.to_words(dtb))
        for i, word in enumerate(packer.to_words(b"123456789")):
            if i != missing:
                records.extend([f"@{layout.initrd_offset // 4 + i:x}", word])
        path.write_text("\n".join(records) + "\n")
        return dtb

    expected = stage(0, None)
    assert packer.read_prebuilt_dtb(path, limit) == expected
    stage(
        {"early": -4, "late": 4}.get(damage, 0), {"first": 0, "middle": 1}.get(damage)
    )
    with pytest.raises(ValueError, match="initrd"):
        packer.read_prebuilt_dtb(path, limit)


def test_sbi_packer_accepts_supplied_dtb_and_checks_initrd_range(
    tmp_path: Path,
) -> None:
    """--dtb packs a supplied compiled DTB verbatim and checks its header and initrd range."""
    packer = _load_module(SBI_PACKER)
    image = _linux_image(packer, image_size=0x400000, length=0x1000)
    firmware = bytes(range(256)) * 16
    initrd = bytes(range(251)) * 17
    for name, content in {
        "fw_jump.bin": firmware,
        "Image": image,
        "rootfs.cpio": initrd,
    }.items():
        (tmp_path / name).write_bytes(content)

    # First generate a stock DTB for the exact same payload and initrd.
    stock = tmp_path / "stock"
    common = [
        "--firmware",
        str(tmp_path / "fw_jump.bin"),
        "--payload",
        str(tmp_path / "Image"),
        "--initrd",
        str(tmp_path / "rootfs.cpio"),
    ]
    assert packer.main([*common, "--out", str(stock)]) == 0
    stock_dtb = stock / "frost.dtb"
    assert packer.fdt_chosen_initrd_range(stock_dtb.read_bytes()) is not None

    # Packing with --dtb preserves the exact bytes of the supplied DTB.
    supplied = tmp_path / "custom.dtb"
    supplied.write_bytes(stock_dtb.read_bytes())
    repacked = tmp_path / "repacked"
    assert packer.main([*common, "--dtb", str(supplied), "--out", str(repacked)]) == 0
    assert (repacked / "frost.dtb").read_bytes() == supplied.read_bytes()
    assert (repacked / "sw_ddr.mem").read_bytes() == (stock / "sw_ddr.mem").read_bytes()
    assert (repacked / "sw_ddr.txt").read_bytes() == (stock / "sw_ddr.txt").read_bytes()

    for path in (stock / "sw_ddr.mem", stock / "sw_ddr.txt"):
        packer.check_prebuilt_memory(path, supplied.read_bytes(), 64 << 20)
    extra = tmp_path / "oversize.mem"
    extra.write_text("@01000000\n00000001\n")
    with pytest.raises(ValueError, match="exceeds the DTB memory bank"):
        packer.check_prebuilt_memory(extra, supplied.read_bytes(), 64 << 20)
    extra.write_text("@00000000\n00000001\n")
    with pytest.raises(ValueError, match="initrd end"):
        packer.check_prebuilt_memory(extra, supplied.read_bytes(), 64 << 20)

    # Reject a DTB whose initrd range disagrees with the packed initrd.
    other_initrd = tmp_path / "other.cpio"
    other_initrd.write_bytes(initrd + b"\x00" * 64)
    with pytest.raises(ValueError, match="linux,initrd range"):
        packer.main(
            [
                "--firmware",
                str(tmp_path / "fw_jump.bin"),
                "--payload",
                str(tmp_path / "Image"),
                "--initrd",
                str(other_initrd),
                "--dtb",
                str(supplied),
                "--out",
                str(tmp_path / "mismatch"),
            ]
        )

    with pytest.raises(ValueError, match="outside DDR"):
        packer.main(
            [
                *common,
                "--mem-size",
                str(32 << 20),
                "--dtb",
                str(supplied),
                "--out",
                str(repacked),
            ]
        )
    with pytest.raises(ValueError, match="linux,initrd range"):
        packer.load_dtb(supplied, None)
    with pytest.raises(ValueError, match="firmware footprint"):
        packer.main(
            [*common, "--firmware-footprint", "0x200001", "--out", str(repacked)]
        )
    with pytest.raises(ValueError, match="payload footprint"):
        packer.main([*common, "--payload-footprint", "0x10", "--out", str(repacked)])

    # Reject a corrupt or truncated DTB.
    bad_dtb = tmp_path / "bad.dtb"
    bad_dtb.write_bytes(b"\x00" * 64)
    with pytest.raises(ValueError, match="invalid DTB magic"):
        packer.load_dtb(bad_dtb, None)
    short_dtb = tmp_path / "short.dtb"
    short_dtb.write_bytes(supplied.read_bytes()[:-4])
    with pytest.raises(ValueError, match="totalsize"):
        packer.load_dtb(short_dtb, None)


def test_crypto_selftest_keys_driver_sets_to_kernel_release() -> None:
    """Crypto self-test checks require arch/riscv/crypto on 6.12 and lib/crypto on 7.3."""
    mod = _load_module(CRYPTO_SELFTEST)

    spec_612 = mod.crypto_spec_for_release("6.12.113+deb13-riscv64")
    spec_734 = mod.crypto_spec_for_release("7.3.4+deb13-riscv64")
    assert spec_612.layout == "arch/riscv/crypto"
    assert spec_734.layout == "lib/crypto"
    assert spec_734.tcrypt_modes == (35,)

    def _make_proc_crypto(
        drivers: tuple[str, ...],
        overrides: dict[str, str] | None = None,
        extra: str = "",
    ) -> str:
        ov = overrides or {}
        stanzas = [
            f"name         : alg\ndriver       : {drv}\nselftest     : {ov.get(drv, 'passed')}"
            for drv in drivers
        ]
        if extra:
            stanzas.append(extra.strip())
        return "\n\n".join(stanzas) + "\n"

    pc_612 = _make_proc_crypto(mod.CRYPTO_DRIVERS_ARCH_RISCV)
    # Real 7.3.4 /proc/crypto has a duplicate dh-generic stanza with selftest: unknown.
    pc_734 = _make_proc_crypto(
        mod.CRYPTO_DRIVERS_LIB_CRYPTO,
        extra="name : dh\ndriver : dh-generic\nselftest : unknown",
    )

    res_612 = mod.verify_crypto_selftests("6.12.113+deb13-riscv64", pc_612)
    assert res_612["layout"] == "arch/riscv/crypto"
    assert res_612["passed"] == len(mod.CRYPTO_DRIVERS_ARCH_RISCV)

    res_734 = mod.verify_crypto_selftests("7.3.4+deb13-riscv64", pc_734)
    assert res_734["layout"] == "lib/crypto"
    assert res_734["passed"] == len(mod.CRYPTO_DRIVERS_LIB_CRYPTO)

    # Cross-kernel mismatches must fail rather than accepting either set.
    with pytest.raises(ValueError, match="missing arch/riscv/crypto"):
        mod.verify_crypto_selftests("6.12.113+deb13-riscv64", pc_734)
    with pytest.raises(ValueError, match="missing lib/crypto"):
        mod.verify_crypto_selftests("7.3.4+deb13-riscv64", pc_612)

    # Any required driver that fails or has not finished testing must fail.
    bad_req = _make_proc_crypto(
        mod.CRYPTO_DRIVERS_LIB_CRYPTO,
        overrides={"gcm_base(ctr-aes-lib,ghash-lib)": "failed"},
    )
    with pytest.raises(ValueError, match="failed selftest"):
        mod.verify_crypto_selftests("7.3.4+deb13-riscv64", bad_req)

    # Any global failed or testing stanza must fail.
    bad_global = _make_proc_crypto(
        mod.CRYPTO_DRIVERS_LIB_CRYPTO,
        extra="name : sha3-256\ndriver : sha3-256-lib\nselftest : testing",
    )
    with pytest.raises(ValueError, match="non-passed self-tests"):
        mod.verify_crypto_selftests("7.3.4+deb13-riscv64", bad_global)

    # Kernel dmesg self-test failure must fail.
    with pytest.raises(ValueError, match="dmesg reported"):
        mod.verify_crypto_selftests(
            "7.3.4+deb13-riscv64",
            pc_734,
            dmesg="[  1.23] alg: aead: gcm_base(ctr-aes-lib,ghash-lib) self-test failed",
        )

    # Malformed and intermediate kernel releases must fail closed.
    for bad_rel in ("", "riscv64", "7", "6.19.0", "7.0.0"):
        with pytest.raises(ValueError):
            mod.crypto_spec_for_release(bad_rel)

    # Guest load script covers both kernel layouts.
    script = mod.guest_load_script()
    assert "aes-riscv64" in script
    assert "crc32-cryptoapi" in script
    assert "tcrypt mode=35" in script


QEMU_BOOTS = ("default-256M", "fw_jump.bin-256M", "fw_jump.bin-3G")
SIGPROBE_V4 = b"FROST_SIGPROBE v4 case-4: ok"
SIGPROBE_V5 = b"FROST_SIGPROBE v5 case-5: ok"
SIGPROBE_DONE = b"FROST_SIGPROBE: done"


@pytest.fixture(scope="module")
def qemu_boot_script() -> str:
    """Extract the container's shell body, keeping all three workflow calls."""
    steps = yaml.safe_load(CI_WORKFLOW.read_text())["jobs"]["linux-boot-qemu-mmu"][
        "steps"
    ]
    (run,) = (step["run"] for step in steps if "Boot through userspace" in step["name"])
    return (
        run.split("bash -c '", 1)[1].removesuffix("'\n").replace("/tmp/qemu-", "qemu-")
    )


def _qemu_ci_transcript(boot: str, ending: bytes) -> bytes:
    node = (
        b"0x13fff33c0-0x13fff5dff" if boot.endswith("-3G") else b"0x8fff33c0-0x8fff5dff"
    )
    return ending.join(
        (
            b"[    0.000000] NODE_DATA(0) allocated [mem " + node + b"]",
            b"FROST_NET10G_MODULE_PASS 7.3.4+deb13-riscv64",
            b"FROST_MEMERR_MODULE_PASS 7.3.4+deb13-riscv64",
            b"FROST_SIGPROBE: starting",
            *(b"FROST_SIGPROBE v%d case-%d: ok" % (v, v) for v in range(11)),
            SIGPROBE_DONE,
            b"FROST_USERSPACE_STRESS: starting",
            b"FROST_USERSPACE_STRESS_PASS",
            b"FROST_SUPM_PROBE_SUMMARY id=boot passed=4 failed=0 verdict=PASS",
            b"FROST_SUPM_PROBE_PASS",
            b"\rbuildroot login: ",
        )
    )


def _run_qemu_ci(
    tmp_path: Path,
    script: str,
    *,
    changed_boot: str = "",
    edit: tuple[bytes, bytes] = (b"", b""),
    status: int = 0,
    ending: bytes = b"\r\n",
) -> subprocess.CompletedProcess[str]:
    (tmp_path / "tests").symlink_to(REPO_ROOT / "tests", target_is_directory=True)
    qemu = tmp_path / "qemu-system-riscv64"
    qemu.write_text(
        r"""#!/bin/bash
set -eu
while [ "$#" -gt 0 ]; do
    case "$1" in
        -bios) bios="$2"; shift ;;
        -m) memory="$2"; shift ;;
    esac
    shift
done
boot="${bios##*/}-$memory"
printf '%s\n' "$boot" >> boots
cat "$boot.console"
exit "$(cat "$boot.status")"
"""
    )
    qemu.chmod(0o755)
    for boot in QEMU_BOOTS:
        transcript = _qemu_ci_transcript(boot, ending)
        if boot == changed_boot:
            before, after = edit
            assert before in transcript
            transcript = transcript.replace(before, after, 1)
        (tmp_path / f"{boot}.console").write_bytes(transcript)
        (tmp_path / f"{boot}.status").write_text(
            str(status if boot == changed_boot else 124)
        )
    return subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b"\r\r\n"])
def test_qemu_ci_accepts_complete_boots(
    tmp_path: Path, qemu_boot_script: str, ending: bytes
) -> None:
    """All firmware and memory combinations accept ordered, complete output."""
    result = _run_qemu_ci(tmp_path, qemu_boot_script, ending=ending)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "boots").read_text().splitlines() == list(QEMU_BOOTS)


@pytest.mark.parametrize("boot", QEMU_BOOTS)
@pytest.mark.parametrize(
    "edit",
    [
        pytest.param(
            (SIGPROBE_V4, SIGPROBE_V4 + b"\r\n" + SIGPROBE_V4), id="duplicate"
        ),
        pytest.param(
            (SIGPROBE_V4, SIGPROBE_V4.replace(b"ok", b"exit 21")), id="child-exit"
        ),
        pytest.param(
            (SIGPROBE_V4, SIGPROBE_V4.replace(b"ok", b"signal 11")), id="signal"
        ),
        pytest.param(
            (SIGPROBE_V4, SIGPROBE_V4.replace(b"ok", b"fork failed")), id="fork"
        ),
        pytest.param(
            (SIGPROBE_V4, SIGPROBE_V4.replace(b"ok", b"waitpid failed")), id="wait"
        ),
        pytest.param((SIGPROBE_V4, b""), id="missing"),
        pytest.param((SIGPROBE_V4, SIGPROBE_V4[:-1]), id="truncated"),
        pytest.param((SIGPROBE_V4, SIGPROBE_V4.replace(b"ok", b"OK")), id="uppercase"),
        pytest.param((SIGPROBE_V4, b"diagnostic: " + SIGPROBE_V4), id="diagnostic"),
        pytest.param(
            (SIGPROBE_V4 + b"\r\n" + SIGPROBE_V5, SIGPROBE_V5 + b"\r\n" + SIGPROBE_V4),
            id="out-of-order",
        ),
        pytest.param((SIGPROBE_DONE, b""), id="missing-completion"),
        pytest.param((SIGPROBE_DONE, SIGPROBE_DONE[:-2]), id="truncated-completion"),
        pytest.param(
            (SIGPROBE_DONE, SIGPROBE_DONE + b"\r\n" + SIGPROBE_DONE),
            id="duplicate-completion",
        ),
        pytest.param(
            (b"buildroot login: ", b"buildroot login: \r\n" + SIGPROBE_V4 + b"\r\n"),
            id="duplicate-after-login",
        ),
    ],
)
def test_qemu_ci_requires_signal_verdicts(
    tmp_path: Path, qemu_boot_script: str, boot: str, edit: tuple[bytes, bytes]
) -> None:
    """A login and clean exit cannot cover incomplete or contradictory results."""
    result = _run_qemu_ci(tmp_path, qemu_boot_script, changed_boot=boot, edit=edit)
    assert result.returncode != 0, result.stdout + result.stderr
    assert (tmp_path / "boots").read_text().splitlines() == list(
        QEMU_BOOTS[: QEMU_BOOTS.index(boot) + 1]
    )


@pytest.mark.parametrize(
    "status,extra,success",
    [
        (0, b"", True),
        (124, b"", True),
        (139, b"", False),
        (137, b"", False),
        (124, b"FROST_NET10G_MODULE_FAIL", False),
        (0, b"FROST_SUPM_PROBE_FAIL", False),
        (124, b"Kernel panic - not syncing", False),
    ],
)
def test_qemu_ci_rejects_crashes_after_login(
    tmp_path: Path, qemu_boot_script: str, status: int, extra: bytes, success: bool
) -> None:
    """Exit status and late failure diagnostics still count after login."""
    prompt = b"buildroot login: "
    result = _run_qemu_ci(
        tmp_path,
        qemu_boot_script,
        changed_boot=QEMU_BOOTS[0],
        edit=(prompt, prompt + b"\r\n" + extra) if extra else (prompt, prompt),
        status=status,
    )
    assert (result.returncode == 0) == success, result.stdout + result.stderr


@pytest.mark.parametrize(
    "edit",
    [
        (b"FROST_NET10G_MODULE_PASS", b"expected FROST_NET10G_MODULE_PASS"),
        (b"FROST_MEMERR_MODULE_PASS", b"FROST_MEMERR_MODULE_PASS_EXTRA"),
        (b"FROST_USERSPACE_STRESS_PASS", b"missing FROST_USERSPACE_STRESS_PASS"),
        (b"FROST_SUPM_PROBE_PASS", b"FROST_SUPM_PROBE_PASSED"),
        (b"buildroot login:", b"getty waiting"),
        (b"0x13fff", b"0x3fff"),
    ],
)
def test_qemu_ci_requires_every_boot_marker(
    tmp_path: Path, qemu_boot_script: str, edit: tuple[bytes, bytes]
) -> None:
    """Require each real boot marker and high-memory evidence in the 3 GiB log."""
    result = _run_qemu_ci(
        tmp_path, qemu_boot_script, changed_boot=QEMU_BOOTS[2], edit=edit
    )
    assert result.returncode != 0, result.stdout + result.stderr


# What the default userspace installs: the overlay's files and every package
# install destination. A file in neither list fails the guard below until it is
# added here on purpose.
DEFAULT_OVERLAY = "board/frost/rootfs-overlay-mmu"
DEFAULT_OVERLAY_FILES = {
    "etc/default/dropbear",
    "etc/init.d/S01seedrng",
    "etc/init.d/S45frost-net",
    "etc/inittab",
}
DEFAULT_PACKAGE_FILES = {
    "usr/bin/frost_isa_probe",
    "usr/bin/frost_nettest",
    "usr/bin/frost_sigprobe",
    "usr/bin/frost_stress",
    "usr/bin/frost_supm_probe",
}


def _check_no_rva23_in_default_images(external: Path, scripts: list[Path]) -> None:
    """Refuse a suite artifact, or an unlisted file, in what a default image installs."""
    suite = _load_script(
        "rva23_linux",
        REPO_ROOT / "tests" / "rva23_linux.py",
        REPO_ROOT / "verif",
        REPO_ROOT,
    )
    artifacts = suite.GUEST_ARTIFACTS
    words = re.compile(
        rb"(?<![\w-])(?:%s)(?![\w-])"
        % b"|".join(re.escape(name.encode()) for name in artifacts)
    )
    # Only install commands, overlays and image scripts put files in a root.
    sources = external / "package" / "frost-stress" / "src"
    inputs = sorted(
        path
        for path in external.rglob("*")
        if (path.is_symlink() or path.is_file())
        and path.suffix not in (".md", ".pyc")
        and not path.is_relative_to(sources)
    )
    for path in [*inputs, *scripts]:
        posix = path.as_posix()
        assert "rva23" not in path.name, path
        for name in artifacts:
            # The file itself, or an intermediate such as "<name>.payload.o".
            assert not path.name.startswith(name + "."), path
            assert posix != name and not posix.endswith("/" + name), path
        data = (
            os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
        )
        assert b"rva23" not in data, path
        found = words.search(data)
        assert not found, (path, found)

    overlay = external / DEFAULT_OVERLAY
    installed = {
        path.relative_to(overlay).as_posix()
        for path in overlay.rglob("*")
        if path.is_symlink() or not path.is_dir()
    }
    assert installed == DEFAULT_OVERLAY_FILES, installed ^ DEFAULT_OVERLAY_FILES
    packaged = {
        destination
        for makefile in external.glob("package/*/*.mk")
        for destination in re.findall(r"\$\(TARGET_DIR\)/(\S+)", makefile.read_text())
    }
    assert packaged == DEFAULT_PACKAGE_FILES, packaged ^ DEFAULT_PACKAGE_FILES
    config = (external / "configs" / "frost_rv64_defconfig").read_text()
    assert re.findall(r'^BR2_ROOTFS_OVERLAY="([^"]*)"$', config, re.M) == [
        "$(BR2_EXTERNAL_FROST_PATH)/" + DEFAULT_OVERLAY
    ], "another overlay needs its files listed here"
    hooks = "POST_BUILD_SCRIPT|POST_FAKEROOT_SCRIPT|SKELETON_CUSTOM"
    assert not re.search(rf"^BR2_ROOTFS_(?:{hooks})", config, re.M), (
        "a script or skeleton can install unlisted files"
    )


def test_default_images_leave_out_the_rva23_suites() -> None:
    """The RVA23 launcher and payloads are built on request, never packaged."""
    external = REPO_ROOT / "linux" / "buildroot-external"
    assert POST_IMAGE.is_relative_to(external) and POST_IMAGE.is_file()
    _check_no_rva23_in_default_images(external, [DEBIAN_KERNEL, LINUX_BOOT_MAKEFILE])


@pytest.mark.parametrize(
    "placed",
    [
        f"{DEFAULT_OVERLAY}/usr/lib/libstatefixture.so",
        f"{DEFAULT_OVERLAY}/usr/bin/gcc-O2-pie",
        f"{DEFAULT_OVERLAY}/usr/bin/gcc-O2-static",
        f"{DEFAULT_OVERLAY}/usr/bin/clang-O3-static.payload.o",
        f"{DEFAULT_OVERLAY}/usr/bin/frost_rva23_launch",
        f"{DEFAULT_OVERLAY}/opt/negative/missing",
        # A renamed artifact has no telling name, but the overlay is listed.
        f"{DEFAULT_OVERLAY}/usr/lib/libstate.so",
    ],
)
def test_default_image_guard_rejects_overlay_files(tmp_path: Path, placed: str) -> None:
    """A suite artifact dropped into a copy of the default overlay is caught."""
    external = tmp_path / "external"
    shutil.copytree(
        REPO_ROOT / "linux" / "buildroot-external",
        external,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    _check_no_rva23_in_default_images(external, [])
    target = external / placed
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\x7fELF")
    with pytest.raises(AssertionError, match=re.escape(target.name)):
        _check_no_rva23_in_default_images(external, [])


@pytest.mark.parametrize(
    "command",
    [
        "$(INSTALL) -D $(@D)/libstatefixture.so $(TARGET_DIR)/usr/lib/libstate.so",
        "cp $(@D)/clang-O2-pie $(TARGET_DIR)/usr/bin/check",
        "$(INSTALL) -D $(@D)/other $(TARGET_DIR)/usr/bin/frost_other",
    ],
)
def test_default_image_guard_rejects_install_commands(
    tmp_path: Path, command: str
) -> None:
    """A package that installs a suite artifact, or an unlisted file, is caught."""
    external = tmp_path / "external"
    shutil.copytree(
        REPO_ROOT / "linux" / "buildroot-external",
        external,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    package = external / "package" / "extra"
    package.mkdir()
    (package / "extra.mk").write_text(
        f"define EXTRA_INSTALL_TARGET_CMDS\n\t{command}\nendef\n"
    )
    with pytest.raises(AssertionError):
        _check_no_rva23_in_default_images(external, [])


@pytest.mark.parametrize(
    "setting",
    [
        'BR2_ROOTFS_POST_BUILD_SCRIPT="/elsewhere/install.sh"',
        'BR2_ROOTFS_POST_FAKEROOT_SCRIPT="/elsewhere/install.sh"',
        "BR2_ROOTFS_SKELETON_CUSTOM=y",
        'BR2_ROOTFS_OVERLAY="/elsewhere/overlay"',
    ],
)
def test_default_image_guard_rejects_other_install_routes(
    tmp_path: Path, setting: str
) -> None:
    """Another hook, skeleton or overlay could install files nothing lists."""
    external = tmp_path / "external"
    shutil.copytree(
        REPO_ROOT / "linux" / "buildroot-external",
        external,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    defconfig = external / "configs" / "frost_rv64_defconfig"
    defconfig.write_text(defconfig.read_text() + setting + "\n")
    with pytest.raises(AssertionError, match="unlisted files|listed here"):
        _check_no_rva23_in_default_images(external, [])


FROST_STRESS_SRC = (
    REPO_ROOT
    / "linux"
    / "buildroot-external"
    / "package"
    / "frost-stress"
    / "src"
    / "frost_stress.c"
)
RV64_BUILDROOT_CFLAGS = (
    "-O2",
    "-march=rv64imafd_zicsr_zifencei",
    "-mabi=lp64d",
    "-fstack-protector-strong",
    "-fPIE",
    "-pie",
    "-D_FORTIFY_SOURCE=1",
    "-D_LARGEFILE_SOURCE",
    "-D_LARGEFILE64_SOURCE",
    "-D_FILE_OFFSET_BITS=64",
    "-Wl,-z,relro,-z,now",
)


def test_frost_stress_counter_observer_builds_for_rv64_pie(tmp_path: Path) -> None:
    """Stripped RV64 PIE frost_stress exposes one unambiguous STATUS site."""
    gcc = shutil.which("riscv64-linux-gcc")
    strip = shutil.which("riscv64-linux-strip")
    objdump = shutil.which("riscv64-linux-objdump")
    if not (gcc and strip and objdump):
        pytest.skip("riscv64-linux toolchain not available")
    exe = tmp_path / "frost_stress"
    subprocess.run(
        [gcc, *RV64_BUILDROOT_CFLAGS, "-o", str(exe), str(FROST_STRESS_SRC)],
        check=True,
        timeout=30,
    )
    subprocess.run([strip, str(exe)], check=True, timeout=30)
    stress_test = _load_script(
        "test_linux_stress_helper",
        REPO_ROOT / "tests" / "test_linux_stress.py",
        REPO_ROOT,
    )
    user_insns = stress_test._observer(tmp_path, binary=exe)
    assert user_insns > 800_000
    assert (tmp_path / "observe.so").is_file()


def _compile_host_frost_stress(
    tmp_path: Path,
    *,
    shm_path: Path,
    mutate: Any = None,
    name: str = "frost_stress_host",
    extra_cflags: tuple[str, ...] = (),
) -> Path:
    """Compile frost_stress.c natively on the host with a portable rdtime stub."""
    src = FROST_STRESS_SRC.read_text()
    src = src.replace(
        '#define SHM_PATH "/frost_stress.shm"', f'#define SHM_PATH "{shm_path}"'
    )
    src = re.sub(
        r"static uint64_t read_time64\(void\)\s*\{[^}]*\}",
        (
            "static uint64_t read_time64(void)\n"
            "{\n"
            "    struct timespec ts = {0, 0};\n"
            "    clock_gettime(CLOCK_MONOTONIC, &ts);\n"
            "    return (uint64_t) ts.tv_sec * 1000000000ULL + (uint64_t) ts.tv_nsec;\n"
            "}"
        ),
        src,
        count=1,
    )
    if mutate is not None:
        src = mutate(src)
    c_path = tmp_path / f"{name}.c"
    bin_path = tmp_path / name
    c_path.write_text(src)
    result = subprocess.run(
        [
            "cc",
            "-O2",
            "-Wall",
            "-Werror",
            *extra_cflags,
            "-o",
            str(bin_path),
            str(c_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return bin_path


@pytest.mark.parametrize("stage", ["futex", "atomics"])
def test_frost_stress_fails_promptly_when_peer_exits_early(
    tmp_path: Path, stage: str
) -> None:
    """If the stress peer exits before updating shared state, parent must not hang."""
    shm_path = tmp_path / f"stress_{stage}.shm"

    def inject_peer_exit(src: str) -> str:
        if stage == "futex":
            target = "    struct shared *sh = map_shared(0);"
            assert target in src
            return src.replace(target, "    return 97;\n" + target, 1)
        target = "    __atomic_store_n(&sh->child_done, 1, __ATOMIC_RELEASE);"
        assert target in src
        return src.replace(target, "    return 98;\n" + target, 1)

    binary = _compile_host_frost_stress(
        tmp_path, shm_path=shm_path, mutate=inject_peer_exit, name=f"stress_{stage}"
    )
    result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=5)
    assert result.returncode == 1
    assert "verdict=FAIL(peer-exit)" in result.stdout
    assert "FROST_USERSPACE_STRESS_FAIL" in result.stdout
    assert not shm_path.exists()


@pytest.mark.parametrize("when", ["before_publish", "after_publish"])
def test_frost_stress_times_out_when_peer_stops_before_or_after_publication(
    tmp_path: Path, when: str
) -> None:
    """A live stopped peer must time out both before and after setting child_done."""
    shm_path = tmp_path / f"stress_stop_{when}.shm"

    def inject_stop(src: str) -> str:
        if when == "before_publish":
            target = "    __atomic_store_n(&sh->child_done, 1, __ATOMIC_RELEASE);"
            assert target in src
            return src.replace(target, "    raise(SIGSTOP);\n" + target, 1)
        target = (
            "    if (futex(&sh->child_done, FUTEX_WAKE_OP, 1) < 0)\n        return 100;"
        )
        assert target in src
        return src.replace(target, target + "\n    raise(SIGSTOP);", 1)

    binary = _compile_host_frost_stress(
        tmp_path,
        shm_path=shm_path,
        mutate=inject_stop,
        name=f"stress_stop_{when}",
        extra_cflags=("-DPEER_WAIT_TIMEOUT_S=1",),
    )
    result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=5)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "verdict=FAIL(peer-timeout)" in result.stdout
    assert "FROST_USERSPACE_STRESS_FAIL" in result.stdout
    assert not shm_path.exists()


def test_frost_stress_peer_wait_expiry_recheck_and_clock_error(tmp_path: Path) -> None:
    """Recheck shared word at deadline expiry and report clock_gettime failures."""
    shm_ok = tmp_path / "stress_recheck.shm"

    def inject_pause_past_deadline(src: str) -> str:
        # Advance the clock past limit once on the first wait_peer_word poll
        # after giving the peer a brief slice to clear the word.
        target = "        uint64_t now_ns = 0;"
        assert target in src
        hook = (
            "        static int jumped = 0;\n"
            "        if (!jumped) {\n"
            "            jumped = 1;\n"
            "            for (int k = 0;\n"
            "                 k < 200 && __atomic_load_n(addr, __ATOMIC_ACQUIRE) == blocked_val;\n"
            "                 k++) {\n"
            "                struct timespec nap = {0, 5000000};\n"
            "                nanosleep(&nap, NULL);\n"
            "            }\n"
            "            start_ns = 1;\n"
            "        }\n" + target
        )
        return src.replace(target, hook, 1)

    recheck_bin = _compile_host_frost_stress(
        tmp_path,
        shm_path=shm_ok,
        mutate=inject_pause_past_deadline,
        name="stress_recheck",
        extra_cflags=("-DPEER_WAIT_TIMEOUT_S=1",),
    )
    recheck_res = subprocess.run(
        [str(recheck_bin)], capture_output=True, text=True, timeout=10
    )
    assert recheck_res.returncode == 0, recheck_res.stdout + recheck_res.stderr
    assert "FROST_USERSPACE_STRESS_PASS" in recheck_res.stdout
    assert not shm_ok.exists()

    shm_clk = tmp_path / "stress_clock.shm"

    def inject_clock_failure(src: str) -> str:
        target = "    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0)"
        assert target in src
        return src.replace(
            target, "    if (1 || clock_gettime(CLOCK_MONOTONIC, &ts) != 0)", 1
        )

    clock_bin = _compile_host_frost_stress(
        tmp_path,
        shm_path=shm_clk,
        mutate=inject_clock_failure,
        name="stress_clock_fail",
    )
    clock_res = subprocess.run(
        [str(clock_bin)], capture_output=True, text=True, timeout=5
    )
    assert clock_res.returncode == 1, clock_res.stdout + clock_res.stderr
    assert "verdict=FAIL(peer-clock)" in clock_res.stdout
    assert not shm_clk.exists()


def test_frost_stress_rejects_corrupt_peer_word(tmp_path: Path) -> None:
    """A corrupt shared-word value (e.g. 2 on the final turn) fails with peer-word."""
    shm_path = tmp_path / "stress_corrupt_word.shm"

    def corrupt_final_turn(src: str) -> str:
        target = "__atomic_store_n(&sh->futex_word, 0, __ATOMIC_RELEASE);"
        assert target in src
        return src.replace(
            target,
            "__atomic_store_n(&sh->futex_word, r == FUTEX_ROUNDS - 1 ? 2u : 0u, __ATOMIC_RELEASE);",
            1,
        )

    binary = _compile_host_frost_stress(
        tmp_path,
        shm_path=shm_path,
        mutate=corrupt_final_turn,
        name="stress_corrupt_word",
    )
    res = subprocess.run([str(binary)], capture_output=True, text=True, timeout=10)
    assert res.returncode == 1, res.stdout + res.stderr
    assert "verdict=FAIL(peer-word)" in res.stdout
    assert "FROST_USERSPACE_STRESS_FAIL" in res.stdout
    assert not shm_path.exists()


def test_frost_stress_child_times_out_when_parent_withholds_turn_or_go(
    tmp_path: Path,
) -> None:
    """--stress-child returns 98 on lost turn, 99 on withheld go, 0 when released."""
    import mmap
    import struct

    shm_path = tmp_path / "stress_child_timeout.shm"

    def two_rounds(src: str) -> str:
        target = "#define FUTEX_ROUNDS 64"
        assert target in src
        return src.replace(target, "#define FUTEX_ROUNDS 2", 1)

    binary = _compile_host_frost_stress(
        tmp_path,
        shm_path=shm_path,
        mutate=two_rounds,
        name="stress_child_timeout",
        extra_cflags=("-DPEER_WAIT_TIMEOUT_S=1",),
    )

    # 1. Withheld futex turn -> child exits 98.
    shm_path.write_bytes(b"\x00" * 4096)
    res_turn = subprocess.run(
        [str(binary), "--stress-child", "0"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert res_turn.returncode == 98

    # 2. Completed futex turns, withheld go -> child exits 99; released go -> exit 0.
    for release_go, want_rc in ((False, 99), (True, 0)):
        shm_path.write_bytes(b"\x00" * 4096)
        with shm_path.open("r+b") as handle:
            mm = mmap.mmap(handle.fileno(), 4096)
            proc = subprocess.Popen(
                [str(binary), "--stress-child", "0"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                for _ in range(2):
                    struct.pack_into("<I", mm, 0, 1)
                    deadline = time.monotonic() + 3.0
                    while struct.unpack_from("<I", mm, 0)[0] != 0:
                        assert proc.poll() is None, (
                            f"child exited early: {proc.returncode}"
                        )
                        assert time.monotonic() < deadline
                        time.sleep(0.01)
                if release_go:
                    struct.pack_into("<I", mm, 16, 1)
                proc.wait(timeout=5)
                assert proc.returncode == want_rc
                if release_go:
                    assert struct.unpack_from("<I", mm, 8)[0] == 20000
                    assert struct.unpack_from("<I", mm, 12)[0] == 1
                else:
                    assert struct.unpack_from("<I", mm, 8)[0] == 0
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                mm.close()


def test_frost_stress_unlinks_shm_on_ftruncate_failure(
    tmp_path: Path,
) -> None:
    """A failed ftruncate leaves no zero-byte shm file."""
    import resource
    import signal as sigmod

    shm_fsize = tmp_path / "stress_fsize.shm"
    binary_fsize = _compile_host_frost_stress(
        tmp_path, shm_path=shm_fsize, name="stress_fsize"
    )

    def set_zero_fsize() -> None:
        sigmod.signal(sigmod.SIGXFSZ, sigmod.SIG_IGN)
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))

    res_fsize = subprocess.run(
        [str(binary_fsize)],
        preexec_fn=set_zero_fsize,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_fsize.returncode == 1, res_fsize.stdout + res_fsize.stderr
    assert "verdict=FAIL(mmap-shared)" in res_fsize.stdout
    assert not shm_fsize.exists()


@pytest.mark.parametrize("op", ["wait", "wake"])
def test_frost_stress_reports_permanent_futex_error(tmp_path: Path, op: str) -> None:
    """A failed wake must not pass via timed waits."""
    shm_enosys = tmp_path / "stress_enosys.shm"

    def inject_futex_enosys(src: str) -> str:
        if op == "wait":
            # Force the parent to wait even if the child runs first.
            start = "    struct shared *sh = map_shared(0);"
            assert start in src
            src = src.replace(start, "    raise(SIGSTOP);\n" + start, 1)
            target = "return syscall(SYS_futex, addr, FUTEX_WAIT_OP, val, ts, NULL, 0);"
        else:
            target = "return syscall(SYS_futex, addr, op, val, NULL, NULL, 0);"
        assert target in src
        return src.replace(target, "errno = ENOSYS; return -1;", 1)

    binary_enosys = _compile_host_frost_stress(
        tmp_path,
        shm_path=shm_enosys,
        mutate=inject_futex_enosys,
        name="stress_enosys",
        extra_cflags=("-DPEER_WAIT_TIMEOUT_S=1",),
    )
    res_enosys = subprocess.run(
        [str(binary_enosys)], capture_output=True, text=True, timeout=10
    )
    assert res_enosys.returncode == 1, res_enosys.stdout + res_enosys.stderr
    assert "verdict=FAIL(peer-futex)" in res_enosys.stdout
    assert not shm_enosys.exists()


def test_frost_stress_runs_via_bare_path_name(tmp_path: Path) -> None:
    """Running frost_stress by bare name on PATH from / must re-exec itself."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shm_path = tmp_path / "stress_bare.shm"
    _compile_host_frost_stress(bin_dir, shm_path=shm_path, name="frost_stress")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
    }
    result = subprocess.run(
        ["frost_stress"],
        cwd="/",
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "FROST_USERSPACE_STRESS_PASS" in result.stdout
    assert not shm_path.exists()


def test_frost_stress_survives_rename_after_starting(tmp_path: Path) -> None:
    """Using /proc/self/exe directly keeps re-exec working if binary is renamed."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shm_path = tmp_path / "stress_rename.shm"
    exe = _compile_host_frost_stress(bin_dir, shm_path=shm_path, name="frost_stress")
    moved = bin_dir / "frost_stress.moved"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
    }
    proc = subprocess.Popen(
        ["frost_stress"],
        cwd="/",
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    try:
        assert proc.stdout is not None
        assert select.select([proc.stdout], [], [], 15)[0]
        first_line = os.read(
            proc.stdout.fileno(), len(b"FROST_USERSPACE_STRESS: starting\n")
        ).decode()
        assert "FROST_USERSPACE_STRESS: starting" in first_line
        exe.rename(moved)
        rest_out, err = proc.communicate(timeout=15)
        assert proc.returncode == 0, first_line + rest_out + err
        assert "FROST_USERSPACE_STRESS_PASS" in rest_out
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
    assert not shm_path.exists()


@pytest.mark.parametrize(
    ("child_exit", "expect_pass"),
    [(7, True), (0, False), (127, False)],
)
def test_frost_stress_counters_require_expected_child_exit_status(
    tmp_path: Path, child_exit: int, expect_pass: bool
) -> None:
    """--counters must fail unless the exec child exits normally with status 7."""
    shm_path = tmp_path / f"stress_counters_{child_exit}.shm"

    def stub_perf_and_child_exit(src: str) -> str:
        src = re.sub(
            r"static int perf_open_child\(uint32_t config, pid_t pid\)\s*\{[^}]*\}",
            (
                "static int perf_open_child(uint32_t config, pid_t pid)\n"
                "{\n"
                "    (void) config;\n"
                "    (void) pid;\n"
                '    return open("/dev/null", O_RDONLY);\n'
                "}"
            ),
            src,
            count=1,
        )
        src = re.sub(
            r"static int perf_read\(int fd, uint64_t \*value\)\s*\{[^}]*\}",
            (
                "static int perf_read(int fd, uint64_t *value)\n"
                "{\n"
                "    (void) fd;\n"
                "    *value = 50000;\n"
                "    return 0;\n"
                "}"
            ),
            src,
            count=1,
        )
        if child_exit != 7:
            target = "        execvp(g_self, argv);"
            assert target in src
            src = src.replace(target, f"        _exit({child_exit});\n" + target, 1)
        return src

    binary = _compile_host_frost_stress(
        tmp_path,
        shm_path=shm_path,
        mutate=stub_perf_and_child_exit,
        name=f"stress_counters_{child_exit}",
    )
    result = subprocess.run(
        [str(binary), "--counters"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if expect_pass:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "verdict=PASS" in result.stdout
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert "verdict=FAIL" in result.stdout


def test_frost_stress_cow_phase_performs_real_child_stores_under_o2(
    tmp_path: Path,
) -> None:
    """Omitting child stores or exiting 0 in cow_phase() fails; RV64 emits sb/lbu."""

    def omit_child_stores(src: str) -> str:
        m = re.search(r"(static int cow_phase\(void\)\n\{.*?\n\}\n)", src, re.S)
        assert m is not None
        body = m.group(1)
        child_idx = body.index("if (pid == 0)")
        head, tail = body[:child_idx], body[child_idx:]
        tail_new, count = re.subn(r"v?buf\[i\] = [^;]+;", "(void) i;", tail, count=1)
        assert count == 1
        return src.replace(body, head + tail_new, 1)

    def child_exits_zero(src: str) -> str:
        m = re.search(r"(static int cow_phase\(void\)\n\{.*?\n\}\n)", src, re.S)
        assert m is not None
        body = m.group(1)
        target = "        if (pid == 0) {"
        assert target in body
        return src.replace(
            body, body.replace(target, target + "\n            _exit(0);", 1), 1
        )

    for label, mutator in (
        ("omit_stores", omit_child_stores),
        ("exit_zero", child_exits_zero),
    ):
        bad_binary = _compile_host_frost_stress(
            tmp_path,
            shm_path=tmp_path / f"cow_{label}.shm",
            mutate=mutator,
            name=f"stress_cow_{label}",
        )
        bad_result = subprocess.run(
            [str(bad_binary)], capture_output=True, text=True, timeout=15
        )
        assert bad_result.returncode == 1, bad_result.stdout + bad_result.stderr
        assert "verdict=FAIL(cow)" in bad_result.stdout

    ok_binary = _compile_host_frost_stress(
        tmp_path, shm_path=tmp_path / "cow_ok.shm", name="stress_cow_ok"
    )
    ok_result = subprocess.run(
        [str(ok_binary)], capture_output=True, text=True, timeout=15
    )
    assert ok_result.returncode == 0, ok_result.stdout + ok_result.stderr
    assert "FROST_USERSPACE_STRESS_PASS" in ok_result.stdout

    gcc = shutil.which("riscv64-linux-gcc")
    objdump = shutil.which("riscv64-linux-objdump")
    if gcc and objdump:
        rv64_exe = tmp_path / "frost_stress_rv64_cow"
        subprocess.run(
            [gcc, *RV64_BUILDROOT_CFLAGS, "-o", str(rv64_exe), str(FROST_STRESS_SRC)],
            check=True,
            timeout=30,
        )
        disasm = subprocess.check_output(
            [objdump, "-d", str(rv64_exe)], text=True, timeout=30
        )
        m = re.search(r"\bjal\s+\w+ <fork@plt>.*?\bbeqz\s+a0,(\w+) ", disasm, re.S)
        assert m
        sec = re.search(rf"^ +{m[1]}:.*?<_exit@plt>", disasm, re.S | re.M)
        assert sec and re.search(r"\bsb\s+.*?\blbu\s+", sec[0], re.S)


FROST_SIGPROBE_C = (
    REPO_ROOT
    / "linux"
    / "buildroot-external"
    / "package"
    / "frost-stress"
    / "src"
    / "frost_sigprobe.c"
)


def _compile_host_frost_sigprobe(
    tmp_path: Path, *, mutate: Any = None, name: str = "frost_sigprobe_host"
) -> Path:
    """Compile frost_sigprobe.c natively on the host."""
    src = FROST_SIGPROBE_C.read_text()
    if mutate is not None:
        src = mutate(src)
    c_path = tmp_path / f"{name}.c"
    bin_path = tmp_path / name
    c_path.write_text(src)
    result = subprocess.run(
        ["cc", "-O2", "-Wall", "-Werror", "-o", str(bin_path), str(c_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return bin_path


def test_frost_sigprobe_requires_sigchld_delivery(tmp_path: Path) -> None:
    """Variants v1..v8 unblock SIGCHLD and fail with exit 13 when flag stays clear."""
    normal = _compile_host_frost_sigprobe(tmp_path, name="sigprobe_ok")
    blocked_launcher = (
        "import os, signal, sys\n"
        "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGCHLD})\n"
        "os.execv(sys.argv[1], sys.argv[1:])\n"
    )
    for variant in range(1, 9):
        res = subprocess.run(
            [sys.executable, "-c", blocked_launcher, str(normal), str(variant)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res.returncode == 0, res.stdout + res.stderr
        assert f"FROST_SIGPROBE v{variant} " in res.stdout
        assert ": ok\n" in res.stdout

    def drop_handler_flag(src: str) -> str:
        target = "    g_got = 1;"
        assert target in src
        return src.replace(target, "    (void) g_got;", 1)

    no_flag = _compile_host_frost_sigprobe(
        tmp_path, mutate=drop_handler_flag, name="sigprobe_no_flag"
    )
    for variant in range(1, 9):
        res = subprocess.run(
            [str(no_flag), str(variant)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res.returncode == 1, res.stdout + res.stderr
        assert f"FROST_SIGPROBE v{variant} " in res.stdout
        assert ": exit 13\n" in res.stdout


def test_frost_sigprobe_clears_flag_and_unblocks_sigalrm_before_setitimer(
    tmp_path: Path,
) -> None:
    """Separately verify 15 ms early-alarm delay and inherited blocked SIGALRM."""

    def inject_post_setitimer_delay(src: str) -> str:
        pattern = (
            r"([ \t]*if \(setitimer\(ITIMER_REAL, &itv, NULL\) != 0\)\n"
            r"[ \t]*return 21;)"
        )
        delay = (
            "\n    {\n"
            "        struct timespec d = {0, 15 * 1000 * 1000};\n"
            "        while (nanosleep(&d, &d) < 0 && errno == EINTR) {\n"
            "        }\n"
            "    }"
        )
        updated, count = re.subn(pattern, r"\1" + delay, src)
        assert count >= 1
        return updated

    # (a) 15 ms delay with SIGALRM unblocked: preserves early alarm delivery.
    delayed = _compile_host_frost_sigprobe(
        tmp_path, mutate=inject_post_setitimer_delay, name="sigprobe_delay"
    )
    unblocked_launcher = (
        "import os, signal, sys\n"
        "signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})\n"
        "os.execv(sys.argv[1], sys.argv[1:])\n"
    )
    for variant in (0, 9, 10):
        res = subprocess.run(
            [sys.executable, "-c", unblocked_launcher, str(delayed), str(variant)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res.returncode == 0, res.stdout + res.stderr
        assert f"FROST_SIGPROBE v{variant} " in res.stdout
        assert ": ok\n" in res.stdout

    # (b) Inherited blocked SIGALRM without delay: unblocked before setitimer.
    normal = _compile_host_frost_sigprobe(tmp_path, name="sigprobe_alrm_ok")
    blocked_launcher = (
        "import os, signal, sys\n"
        "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})\n"
        "os.execv(sys.argv[1], sys.argv[1:])\n"
    )
    for variant in (0, 9, 10):
        res = subprocess.run(
            [sys.executable, "-c", blocked_launcher, str(normal), str(variant)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res.returncode == 0, res.stdout + res.stderr
        assert f"FROST_SIGPROBE v{variant} " in res.stdout
        assert ": ok\n" in res.stdout


def test_frost_sigprobe_v8_checks_malloc_failure_and_heap_readback(
    tmp_path: Path,
) -> None:
    """Variant v8 exits 26 on OOM (not SIGSEGV) and checks *heap == 1 after wait."""
    binary = _compile_host_frost_sigprobe(tmp_path, name="sigprobe_v8")
    preload_c = tmp_path / "fail_malloc.c"
    preload_so = tmp_path / "fail_malloc.so"
    preload_c.write_text(
        "#include <stddef.h>\nvoid *malloc(size_t n) { (void) n; return NULL; }\n"
    )
    build = subprocess.run(
        ["cc", "-O2", "-shared", "-fPIC", "-o", str(preload_so), str(preload_c)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert build.returncode == 0, build.stderr

    env = {**os.environ, "LD_PRELOAD": str(preload_so)}
    res = subprocess.run(
        [str(binary), "8"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res.returncode == 1
    assert (
        "FROST_SIGPROBE v8 sigchld-blocked-fork-heap-touched: exit 26\n" in res.stdout
    )
    assert "signal 11" not in res.stdout

    def drop_heap_store(src: str) -> str:
        target = "        *heap = 1;"
        assert target in src
        return src.replace(target, "        (void) heap;", 1)

    no_store = _compile_host_frost_sigprobe(
        tmp_path, mutate=drop_heap_store, name="sigprobe_v8_no_store"
    )
    res_store = subprocess.run(
        [str(no_store), "8"], capture_output=True, text=True, timeout=10
    )
    assert res_store.returncode == 1
    assert (
        "FROST_SIGPROBE v8 sigchld-blocked-fork-heap-touched: exit 12\n"
        in res_store.stdout
    )


FROST_ISA_PROBE_C = (
    REPO_ROOT
    / "linux"
    / "buildroot-external"
    / "package"
    / "frost-stress"
    / "src"
    / "frost_isa_probe.c"
)


def test_frost_isa_probe_wait_helpers_track_stops_and_reaping(tmp_path: Path) -> None:
    """Exercise tracked wait helpers on traced stops, early exits, and timeouts."""
    src = FROST_ISA_PROBE_C.read_text()
    start = src.index("static void kill_and_reap_tracked(")
    end = src.index("/* --- Case 1: discover")
    helpers = src[start:end]
    stat_start = src.index("static bool pid_stat_for_parent(")
    stat_end = src.index("static int arm_traced_child_for_parent(")
    stat_helper = src[stat_start:stat_end]

    harness = tmp_path / "isa_wait_test.c"
    binary = tmp_path / "isa_wait_test"
    harness.write_text(
        "#define _GNU_SOURCE\n"
        "#include <assert.h>\n"
        "#include <errno.h>\n"
        "#include <fcntl.h>\n"
        "#include <signal.h>\n"
        "#include <stdbool.h>\n"
        "#include <stdint.h>\n"
        "#include <stdio.h>\n"
        "#include <stdlib.h>\n"
        "#include <string.h>\n"
        "#include <sys/ptrace.h>\n"
        "#include <sys/syscall.h>\n"
        "#include <sys/wait.h>\n"
        "#include <time.h>\n"
        "#include <unistd.h>\n"
        "#ifndef SYS_pidfd_open\n"
        "#define SYS_pidfd_open 434\n"
        "#endif\n"
        "#ifndef SYS_pidfd_send_signal\n"
        "#define SYS_pidfd_send_signal 424\n"
        "#endif\n"
        "static int g_kill_calls = 0;\n"
        "static pid_t g_last_kill_pid = -1;\n"
        "static int tracked_kill(pid_t pid, int sig)\n"
        "{\n"
        "    g_kill_calls++;\n"
        "    g_last_kill_pid = pid;\n"
        "    return kill(pid, sig);\n"
        "}\n"
        "#define kill tracked_kill\n"
        "static uint64_t mono_ms(void)\n"
        "{\n"
        "    struct timespec ts;\n"
        "    clock_gettime(CLOCK_MONOTONIC, &ts);\n"
        "    return (uint64_t) ts.tv_sec * 1000ULL + (uint64_t) (ts.tv_nsec / 1000000L);\n"
        "}\n"
        "static void sleep_ms(unsigned ms)\n"
        "{\n"
        "    struct timespec ts = {ms / 1000U, (long) (ms % 1000U) * 1000000L};\n"
        "    nanosleep(&ts, NULL);\n"
        "}\n"
        "static ssize_t read_file_bounded(const char *path, char *buf, size_t max_len)\n"
        "{\n"
        "    int fd = open(path, O_RDONLY);\n"
        "    if (fd < 0) return -1;\n"
        "    ssize_t n = read(fd, buf, max_len);\n"
        "    close(fd);\n"
        "    return n;\n"
        "}\n" + helpers + "\n" + stat_helper + "\n"
        "static pid_t spawn_traced_sigwinch_child(void)\n"
        "{\n"
        "    pid_t p = fork();\n"
        "    assert(p >= 0);\n"
        "    if (p == 0) {\n"
        "        if (ptrace(PTRACE_TRACEME, 0, NULL, NULL) != 0)\n"
        "            _exit(75);\n"
        "        raise(SIGWINCH);\n"
        "        for (;;) pause();\n"
        "    }\n"
        "    return p;\n"
        "}\n"
        "int main(void)\n"
        "{\n"
        "    int st = 0;\n"
        "    /* 1. A traced child stopped by SIGWINCH before readiness remains ours to reap. */\n"
        "    pid_t c1 = spawn_traced_sigwinch_child();\n"
        "    pid_t orig1 = c1;\n"
        "    int pr = 0;\n"
        "    uint64_t dl = mono_ms() + 2000ULL;\n"
        "    while ((pr = poll_child_tracked(&c1, &st)) == 0 && mono_ms() < dl)\n"
        "        sleep_ms(2);\n"
        "    assert(pr == 1);\n"
        "    assert(WIFSTOPPED(st) && WSTOPSIG(st) == SIGWINCH);\n"
        "    assert(c1 == orig1);\n"
        "    g_kill_calls = 0;\n"
        "    kill_and_reap_tracked(&c1, &st);\n"
        "    assert(c1 == -1 && g_kill_calls == 1 && g_last_kill_pid == orig1);\n"
        "    assert(WIFSIGNALED(st) && WTERMSIG(st) == SIGKILL);\n"
        "    assert(waitpid(orig1, &st, WNOHANG) == -1 && errno == ECHILD);\n"
        "    kill_and_reap_tracked(&c1, &st);\n"
        "    assert(g_kill_calls == 1);\n"
        "\n"
        "    /* 2. An unexpected stop leaves the PID valid in both wait modes. */\n"
        "    for (int mode = 0; mode < 2; mode++) {\n"
        "        pid_t c2 = spawn_traced_sigwinch_child();\n"
        "        pid_t orig2 = c2;\n"
        "        g_kill_calls = 0;\n"
        "        int rc = wait_tracked_deadline(&c2, &st, mono_ms() + 2000ULL, mode ? SIGSTOP : 0);\n"
        "        assert(rc == -1);\n"
        "        assert(WIFSTOPPED(st) && WSTOPSIG(st) == SIGWINCH);\n"
        "        assert(c2 == orig2);\n"
        "        assert(g_kill_calls == 0);\n"
        "        kill_and_reap_tracked(&c2, &st);\n"
        "        assert(c2 == -1 && g_kill_calls == 1);\n"
        "        assert(waitpid(orig2, &st, WNOHANG) == -1 && errno == ECHILD);\n"
        "    }\n"
        "\n"
        "    /* 3. Exit 75 or 88 before the expected stop clears the PID without a kill. */\n"
        "    int codes[2] = {75, 88};\n"
        "    int sigs[2] = {SIGSTOP, SIGTRAP};\n"
        "    for (int i = 0; i < 2; i++) {\n"
        "        pid_t c3 = fork();\n"
        "        assert(c3 >= 0);\n"
        "        if (c3 == 0) _exit(codes[i]);\n"
        "        g_kill_calls = 0;\n"
        "        int rc = wait_tracked_deadline(&c3, &st, mono_ms() + 2000ULL, sigs[i]);\n"
        "        assert(rc == -1 && c3 == -1);\n"
        "        assert(WIFEXITED(st) && WEXITSTATUS(st) == codes[i]);\n"
        "        kill_and_reap_tracked(&c3, &st);\n"
        "        assert(g_kill_calls == 0);\n"
        "    }\n"
        "\n"
        "    /* 4. Timeout reaps once and invalidates PID; no second kill. */\n"
        "    pid_t c4 = fork();\n"
        "    assert(c4 >= 0);\n"
        "    if (c4 == 0) { sleep(30); _exit(0); }\n"
        "    g_kill_calls = 0;\n"
        "    int rc4 = wait_tracked_deadline(&c4, &st, mono_ms() + 30ULL, 0);\n"
        "    assert(rc4 == -1 && errno == ETIMEDOUT && c4 == -1 && g_kill_calls == 1);\n"
        "    kill_and_reap_tracked(&c4, &st);\n"
        "    assert(g_kill_calls == 1);\n"
        "\n"
        "    /* 5. ECHILD clears PID; pidfd stays bound after child reap. */\n"
        "    pid_t bogus = orig1;\n"
        "    assert(poll_child_tracked(&bogus, &st) == -1 && errno == ECHILD && bogus == -1);\n"
        "    pid_t c5 = fork();\n"
        "    assert(c5 >= 0);\n"
        "    if (c5 == 0) _exit(0);\n"
        "    int pfd = (int) syscall(SYS_pidfd_open, c5, 0U);\n"
        "    if (pfd >= 0) {\n"
        "        bool is_z = false;\n"
        "        dl = mono_ms() + 2000ULL;\n"
        "        while (!(pid_stat_for_parent(c5, getpid(), &is_z) && is_z) && mono_ms() < dl)\n"
        "            sleep_ms(2);\n"
        "        assert(is_z);\n"
        "        assert(wait_tracked_deadline(&c5, &st, mono_ms() + 2000ULL, 0) == 0 && c5 == -1);\n"
        "        errno = 0;\n"
        "        assert(syscall(SYS_pidfd_send_signal, pfd, SIGKILL, NULL, 0U) == -1 && errno == ESRCH);\n"
        "        close(pfd);\n"
        "    } else {\n"
        "        assert(wait_tracked_deadline(&c5, &st, mono_ms() + 2000ULL, 0) == 0 && c5 == -1);\n"
        "    }\n"
        "    /* 6. Value-taking wait_child_deadline wrapper reaps normal exit. */\n"
        "    pid_t c6 = fork();\n"
        "    assert(c6 >= 0);\n"
        "    if (c6 == 0) _exit(0);\n"
        "    assert(wait_child_deadline(c6, &st, mono_ms() + 2000ULL) == 0);\n"
        "    assert(WIFEXITED(st) && WEXITSTATUS(st) == 0);\n"
        "    return 0;\n"
        "}\n"
    )
    build = subprocess.run(
        ["cc", "-O2", "-Wall", "-Werror", "-o", str(binary), str(harness)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert build.returncode == 0, build.stderr
    run = subprocess.run([str(binary)], capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stdout + run.stderr

    # Verify all wait/cleanup paths use the unified tracked helpers and pidfd.
    assert "wait_ptrace_stop_deadline(" not in src
    assert "kill(cpid, SIGKILL)" not in src
    assert "SYS_pidfd_open" in src and "SYS_pidfd_send_signal" in src
    assert "kill_and_reap_tracked(&child, &st);" in src
    assert "kill_and_reap_tracked(&launcher, &status);" in src


def test_frost_isa_probe_fork_grandchild_exits_when_launcher_dies(
    tmp_path: Path,
) -> None:
    """Grandchild arms PR_SET_PDEATHSIG and verifies PPID before PTRACE_TRACEME."""
    src = FROST_ISA_PROBE_C.read_text()
    arm_start = src.index("static int arm_traced_child_for_parent(")
    arm_end = src.index("static int run_fork_case(")
    arm_helper = src[arm_start:arm_end]

    fork_body = src[arm_end : src.index("/* --- Case 8 (Positive)", arm_end)]
    assert "if (arm_traced_child_for_parent(shm->parent_pid) != 0)" in fork_body
    assert fork_body.index("arm_traced_child_for_parent(shm->parent_pid)") < (
        fork_body.index("raise(SIGSTOP);")
    )

    harness = tmp_path / "isa_fork_pdeathsig_test.c"
    binary = tmp_path / "isa_fork_pdeathsig_test"
    harness.write_text(
        "#define _GNU_SOURCE\n"
        "#include <assert.h>\n"
        "#include <errno.h>\n"
        "#include <signal.h>\n"
        "#include <stdint.h>\n"
        "#include <stdio.h>\n"
        "#include <stdlib.h>\n"
        "#include <sys/mman.h>\n"
        "#include <sys/prctl.h>\n"
        "#include <sys/ptrace.h>\n"
        "#include <sys/wait.h>\n"
        "#include <time.h>\n"
        "#include <unistd.h>\n"
        "static int g_fail_pdeathsig = 0;\n"
        "static int g_ptrace_calls = 0;\n"
        "static int wrap_prctl(int op, unsigned long a2)\n"
        "{\n"
        "    if (op == PR_SET_PDEATHSIG && g_fail_pdeathsig) {\n"
        "        errno = EINVAL;\n"
        "        return -1;\n"
        "    }\n"
        "    return prctl(op, a2, 0UL, 0UL, 0UL);\n"
        "}\n"
        "static long wrap_ptrace(enum __ptrace_request req, pid_t pid, void *a, void *d)\n"
        "{\n"
        "    g_ptrace_calls++;\n"
        "    return ptrace(req, pid, a, d);\n"
        "}\n"
        "#define prctl(op, arg) wrap_prctl((op), (unsigned long) (arg))\n"
        "#define ptrace wrap_ptrace\n" + arm_helper + "\n"
        "#undef prctl\n"
        "#undef ptrace\n"
        "struct race_shm {\n"
        "    volatile pid_t launcher_pid;\n"
        "    volatile pid_t gc_pid;\n"
        "    volatile int after_traceme;\n"
        "    volatile int launcher_reaped;\n"
        "};\n"
        "static uint64_t mono_ms(void)\n"
        "{\n"
        "    struct timespec ts;\n"
        "    clock_gettime(CLOCK_MONOTONIC, &ts);\n"
        "    return (uint64_t) ts.tv_sec * 1000ULL + (uint64_t) (ts.tv_nsec / 1000000L);\n"
        "}\n"
        "static void sleep_ms(unsigned ms)\n"
        "{\n"
        "    struct timespec ts = {ms / 1000U, (long) (ms % 1000U) * 1000000L};\n"
        "    nanosleep(&ts, NULL);\n"
        "}\n"
        "static struct race_shm *alloc_shm(void)\n"
        "{\n"
        "    void *p = mmap(NULL, 4096, PROT_READ | PROT_WRITE,\n"
        "                   MAP_SHARED | MAP_ANONYMOUS, -1, 0);\n"
        "    assert(p != MAP_FAILED);\n"
        "    return (struct race_shm *) p;\n"
        "}\n"
        "/* Both expected exits and failures pass through the cleanup decision. */\n"
        "static pid_t wait_for_grandchild(pid_t gc, int *gst)\n"
        "{\n"
        "    uint64_t dl = mono_ms() + 2000ULL;\n"
        "    pid_t r;\n"
        "    for (;;) {\n"
        "        r = waitpid(gc, gst, WNOHANG | WUNTRACED);\n"
        "        if (r < 0 && errno == EINTR)\n"
        "            continue;\n"
        "        if (r != 0 || mono_ms() >= dl)\n"
        "            break;\n"
        "        sleep_ms(2);\n"
        "    }\n"
        "    if (r == 0 || (r == gc && WIFSTOPPED(*gst))) {\n"
        "        /* Check ownership independently before signaling a numeric PID. */\n"
        "        siginfo_t info;\n"
        "        int rc;\n"
        "        do {\n"
        "            rc = waitid(P_PID, (id_t) gc, &info, WEXITED | WNOHANG | WNOWAIT);\n"
        "        } while (rc < 0 && errno == EINTR);\n"
        "        assert(rc == 0);\n"
        "        kill(gc, SIGKILL);\n"
        "        while (waitpid(gc, NULL, 0) < 0 && errno == EINTR) {\n"
        "        }\n"
        "    }\n"
        "    return r;\n"
        "}\n"
        "static int run_race_after_traceme(void)\n"
        "{\n"
        "    struct race_shm *shm = alloc_shm();\n"
        "    pid_t sub = fork();\n"
        "    assert(sub >= 0);\n"
        "    if (sub == 0) {\n"
        "        if (prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0)\n"
        "            _exit(2);\n"
        "        pid_t launcher = fork();\n"
        "        if (launcher < 0) _exit(3);\n"
        "        if (launcher == 0) {\n"
        "            shm->launcher_pid = getpid();\n"
        "            pid_t gc = fork();\n"
        "            if (gc < 0) _exit(4);\n"
        "            if (gc == 0) {\n"
        "                __atomic_store_n(&shm->gc_pid, getpid(), __ATOMIC_RELEASE);\n"
        "                if (arm_traced_child_for_parent(shm->launcher_pid) != 0)\n"
        "                    _exit(75);\n"
        "                __atomic_store_n(&shm->after_traceme, 1, __ATOMIC_RELEASE);\n"
        "                uint64_t dl = mono_ms() + 2000ULL;\n"
        "                while (!__atomic_load_n(&shm->launcher_reaped, __ATOMIC_ACQUIRE)\n"
        "                       && mono_ms() < dl)\n"
        "                    sleep_ms(2);\n"
        "                raise(SIGSTOP);\n"
        "                _exit(99);\n"
        "            }\n"
        "            for (;;) pause();\n"
        "        }\n"
        "        uint64_t dl = mono_ms() + 2000ULL;\n"
        "        while (!__atomic_load_n(&shm->after_traceme, __ATOMIC_ACQUIRE)\n"
        "               && mono_ms() < dl)\n"
        "            sleep_ms(2);\n"
        "        pid_t gc = __atomic_load_n(&shm->gc_pid, __ATOMIC_ACQUIRE);\n"
        "        if (!__atomic_load_n(&shm->after_traceme, __ATOMIC_ACQUIRE) || gc <= 0) {\n"
        "            kill(launcher, SIGKILL);\n"
        "            while (waitpid(launcher, NULL, 0) < 0 && errno == EINTR) {\n"
        "            }\n"
        "            _exit(5);\n"
        "        }\n"
        "        kill(launcher, SIGKILL);\n"
        "        while (waitpid(launcher, NULL, 0) < 0 && errno == EINTR) {\n"
        "        }\n"
        "        __atomic_store_n(&shm->launcher_reaped, 1, __ATOMIC_RELEASE);\n"
        "        int gst = 0;\n"
        "        pid_t r = wait_for_grandchild(gc, &gst);\n"
        "        if (r == gc && WIFSIGNALED(gst) && WTERMSIG(gst) == SIGKILL)\n"
        "            _exit(0);\n"
        "        _exit(r == gc && WIFSTOPPED(gst) ? 10 : 11);\n"
        "    }\n"
        "    int st = 0;\n"
        "    pid_t wr;\n"
        "    do {\n"
        "        wr = waitpid(sub, &st, 0);\n"
        "    } while (wr < 0 && errno == EINTR);\n"
        "    assert(wr == sub);\n"
        "    munmap(shm, 4096);\n"
        "    assert(WIFEXITED(st) && WEXITSTATUS(st) == 0);\n"
        "    return 0;\n"
        "}\n"
        "static int run_race_before_arm(void)\n"
        "{\n"
        "    struct race_shm *shm = alloc_shm();\n"
        "    pid_t sub = fork();\n"
        "    assert(sub >= 0);\n"
        "    if (sub == 0) {\n"
        "        if (prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0)\n"
        "            _exit(2);\n"
        "        pid_t launcher = fork();\n"
        "        if (launcher < 0) _exit(3);\n"
        "        if (launcher == 0) {\n"
        "            shm->launcher_pid = getpid();\n"
        "            pid_t gc = fork();\n"
        "            if (gc < 0) _exit(4);\n"
        "            if (gc == 0) {\n"
        "                __atomic_store_n(&shm->gc_pid, getpid(), __ATOMIC_RELEASE);\n"
        "                uint64_t dl = mono_ms() + 2000ULL;\n"
        "                while (!__atomic_load_n(&shm->launcher_reaped, __ATOMIC_ACQUIRE)\n"
        "                       && mono_ms() < dl)\n"
        "                    sleep_ms(2);\n"
        "                if (arm_traced_child_for_parent(shm->launcher_pid) != 0)\n"
        "                    _exit(75);\n"
        "                raise(SIGSTOP);\n"
        "                _exit(99);\n"
        "            }\n"
        "            _exit(0);\n"
        "        }\n"
        "        while (waitpid(launcher, NULL, 0) < 0 && errno == EINTR) {\n"
        "        }\n"
        "        uint64_t dl = mono_ms() + 2000ULL;\n"
        "        while (__atomic_load_n(&shm->gc_pid, __ATOMIC_ACQUIRE) <= 0\n"
        "               && mono_ms() < dl)\n"
        "            sleep_ms(2);\n"
        "        pid_t gc = __atomic_load_n(&shm->gc_pid, __ATOMIC_ACQUIRE);\n"
        "        if (gc <= 0) _exit(5);\n"
        "        __atomic_store_n(&shm->launcher_reaped, 1, __ATOMIC_RELEASE);\n"
        "        int gst = 0;\n"
        "        pid_t r = wait_for_grandchild(gc, &gst);\n"
        "        if (r == gc && WIFEXITED(gst) && WEXITSTATUS(gst) == 75)\n"
        "            _exit(0);\n"
        "        _exit(r == gc && WIFSTOPPED(gst) ? 20 : 21);\n"
        "    }\n"
        "    int st = 0;\n"
        "    pid_t wr;\n"
        "    do {\n"
        "        wr = waitpid(sub, &st, 0);\n"
        "    } while (wr < 0 && errno == EINTR);\n"
        "    assert(wr == sub);\n"
        "    munmap(shm, 4096);\n"
        "    assert(WIFEXITED(st) && WEXITSTATUS(st) == 0);\n"
        "    return 0;\n"
        "}\n"
        "int main(void)\n"
        "{\n"
        "    /* 1. PR_SET_PDEATHSIG failure aborts before calling PTRACE_TRACEME. */\n"
        "    g_fail_pdeathsig = 1;\n"
        "    g_ptrace_calls = 0;\n"
        "    assert(arm_traced_child_for_parent(getppid()) == -1);\n"
        "    assert(g_ptrace_calls == 0);\n"
        "    g_fail_pdeathsig = 0;\n"
        "\n"
        "    /* 2. Launcher killed between PTRACE_TRACEME and raise(SIGSTOP). */\n"
        "    run_race_after_traceme();\n"
        "\n"
        "    /* 3. Launcher already reaped before arm_traced_child_for_parent(). */\n"
        "    run_race_before_arm();\n"
        "\n"
        "    /* 4. Normal path: launcher stays alive and observes SIGSTOP. */\n"
        "    pid_t p = getpid();\n"
        "    pid_t c = fork();\n"
        "    assert(c >= 0);\n"
        "    if (c == 0) {\n"
        "        if (arm_traced_child_for_parent(p) != 0) _exit(75);\n"
        "        raise(SIGSTOP);\n"
        "        _exit(0);\n"
        "    }\n"
        "    int st = 0;\n"
        "    assert(waitpid(c, &st, 0) == c && WIFSTOPPED(st) && WSTOPSIG(st) == SIGSTOP);\n"
        "    assert(ptrace(PTRACE_DETACH, c, NULL, NULL) == 0);\n"
        "    assert(waitpid(c, &st, 0) == c && WIFEXITED(st) && WEXITSTATUS(st) == 0);\n"
        "    return 0;\n"
        "}\n"
    )
    build = subprocess.run(
        ["cc", "-O2", "-Wall", "-Wextra", "-Werror", "-o", str(binary), str(harness)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert build.returncode == 0, build.stderr
    run = subprocess.run([str(binary)], capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["11"],
        ["foo"],
        [""],
        ["-1"],
        ["+0"],
        [" 0"],
        ["1x"],
        ["99999999999999999999999"],
        ["0", "1"],
    ],
)
def test_frost_sigprobe_rejects_invalid_and_non_numeric_selectors(
    tmp_path: Path, args: list[str]
) -> None:
    """Invalid or extra selectors exit 2 before starting any variant."""
    binary = _compile_host_frost_sigprobe(tmp_path, name="sigprobe_cli")
    res = subprocess.run(
        [str(binary), *args],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res.returncode == 2, res.stdout + res.stderr
    assert res.stdout == ""
    assert "frost_sigprobe:" in res.stderr


def test_frost_isa_probe_rejects_unknown_stack_mode(tmp_path: Path) -> None:
    """Unknown --stack values fail before starting instead of reporting PASS."""
    selftest_bin = tmp_path / "frost_isa_probe_selftest"
    build_self = subprocess.run(
        [
            "cc",
            "-DFROST_ISA_PROBE_HOST_SELFTEST",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-o",
            str(selftest_bin),
            str(FROST_ISA_PROBE_C),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert build_self.returncode == 0, build_self.stderr
    done = subprocess.run(
        [str(selftest_bin), "--selftest"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "FROST_ISA_SELFTEST cli-args: pass\n" in done.stdout

    src = FROST_ISA_PROBE_C.read_text()
    assert "int cli_rc = parse_cli_args(argc, argv, &opts, stderr);" in src
    assert "reason=invalid_stack_mode" in src
    cli_start = src.index("struct probe_cli_args {")
    cli_end = src.index("static int run_selftest(void)")
    cli_code = src[cli_start:cli_end]

    harness = tmp_path / "isa_cli_test.c"
    cli_bin = tmp_path / "isa_cli_test"
    harness.write_text(
        "#include <stdbool.h>\n"
        "#include <stdint.h>\n"
        "#include <stdio.h>\n"
        "#include <stdlib.h>\n"
        "#include <string.h>\n"
        "#define MIN_PROBE_VLENB 16U\n"
        "#define MAX_PROBE_VLENB 256U\n"
        "#define DEFAULT_VLENB 0U\n"
        "enum expect_mode { EXPECT_AUTO = 0, EXPECT_PRESENT = 1, EXPECT_ABSENT = 2 };\n"
        "static bool is_supported_vlenb(uint64_t v)\n"
        "{\n"
        "    return v >= MIN_PROBE_VLENB && v <= MAX_PROBE_VLENB && (v & (v - 1U)) == 0U;\n"
        "}\n" + cli_code + "\n"
        "int main(int argc, char **argv)\n"
        "{\n"
        "    struct probe_cli_args opts;\n"
        "    int rc = parse_cli_args(argc, argv, &opts, stderr);\n"
        "    if (rc != 0)\n"
        "        return rc;\n"
        '    printf("%s\\n", opts.stack_mode);\n'
        "    return 0;\n"
        "}\n"
    )
    build_cli = subprocess.run(
        ["cc", "-O2", "-Wall", "-Wextra", "-Werror", "-o", str(cli_bin), str(harness)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert build_cli.returncode == 0, build_cli.stderr

    for bad in (
        ["signal", "--stack", "typo"],
        ["signal", "--stack", ""],
        ["signal", "--stack"],
    ):
        res = subprocess.run(
            [str(cli_bin), *bad], capture_output=True, text=True, timeout=10
        )
        assert res.returncode == 2, res.stdout + res.stderr
        assert res.stdout == ""
        assert "frost_isa_probe:" in res.stderr

    for good in ("both", "normal", "alt"):
        res = subprocess.run(
            [str(cli_bin), "signal", "--stack", good],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res.returncode == 0, res.stdout + res.stderr
        assert res.stdout.strip() == good
        assert res.stderr == ""


@pytest.mark.parametrize("pending", [False, True])
def test_frost_stress_unblocks_inherited_sigalrm(tmp_path: Path, pending: bool) -> None:
    """Inherited blocked SIGALRM must not cause Phase 1 timer-ticks failure."""
    shm_path = tmp_path / "stress_sigalrm.shm"
    binary = _compile_host_frost_stress(
        tmp_path, shm_path=shm_path, name="stress_sigalrm"
    )
    launcher = (
        "import os, signal, sys\n"
        "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})\n"
        f"if {pending}: os.kill(os.getpid(), signal.SIGALRM)\n"
        "os.execv(sys.argv[1], sys.argv[1:])\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", launcher, str(binary)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "FROST_USERSPACE_STRESS_PASS" in res.stdout
    assert not shm_path.exists()


def test_frost_stress_bounds_cow_exec_and_counter_child_waits(tmp_path: Path) -> None:
    """Stopped CoW/exec/counter children and early counter-child death fail cleanly."""

    def stop_cow_child(src: str) -> str:
        target = (
            "        if (pid == 0) {\n            for (int i = 0; i < COW_BYTES; i++)"
        )
        assert target in src
        return src.replace(
            target,
            "        if (pid == 0) {\n            raise(SIGSTOP);\n"
            "            for (int i = 0; i < COW_BYTES; i++)",
            1,
        )

    cow_bin = _compile_host_frost_stress(
        tmp_path,
        shm_path=tmp_path / "cow_stop.shm",
        mutate=stop_cow_child,
        name="stress_cow_stop",
        extra_cflags=("-DPEER_WAIT_TIMEOUT_S=1",),
    )
    res_cow = subprocess.run([str(cow_bin)], capture_output=True, text=True, timeout=6)
    assert res_cow.returncode == 1, res_cow.stdout + res_cow.stderr
    assert "verdict=FAIL(cow)" in res_cow.stdout

    def stop_exec_child(src: str) -> str:
        target = "    unsigned n = (unsigned) atoi(arg);"
        assert target in src
        return src.replace(target, "    raise(SIGSTOP);\n" + target, 1)

    exec_bin = _compile_host_frost_stress(
        tmp_path,
        shm_path=tmp_path / "exec_stop.shm",
        mutate=stop_exec_child,
        name="stress_exec_stop",
        extra_cflags=("-DPEER_WAIT_TIMEOUT_S=1",),
    )
    res_exec = subprocess.run(
        [str(exec_bin)], capture_output=True, text=True, timeout=6
    )
    assert res_exec.returncode == 1, res_exec.stdout + res_exec.stderr
    assert "verdict=FAIL(waitpid)" in res_exec.stdout

    def counter_child_dies_before_release(src: str) -> str:
        child_target = "        if (write(ready[1], &byte, 1) != 1 || !readable(go[0])"
        assert child_target in src
        # Close the only other reader before the parent sees ready.
        return src.replace(
            child_target,
            "        close(go[0]);\n"
            "        if (write(ready[1], &byte, 1) == 1) _exit(125);\n" + child_target,
            1,
        )

    pipe_bin = _compile_host_frost_stress(
        tmp_path,
        shm_path=tmp_path / "counter_pipe.shm",
        mutate=counter_child_dies_before_release,
        name="stress_counter_pipe",
        extra_cflags=("-DPEER_WAIT_TIMEOUT_S=1",),
    )
    res_pipe = subprocess.run(
        [str(pipe_bin), "--counters"], capture_output=True, text=True, timeout=6
    )
    assert res_pipe.returncode == 1, res_pipe.stdout + res_pipe.stderr
    assert "verdict=FAIL" in res_pipe.stdout

    def counter_child_stops_before_ready(src: str) -> str:
        target = "        if (write(ready[1], &byte, 1) != 1 || !readable(go[0])"
        assert target in src
        return src.replace(target, "        raise(SIGSTOP);\n" + target, 1)

    cstop_bin = _compile_host_frost_stress(
        tmp_path,
        shm_path=tmp_path / "counter_stop.shm",
        mutate=counter_child_stops_before_ready,
        name="stress_counter_stop",
        extra_cflags=("-DPEER_WAIT_TIMEOUT_S=1",),
    )
    res_cstop = subprocess.run(
        [str(cstop_bin), "--counters"], capture_output=True, text=True, timeout=6
    )
    assert res_cstop.returncode == 1, res_cstop.stdout + res_cstop.stderr
    assert "verdict=FAIL" in res_cstop.stdout


def _efi_zboot(payload: bytes) -> bytes:
    """Wrap a payload in the RISC-V Ubuntu zboot header."""
    header = bytearray(64)
    header[:8] = b"MZ\0\0zimg"
    struct.pack_into("<II", header, 8, len(header), len(payload))
    header[24:32] = b"zstd\0\0\0\0"
    return bytes(header) + payload


def test_extract_ubuntu_zboot_image(tmp_path: Path) -> None:
    """Publish the raw Image with its RISC-V header and preserve the inputs."""
    if not shutil.which("zstd"):
        pytest.skip("zstd is needed for an EFI zboot fixture")
    raw = bytearray(256)
    struct.pack_into("<QQ", raw, 8, 2 << 20, len(raw))
    raw[48:60] = b"RISCV\0\0\0RSC\x05"
    source = tmp_path / "vmlinuz"
    destination = tmp_path / "Image"
    zstd = subprocess.run(
        ["zstd", "-qc"], input=raw, capture_output=True, check=True, timeout=5
    )
    wrapped = _efi_zboot(zstd.stdout)
    source.write_bytes(wrapped)
    command = [sys.executable, "-B", str(UBUNTU_IMAGE), str(source), str(destination)]
    subprocess.run(command, check=True, timeout=10)
    assert destination.read_bytes() == raw
    assert (
        subprocess.run(command, capture_output=True, timeout=10, check=False).returncode
        == 1
    )
    assert source.read_bytes() == wrapped and destination.read_bytes() == raw


def test_ubuntu_zboot_rejects_truncated_payload(tmp_path: Path) -> None:
    """Reject a truncated EFI payload before starting its decompressor."""
    source = tmp_path / "vmlinuz"
    destination = tmp_path / "Image"
    source.write_bytes(_efi_zboot(b"incomplete")[:-1])
    result = subprocess.run(
        [sys.executable, "-B", str(UBUNTU_IMAGE), str(source), str(destination)],
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert (
        result.returncode == 1 and b"invalid EFI zboot payload bounds" in result.stderr
    )
    assert not destination.exists()
