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


"""Pack VCU118 flash fixtures and serve them on the single-bit SPI pins."""

import os
import re
import struct
import subprocess
import sys
import zlib
from collections import deque
from dataclasses import dataclass, replace
from functools import cache
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, ValueChange
from cocotb.utils import get_sim_time

ROOT = Path(__file__).resolve().parents[2]
CROSS = os.environ.get("RISCV_PREFIX", "riscv64-linux-")
sys.path.insert(0, str(ROOT))
from fpga.common import vcu118_metadata as metadata  # noqa: E402
from fpga.flash import make_flash_image as packer  # noqa: E402

SCALAR = int(metadata.VCU118_SCALAR_CLOCK_FREQ)
VECTOR = int(metadata.VCU118_VECTOR_CLOCK_FREQ)
FLASH_BASE = int(packer.FLASH_BASE_OFFSET)
HEADER_SIZE = int(packer.HEADER_SIZE)
FSBL, OPENSBI, DTB, UBOOT = (int(p["load_addr"]) for p in packer.PARTITIONS)
SLOT = int(packer.PARTITIONS[1]["flash_abs_offset"]) - FLASH_BASE
KEEP, POISON = 0x4B454550, 0xDEADBEEF
# Micron MT25QU01GBBB, Device ID Data, table 18 (1.8 V, 1 Gb).
JEDEC = bytes.fromhex("20 bb 21")


@dataclass(frozen=True)
class BootParameters:
    """Values read from the two boot stages before simulation starts."""

    sck_clocks: int
    size: int
    block: int
    probes: tuple[tuple[int, int], ...]
    scrub: tuple[tuple[int, int], ...]
    marker: int


def build_clock(stamp: Path) -> int:
    """Read the firmware clock, independent of the simulated UART clock."""
    fields = dict(field.split("=", 1) for field in stamp.read_text().split("|"))
    return int(fields["FPGA_CPU_CLK_FREQ"])


def check_spi_clock(cpu_hz: int, sck_clocks: int, max_hz: int) -> None:
    """Check both the flash rate and the time left for MISO to return."""
    # Pin spi-max-frequency from flash@0 in both VCU118 device trees.
    # U-Boot's test_spi_select_speed_mode_and_timeout requests this rate.
    assert max_hz == 20_000_000
    assert cpu_hz <= sck_clocks * max_hz
    # boards/vcu118/constr/vcu118.xdc, runtime mode-0 SPI. Round up the
    # two fabric paths, USRCCLKO, traces, tCLQV and DI to whole ns. The
    # MISO synchronizer consumes two cycles of the falling half-period.
    round_trip_ns = ceil(5.5 + 6.5 + 2 + 6 + 3.1 + 5.5)
    divider, remainder = divmod(sck_clocks, 2)
    assert not remainder and (divider - 2) * 10**9 >= round_trip_ns * cpu_hz


@cache
def boot_parameters(rom_hz: int, fsbl_hz: int) -> BootParameters:
    """Evaluate the boot headers with the clocks recorded by common.mk."""
    # Both fixtures use the stock scalar firmware, including when the
    # pin test runs that firmware at the slower vector clock.
    rtl = (ROOT / "boards/vcu118/vcu118_clock.sv").read_text()
    (default_hz,) = re.findall(r"parameter int unsigned CPU_CLK_HZ\s*=\s*([\d_]+)", rtl)
    assert rom_hz == fsbl_hz == SCALAR == int(default_hz)
    source = r"""
#include "dram.h"
#include "flash_boot.h"
#include <stdio.h>

int main(void)
{
    printf("%u %u %lu %lu %lu %llu\n", flash_spi_min_div(ROM_HZ), flash_spi_min_div(FSBL_HZ),
           DRAM_BASE_ADDR, DRAM_SIZE_BYTES, DRAM_BLOCK_BYTES, DRAM_PROBE_XOR);
    printf("%lu %u\n", DRAM_OPENSBI_ADDR, DRAM_OPENSBI_CLEAR_BYTES);
    printf("%lu %u\n", DRAM_UBOOT_ADDR, DRAM_UBOOT_CLEAR_BYTES);
    printf("%lu %u\n", DRAM_DTB_ADDR, DRAM_DTB_CLEAR_BYTES);
    printf("%u %u %u %zu %u\n", IMAGE_MAGIC_FROST, IMAGE_VERSION, FLASH_BOOT_BASE,
           sizeof(flash_image_hdr_t), FLASH_STAGE_CAPACITY);
    return 0;
}
"""
    with TemporaryDirectory() as directory:
        exe = Path(directory) / "parameters"
        subprocess.run(
            [
                "cc",
                "-I",
                ROOT / "sw/lib/include",
                "-I",
                ROOT / "sw/apps/fsbl",
                f"-DROM_HZ={rom_hz}",
                f"-DFSBL_HZ={fsbl_hz}",
                "-x",
                "c",
                "-",
                "-o",
                exe,
            ],
            input=source,
            text=True,
            check=True,
            timeout=30,
        )
        values = subprocess.check_output([exe], text=True, timeout=5)
    layout, *regions, header = [
        tuple(map(int, line.split())) for line in values.splitlines()
    ]
    assert packer.STAGE_CAPACITY == SLOT - HEADER_SIZE
    assert header == (
        packer.IMAGE_MAGIC_FROST,
        packer.IMAGE_VERSION,
        FLASH_BASE,
        HEADER_SIZE,
        SLOT - HEADER_SIZE,
    )
    rom_div, fsbl_div, base, size, block, pattern = layout
    # The SPI control register in soc_top.sv holds spi_clk_div_q in bits 15:8.
    assert 0 < rom_div == fsbl_div <= 255
    assert base == OPENSBI and size > block > 0
    assert block.bit_count() == size.bit_count() == 1
    linker = (ROOT / "sw/apps/fsbl/link.ld").read_text()
    ((origin, mib),) = re.findall(
        r"^\s*DDR\s+\(rwx\)\s*:\s*ORIGIN\s*=\s*(0x\w+),\s*LENGTH\s*=\s*(\d+)M\b",
        linker,
        re.M,
    )
    assert (base, size) == (int(origin, 0), int(mib) << 20)
    # Pin the data-bus test from the original FSBL (8157cd27c,
    # dram_init_and_verify) independently of the shared firmware header.
    assert pattern == 0xA5A55A5AF00DCAFE
    scrub = tuple((addr, length) for addr, length in regions)
    assert tuple(start for start, _ in scrub) == (OPENSBI, UBOOT, DTB)
    # Keep the original boot-chain SCRUB contract (b3866bd33) for
    # OpenSBI. Its zeroed prefix is smaller than its flash partition.
    # U-Boot must cover a complete packer slot and its linked text up
    # to the initial stack. The DTB needs its full packer capacity.
    # dram_zero_region writes whole uint64_t values.
    config = (ROOT / "sw/uboot/configs/frost_vcu118_defconfig").read_text()
    (text,) = re.findall(r"^CONFIG_TEXT_BASE=(0x\w+)$", config, re.M)
    (stack,) = re.findall(r"^CONFIG_CUSTOM_SYS_INIT_SP_ADDR=(0x\w+)$", config, re.M)
    assert int(text, 0) == UBOOT < int(stack, 0)
    minimums = (256 * 1024, max(SLOT, int(stack, 0) - UBOOT), packer.DTB_CAPACITY)
    limits = (UBOOT, DTB, base + size)
    for (start, length), minimum, limit in zip(scrub, minimums, limits, strict=True):
        assert start % 8 == length % 8 == 0
        assert length >= minimum, (hex(start), length, minimum)
        assert base <= start < start + length <= limit
    # The FSBL tags the base and each address bit above the block offset,
    # then clears the same doublewords in the same order.
    addresses = [
        base,
        *(
            base + (1 << bit)
            for bit in range(block.bit_length() - 1, size.bit_length() - 1)
        ),
    ]
    probes = tuple((addr, pattern ^ addr) for addr in addresses) + tuple(
        (addr, 0) for addr in addresses
    )
    # The final block has multiple offset bits set and survives both passes.
    marker = base + size - block
    assert marker not in addresses
    assert all(
        marker + block <= start or start + length <= marker for start, length in scrub
    )
    return BootParameters(2 * rom_div, size, block, probes, scrub, marker)


def board_dtb(dtb: Path, params: BootParameters, *, vector: bool) -> int:
    """Compile the tree used in the image and check the board assumptions."""
    source = ROOT / (
        "boards/vcu118/dts/frost_vcu118_vector.dts"
        if vector
        else "boards/vcu118/dts/frost_vcu118.dts"
    )
    subprocess.run(["dtc", "-q", "-o", dtb, source], check=True, timeout=15)

    def cells(node: str, prop: str) -> list[int]:
        value = subprocess.check_output(
            ["fdtget", "-t", "u", dtb, node, prop], text=True, timeout=5
        )
        return [int(word) for word in value.split()]

    assert cells(f"/memory@{OPENSBI:x}", "reg") == [0, OPENSBI, 0, params.size]
    assert cells("/cpus/cpu@0", "riscv,cbom-block-size") == [params.block]
    cpu_hz = VECTOR if vector else SCALAR
    spi = "/soc@0/spi@40023000"
    assert cells("/cpus", "timebase-frequency") == [cpu_hz]
    assert cells(spi, "clock-frequency") == [cpu_hz]
    (max_hz,) = cells(spi + "/flash@0", "spi-max-frequency")
    check_spi_clock(cpu_hz, params.sck_clocks, max_hz)
    return max_hz


@dataclass(frozen=True)
class Branch:
    """Identify a comparison and its two source registers in the FSBL."""

    pc: int
    rs1: int
    rs2: int


@dataclass(frozen=True)
class Image:
    """Freeze the packed bytes and the independent inputs before driving reset."""

    flash: bytes
    payloads: tuple[bytes, ...]
    max_hz: int
    params: BootParameters
    copy_pc: int
    fence_pc: int
    crc_load_pc: int
    crc_branch: Branch
    bounds_branch: Branch

    def corrupt(self, fault: str) -> "Image":
        """Change only the expected CRC or the first out-of-bounds length."""
        data = bytearray(self.flash)
        if fault == "crc":
            assert any(self.payloads[1])
            data[SLOT + 16] ^= 1
        else:
            assert fault == "bounds"
            struct.pack_into("<I", data, SLOT + 12, SLOT - HEADER_SIZE + 1)
        return replace(self, flash=bytes(data))


def _hash(data: bytes) -> int:
    value = 2166136261
    for byte in data:
        value = (value ^ byte) * 16777619 & 0xFFFFFFFF
    return value


def _link(work: Path, name: str, address: int, **constants: int) -> Path:
    elf = work / f"{name}.elf"
    binary = elf.with_suffix(".bin")
    subprocess.run(
        [
            CROSS + "gcc",
            "-march=rv64im_zbb_zicbom",
            "-mabi=lp64",
            "-nostdlib",
            "-static",
            "-no-pie",
            "-Wl,--build-id=none",
            f"-Wl,-Ttext={address:#x}",
            *(f"-D{k}={v}" for k, v in constants.items()),
            Path(__file__).with_name("vcu118") / f"{name}.S",
            "-o",
            elf,
        ],
        check=True,
    )
    subprocess.run([CROSS + "objcopy", "-O", "binary", elf, binary], check=True)
    return binary


def _fsbl_pcs(elf: Path) -> tuple[int, int, int, Branch, Branch]:
    """Find the copy, fence, CRC load and both comparisons in the built FSBL."""
    listing = subprocess.check_output(
        [CROSS + "objdump", "-d", "--disassemble=load_and_verify_flash_image", elf],
        text=True,
    )
    ops = []
    branches = {}
    for addr, code, op in re.findall(
        r"^\s*([0-9a-f]+):\s+([0-9a-f]+)\s+(\S+)", listing, re.M
    ):
        pc = int(addr, 16)
        ops.append((pc, op))
        if op in {"bltu", "beq", "bne"}:
            insn = int(code, 16)
            branches[pc] = Branch(pc, (insn >> 15) & 31, (insn >> 20) & 31)
    # The copy advances its destination before storing the received word.
    (store,) = re.findall(r"^\s*([0-9a-f]+):\s+\w+\s+sw\s+\w+,-4\(\w+\)", listing, re.M)
    (fence,) = [pc for pc, op in ops if op == "fence"]
    (load,) = [pc for pc, op in ops if pc > fence and op == "lbu"]
    (invert,) = [pc for pc, op in ops if pc > load and op == "not"]
    compare = next(pc for pc, op in ops if pc > invert and op in {"beq", "bne"})
    assert int(store, 16) < fence < load < compare
    (bounds,) = [pc for pc, op in ops if pc < fence and op == "bltu"]
    return int(store, 16), fence, load, branches[compare], branches[bounds]


@cache
def build_image(signature: bool = False, *, vector: bool = False) -> Image:
    """Build the stock FSBL or a short programming pattern and pack all four slots."""
    with TemporaryDirectory() as directory:
        work = Path(directory)
        elf = work / "fsbl.elf"
        binary = work / "fsbl.bin"
        # Parallel workers also need private make dependencies and build flags.
        subprocess.run(
            [
                "make",
                "-s",
                "MEM_CONFIG=bram",
                f"EXECUTABLE_ELF_FILE={elf}",
                f"RAW_BINARY_FILE={binary}",
                f"BUILD_CONFIG_FILE={work / '.frost-build-config.bin'}",
                f"DEPENDENCY_FILE={work / '.frost-deps.o'}",
                binary,
            ],
            cwd=ROOT / "sw/apps/fsbl",
            check=True,
        )
        params = boot_parameters(
            build_clock(ROOT / "sw/apps/bootrom/.frost-build-config.bin"),
            build_clock(work / ".frost-build-config.bin"),
        )
        fsbl = _link(work, "signature", FSBL) if signature else binary
        dtb = work / "vcu118-boot.dtb"
        max_hz = board_dtb(dtb, params, vector=vector)
        uboot = _link(
            work, "uboot", UBOOT, MARKER=params.marker, KEEP=KEEP, POISON=POISON
        )
        firmware = _link(
            work,
            "opensbi",
            OPENSBI,
            DTB_SIZE=dtb.stat().st_size,
            DTB_HASH=_hash(dtb.read_bytes()),
            UBOOT_SIZE=uboot.stat().st_size,
            UBOOT_HASH=_hash(uboot.read_bytes()),
        )
        out = work / "flash.bin"
        subprocess.run(
            [
                sys.executable,
                ROOT / "fpga/flash/make_flash_image.py",
                "--no-rvy-hybrid",
                *(["--vector"] if vector else []),
                "--output",
                out,
                "--fsbl",
                fsbl,
                "--opensbi",
                firmware,
                "--dtb",
                dtb,
                "--uboot",
                uboot,
            ],
            check=True,
        )
        flash = out.read_bytes()
        payloads = tuple(p.read_bytes() for p in (fsbl, firmware, dtb, uboot))
        for index, (addr, data) in enumerate(
            zip((FSBL, OPENSBI, DTB, UBOOT), payloads)
        ):
            offset = index * SLOT
            assert struct.unpack_from("<8I", flash, offset) == (
                packer.IMAGE_MAGIC_FROST,
                packer.IMAGE_VERSION,
                addr,
                len(data),
                zlib.crc32(data),
                addr,
                0,
                0,
            )
            assert (
                flash[offset + HEADER_SIZE : offset + HEADER_SIZE + len(data)] == data
            )
        if signature:
            words = list(struct.iter_unpack("<I", payloads[0]))
            assert len(set(words)) == len(words) and len(words) % 2 == 0
        return Image(flash, payloads, max_hz, params, *_fsbl_pcs(elf))


class SpiNor:
    """Mode 0, MSB first, normal post-configuration state, persistent across SYSRESET."""

    def __init__(self, dut: Any, image: Image, period_ps: int) -> None:
        """Keep pin transcripts separate from the CPU's received bytes."""
        self.dut = dut
        self.image = image
        self.period_ps = period_ps
        self.four_byte = False
        self.periods: set[int] = set()
        self.frames: list[tuple[bytes, bytes]] = []
        self.high = bytearray()
        self.tx = bytearray()
        self.rx = bytearray()
        self.received: deque[int] = deque()
        self.reply = 0xFF
        self.bits = 0
        self.address = 0

    def restart(self) -> None:
        """Keep NOR state and contents, starting a fresh pin log at SYSRESET."""
        assert self.four_byte and not self.tx and not self.bits and not self.received
        self.frames.clear()
        self.periods.clear()
        self.high.clear()

    async def select(self) -> None:
        """End a command exactly at CS# release, including any ignored commands."""
        while True:
            await ValueChange(self.dut.o_spi_cs_n)
            assert not self.bits and not self.dut.o_spi_sck.value
            if not self.frames:
                assert self.high == b"\xff\xff", "missing deselected startup clocks"
            if self.dut.o_spi_cs_n.value:
                assert self.tx
                if self.tx == b"\xb7":
                    self.four_byte = True
                self.frames.append((bytes(self.tx), bytes(self.rx)))
                self.tx.clear()
                self.rx.clear()
                self.reply = 0xFF
                self.dut.i_spi_miso.value = 1

    def _next_byte(self) -> int:
        if not self.tx:
            return 255
        cmd = self.tx[0]
        if cmd == 0x9F and len(self.tx) <= len(JEDEC):
            return JEDEC[len(self.tx) - 1]
        if cmd == 0x13 and len(self.tx) >= 5:
            if len(self.tx) == 5:
                self.address = int.from_bytes(self.tx[1:5], "big")
                cocotb.log.info("SPI read %s", self.tx.hex(" "))
            offset = self.address - FLASH_BASE + len(self.tx) - 5
            if 0 <= offset < len(self.image.flash):
                return self.image.flash[offset]
        if len(self.tx) == 1 and cmd not in (0xB7, 0x13, 0x9F):
            cocotb.log.info("Ignoring SPI command %02x", cmd)
        return 255

    async def clock(self) -> None:
        """Sample both wires on rising edges and advance MISO on falling edges."""
        dut = self.dut
        tx = rx = 0
        previous = 0
        while True:
            await RisingEdge(dut.o_spi_sck)
            now = int(get_sim_time(unit="ps"))
            if self.bits:
                self.periods.add(now - previous)
            previous = now
            tx = (tx << 1) | int(dut.o_spi_mosi.value)
            rx = (rx << 1) | int(dut.i_spi_miso.value)
            self.bits += 1
            await FallingEdge(dut.o_spi_sck)
            if self.bits == 8:
                if dut.o_spi_cs_n.value:
                    self.high.append(tx)
                    assert not self.frames and len(self.high) <= 2
                else:
                    self.tx.append(tx)
                    self.rx.append(rx)
                self.received.append(rx)
                self.reply = self._next_byte()
                self.bits = tx = rx = 0
            dut.i_spi_miso.value = (self.reply >> (7 - self.bits)) & 1

    def check_period(self) -> None:
        """Compare every measured intra-byte period with the firmware divider."""
        expected = self.image.params.sck_clocks * self.period_ps
        assert self.periods == {expected}, (self.periods, expected)

    def check_start(self, cpu_hz: int) -> None:
        """Check all startup framing, pin data and the measured intra-byte SCK."""
        assert self.high == b"\xff\xff"
        assert [tx for tx, _ in self.frames[:3]] == [b"\xff", b"\x9f\0\0\0", b"\xb7"]
        assert self.frames[1][1] == b"\xff" + JEDEC and self.four_byte
        assert self.frames[3][0] == b"\x13" + FLASH_BASE.to_bytes(4, "big") + bytes(
            HEADER_SIZE
        )
        assert self.frames[3][1] == b"\xff" * 5 + self.image.flash[:HEADER_SIZE]
        assert self.tx == b"\x13" + (FLASH_BASE + HEADER_SIZE).to_bytes(
            4, "big"
        ) + bytes(4)
        assert self.rx == b"\xff" * 5 + self.image.payloads[0][:4]
        self.check_period()
        (period,) = self.periods
        assert 10**12 <= self.image.max_hz * period
        check_spi_clock(cpu_hz, self.image.params.sck_clocks, self.image.max_hz)
        cocotb.log.info(
            "CPU %d Hz, SCK period %d ps (%.3f MHz), limit %d Hz, CS high %s, selected %s, ID %s, header %s",
            cpu_hz,
            period,
            1e6 / period,
            self.image.max_hz,
            self.high.hex(" "),
            [tx[:5].hex(" ") for tx, _ in self.frames[:4]],
            JEDEC.hex(" "),
            self.frames[3][1][5:].hex(),
        )
