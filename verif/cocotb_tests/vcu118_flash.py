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
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, ValueChange
from cocotb.utils import get_sim_time

ROOT = Path(__file__).resolve().parents[2]
CROSS = os.environ.get("RISCV_PREFIX", "riscv64-linux-")
FLASH_BASE = 0x04000000
SLOT = 0x100000
FSBL, OPENSBI, DTB, UBOOT = 0x4000, 0x80000000, 0x82200000, 0x80200000
MARKER, KEEP, POISON = 0x88000000, 0x4B454550, 0xDEADBEEF
# Micron MT25QU01GBBB, Device ID Data, table 18 (1.8 V, 1 Gb).
JEDEC = bytes.fromhex("20 bb 21")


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
            struct.pack_into("<I", data, SLOT + 12, SLOT - 32 + 1)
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
        fsbl = _link(work, "signature", FSBL) if signature else binary
        dts = (
            "boards/vcu118/dts/frost_vcu118_vector.dts"
            if vector
            else "boards/vcu118/dts/frost_vcu118.dts"
        )
        dtb = work / "vcu118-boot.dtb"
        subprocess.run(
            [
                "dtc",
                "-q",
                "-I",
                "dts",
                "-O",
                "dtb",
                "-o",
                dtb,
                ROOT / dts,
            ],
            check=True,
        )
        max_hz = int(
            subprocess.check_output(
                ["fdtget", dtb, "/soc@0/spi@40023000/flash@0", "spi-max-frequency"]
            )
        )
        uboot = _link(work, "uboot", UBOOT, MARKER=MARKER, KEEP=KEEP, POISON=POISON)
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
                0x54535246,
                1,
                addr,
                len(data),
                zlib.crc32(data),
                addr,
                0,
                0,
            )
            assert flash[offset + 32 : offset + 32 + len(data)] == data
        if signature:
            words = list(struct.iter_unpack("<I", payloads[0]))
            assert len(set(words)) == len(words) and len(words) % 2 == 0
        return Image(flash, payloads, max_hz, *_fsbl_pcs(elf))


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

    def check_start(self, cpu_hz: int) -> None:
        """Check all startup framing, pin data and the measured intra-byte SCK."""
        assert self.high == b"\xff\xff"
        assert [tx for tx, _ in self.frames[:3]] == [b"\xff", b"\x9f\0\0\0", b"\xb7"]
        assert self.frames[1][1] == b"\xff" + JEDEC and self.four_byte
        assert self.frames[3][0] == bytes.fromhex("13 04 00 00 00") + bytes(32)
        assert self.frames[3][1] == b"\xff" * 5 + self.image.flash[:32]
        assert self.tx == bytes.fromhex("13 04 00 00 20") + bytes(4)
        assert self.rx == b"\xff" * 5 + self.image.payloads[0][:4]
        assert self.periods == {12 * self.period_ps}, self.periods
        (period,) = self.periods
        assert 10**12 <= self.image.max_hz * period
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
