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

"""ELF, wire format and observation helpers for the RVA23 userspace programs."""

from __future__ import annotations

import importlib
import os
import struct
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BASE = 0x1C000
CAPACITY = 32768
ALIAS = 1 << 32
POISON = 0xA5A5A5A5A5A5A5A5
# Physical pages the parcel publication suite writes, one entry per page. Table pages first.
PUBLISH_PAGES = (
    *(0x81000000 + i * 4096 for i in range(5)),
    0x81100000,  # interior code page
    0x83FFF000,  # last page of the 64 MiB backing
    0x81102000,
    0x81103000,
    0x81104000,  # split instruction, first page
    0x81105000,  # split instruction, second page
    0x81106000,  # cache blocks
    0x81107000,  # successor guard of the page-end block
    0x81108000,  # PBMT page
    0x81109000,  # doorbell payload
    0x8110A000,  # doorbell flag
    0x81113000,  # result page
    0x81200000,  # staged DMA images
    0x81201000,  # coherent readback buffer
    0x81403000,  # data page of the 2 MiB leaf
    0x81404000,  # data page of the 1 GiB leaf
)
HEADER = struct.Struct("<8I")
RECORD = struct.Struct("<4I")
TRAILER = struct.Struct("<2I")
# Physical pages the DMA progress suite writes: harness tables, then one entry per page.
PROGRESS_PAGES = (
    *(0x81000000 + i * 4096 for i in range(5)),
    0x81102000,  # private page
    0x81104000,  # flag page the alias starts on
    0x81105000,  # flag page the alias is retargeted to
    0x81106000,  # payload page
    0x81108000,  # LR/SC page named by the invalid leaf
    0x81109000,  # LR/SC page the repair installs
    0x8110A000,  # guard page
    0x81113000,  # result page
)


SUITES = {
    "rva23_u_exec": 0,
    "rva23_u_state": 1,
    "rva23_u_mem": 2,
    "rva23_u_edge": 3,
    "walk_epoch_cross": 6,
    "parcel_publish_16_32": 4,
    "rva23_dma_progress": 5,
    "operand_retirement": 7,
}
# Checker module for a suite whose program directory has a different name.
MODULES = {
    "parcel_publish_16_32": "rva23_publish",
    "walk_epoch_cross": "rva23_walk_epoch",
    "operand_retirement": "rva23_retirement",
}
# Slices a suite defines. Slice 0 is the bounded ordinary-CI selection.
SLICES: dict[str, tuple[str, ...]] = {
    "walk_epoch_cross": ("0", "1", "2", "3"),
    "parcel_publish_16_32": ("0", "1", "2", "3"),
    "rva23_dma_progress": ("0", "1", "2", "3"),
    "operand_retirement": ("0",),
}


def program(name: str) -> Any:
    """Resolve a checker only after looking up its fixed suite number."""
    assert name in SUITES
    return importlib.import_module(f"cocotb_tests.{MODULES.get(name, name)}")


def check_profile(args: Sequence[str]) -> None:
    """Reject overrides that change the measured model or omit assertion checks."""
    required = (
        "-GVECTOR=1",
        "-GVLEN=256",
        "-GVECTOR_ADVERTISE=1",
        "-GMISALIGNED_HW=1",
        "-GENABLE_CACHED_TIER=1",
        "--assert",
    )
    assert not any("FROST_WIDE_DDR_TEST" in a for a in args), "backing"
    args = [
        a.replace(
            "+define+FROST_DDR_CAPACITY_LOG2_BYTES", "-DFROST_DDR_CAPACITY_LOG2_BYTES"
        )
        for a in args
    ]
    effective = {arg.partition("=")[0]: arg for arg in args}
    for arg in required:
        assert effective.get(arg.partition("=")[0]) == arg, f"missing setting {arg}"
        assert sum(a.partition("=")[0] == arg.partition("=")[0] for a in args) == 1, (
            f"duplicate {arg}"
        )
    for key, value in (
        ("-DFROST_DDR_CAPACITY_LOG2_BYTES", "30"),
        ("-GDDR_MODEL_BYTES", "67108864"),
    ):
        found = [a for a in args if a.partition("=")[0] == key]
        assert not found or found == [f"{key}={value}"], "backing"
    assert "--no-assert" not in args and "--noassert" not in args
    assert (
        effective.get("-GDDR_MODEL_BYTES", "-GDDR_MODEL_BYTES=67108864")
        == "-GDDR_MODEL_BYTES=67108864"
    ), "backing"


def select_suite(app: str | None, selector: str | None, slice_id: str) -> bool:
    """Reject ambiguous selectors, including one attached to a different ELF."""
    if app in SUITES or selector is not None:
        assert selector == app and app in SUITES, f"suite {selector!r}, image {app!r}"
        assert slice_id in SLICES.get(app, ("0",)), f"unknown {app} slice {slice_id!r}"
        return True
    return False


@dataclass(frozen=True)
class Layout:
    """One mandatory record, with a size supplied by the independent checker."""

    case: int
    phase: int
    payload: int

    @property
    def size(self) -> int:
        """Include the header and trailing alignment bytes."""
        return RECORD.size + ((self.payload + 7) & ~7)


def total_bytes(layout: Sequence[Layout]) -> int:
    """Budget the entire selection before starting the program."""
    assert layout and len({(r.case, r.phase) for r in layout}) == len(layout)
    size = HEADER.size + sum(r.size for r in layout) + TRAILER.size
    assert size <= CAPACITY, f"signature needs {size} bytes"
    return size


def parse(
    raw: bytes, suite: int, slice_id: int, layout: Sequence[Layout]
) -> list[bytes]:
    """Accept exactly the wire image for this selection, without following DUT lengths."""
    size = total_bytes(layout)
    assert len(raw) == size, f"signature size {len(raw)} != {size}"
    expected = (0x52564132, 1, suite, slice_id, len(layout), size, 0, 0)
    assert HEADER.unpack_from(raw) == expected, (
        f"header {HEADER.unpack_from(raw)} != {expected}"
    )
    offset = HEADER.size
    records = []
    for ordinal, entry in enumerate(layout):
        key = f"{entry.case}/{entry.phase}"
        assert offset + entry.size <= size - TRAILER.size, f"{key} bounds"
        assert RECORD.unpack_from(raw, offset) == (
            entry.case,
            entry.phase,
            entry.size,
            ordinal,
        ), f"{key} record"
        first = offset + RECORD.size
        offset += entry.size
        records.append(raw[first : first + entry.payload])
        assert not any(raw[first + entry.payload : offset]), f"{key} padding"
    assert TRAILER.unpack_from(raw, offset) == (0xFFFFFFFF ^ len(layout), 0x454E4421), (
        "trailer"
    )
    return records


class Image:
    """Read RV64 ELF load segments and named symbols without disassembly aliases."""

    def __init__(self, path: Path, prefix: str | None = None) -> None:
        """Check the ABI and load the file-backed executable intervals."""
        prefix = prefix or os.environ.get("RISCV_PREFIX", "riscv64-linux-")
        self.path = path
        data = path.read_bytes()
        assert (
            data[:6] == b"\x7fELF\x02\x01"
            and struct.unpack_from("<H", data, 18)[0] == 243
        ), "RV64 ELF"
        assert struct.unpack_from("<I", data, 48)[0] & 6 == 4, "double-float ABI"
        start = struct.unpack_from("<Q", data, 32)[0]
        step, count = struct.unpack_from("<HH", data, 54)
        self.code: list[tuple[int, bytes]] = []
        self.regions: list[tuple[int, int]] = []
        for n in range(count):
            kind, flags, off, va, pa, length, mem, _ = struct.unpack_from(
                "<II6Q", data, start + n * step
            )
            if kind != 1:
                continue
            assert length <= mem and off + length <= len(data), "load size"
            self.regions.extend(((va, va + mem), (pa, pa + length)))
            if flags & 1:
                self.code.append((va, data[off : off + length]))
        assert self.code, "executable segment"
        lines = subprocess.check_output(
            [prefix + "nm", "--defined-only", str(path)], timeout=15, text=True
        )
        self.pc = {
            name: int(addr, 16)
            for line in lines.splitlines()
            if len(fields := line.split()) == 3
            for addr, kind, name in [fields]
            if kind in "ABDTtR"
        }

    def check_map(self, suite: int = 0, slice_id: int = 0) -> None:
        """Check boot, load, zero-fill, stack, tables, guards and U text disjointness."""
        for lo, hi in self.regions:
            assert (
                hi <= (0x1B000 if suite == 2 else BASE)
                or 0x80000000 <= lo <= hi <= 0x81000000
            ), f"mapping {lo:#x}..{hi:#x}"
        if suite:
            assert (
                self.pc["rva23_suite"] == suite and self.pc["rva23_slice"] == slice_id
            )
            scratch = [
                0x81000000 + 65536 * j + i * 4096
                for j in range(3 if suite == 1 else 1)
                for i in range(5)
            ]
            scratch += [
                0x81100000 + i * 4096 for i in (0, 9, 18, 19, 20, 21, 22, 32, 33)
            ]
            scratch += [0x81200000, 0x81210000, 0x81211000, 0x81212000]
            if suite == 1:
                scratch += [
                    pa + j * 0x40000 for j in (1, 2) for pa in (0x81100000, 0x81113000)
                ]
            if suite == 6:
                from cocotb_tests.rva23_walk_epoch import PAGES

                scratch = [*PAGES]
            if suite == 4:
                scratch = [*PUBLISH_PAGES]
            if suite == 5:
                scratch = [*PROGRESS_PAGES]
            assert len(scratch) == len(set(scratch))
            assert all(0x81000000 <= pa < 0x84000000 for pa in scratch)
        stack = self.pc["_end_of_stack"]
        assert stack == 0x40000 and BASE + CAPACITY <= stack - 112 * 1024
        begin, end = self.pc["u_begin"], self.pc["u_end"]
        assert (
            begin < end and not (begin | end) & 4095 and begin >> 21 == (end - 1) >> 21
        )
        assert all(
            not begin <= self.pc[k] < end for k in ("m_vector", "s_vector", "return_m")
        )
        assert not (self.pc["m_vector"] | self.pc["s_vector"]) & 3

    def read(self, address: int, count: int) -> bytes:
        """Refuse BSS, non-executable data and partial parcels."""
        for start, code in self.code:
            if start <= address and address + count <= start + len(code):
                return code[address - start : address - start + count]
        raise AssertionError(f"no code at {address:#x} + {count}")

    def instruction(self, name: str) -> int:
        """Use the low bits of the first parcel to distinguish lengths."""
        address = self.pc[name]
        length = 4 if self.read(address, 2)[0] & 3 == 3 else 2
        return int.from_bytes(self.read(address, length), "little")


@dataclass
class Events:
    """Per-invocation observations, closed by the S-to-M ECALL."""

    retired: dict[str, list[tuple[int, int | None]]] = field(default_factory=dict)
    traps: list[tuple[int, int]] = field(default_factory=list)
    dual: int = 0
    flush: int = 0


class Monitor:
    """Sample a fixed set of CPU handles at the real-program observation phase."""

    def __init__(
        self,
        dut: Any,
        clk: Any,
        image: Image,
        size: int,
        read: Callable[[Any, int, int], list[int]],
    ) -> None:
        """Resolve both aliases and the low-BRAM reader before reset release."""
        self.dut, self.clk, self.image, self.size, self.read = (
            dut,
            clk,
            image,
            size,
            read,
        )
        self.labels = {
            pc + offset: name.removeprefix("site_")
            for name, pc in image.pc.items()
            if name.startswith("site_")
            and name not in ("site_26", "site_28", "site_29")
            for offset in (0, ALIAS)
        }
        self.labels[0x40002000] = "published"
        self.stop = False
        self.clear()

    def clear(self) -> None:
        """Discard every witness on reset, including the previous trailer check."""
        self.events: list[Events] = []
        self.current = Events()
        self.fresh = False
        self.cycles = 0

    async def run(self) -> None:
        """Follow only declared sites and traps, bounding evidence even on a loop."""
        from cocotb.triggers import ReadOnly, RisingEdge

        cpu = self.dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
        slots = (
            (
                cpu.dbg_commit_valid,
                cpu.dbg_commit_pc,
                cpu.dbg_commit_dest_valid,
                cpu.dbg_commit_value,
            ),
            (
                cpu.dbg_commit_2_valid,
                cpu.dbg_commit_2_pc,
                cpu.dbg_commit_2_dest_valid,
                cpu.dbg_commit_2_value,
            ),
        )
        while not self.stop:
            await RisingEdge(self.clk)
            await ReadOnly()
            if not int(self.dut.i_rst_n.value):
                self.clear()
                continue
            self.cycles += 1
            event = self.current
            event.flush += int(cpu.flush_pipeline.value)
            dual = bool(slots[0][0].value) and bool(slots[1][0].value)
            for slot, (valid, pc, dest, value) in enumerate(slots):
                if not int(valid.value):
                    continue
                address = int(pc.value)
                label = self.labels.get(address)
                if label is None:
                    continue
                if not self.fresh:
                    self.check_fresh()
                if address < ALIAS and label != "published":
                    label = "S" + label
                bucket = event.retired.setdefault(label, [])
                assert len(bucket) < 65, f"repeated {label}"
                bucket.append((slot, int(value.value) if int(dest.value) else None))
                event.dual += int(dual)
            if int(cpu.dbg_trap_taken_raw.value):
                cause = int(cpu.dbg_trap_cause_internal.value)
                pc = int(cpu.dbg_trap_pc_internal.value)
                if cause == 24:  # internal replay, without a CSR trap
                    continue
                assert len(self.events) < 256 and len(event.traps) < 5, (
                    f"unexpected trap {pc:#x}/{cause}"
                )
                event.traps.append((pc, cause))
                if cause == 9:
                    self.events.append(event)
                    self.current = Events()

    def check_fresh(self) -> None:
        """Require evidence of poison at the first U site of this boot."""
        words = self.read(self.dut, BASE + self.size - 8, 2)
        assert words == [0xA5A5A5A5] * 2, "old boot trailer"
        self.fresh = True

    def snapshot(self) -> bytes:
        """Read exactly the independently budgeted payload."""
        assert self.fresh and not self.current.traps, "incomplete boot"
        words = self.read(self.dut, BASE, self.size // 4)
        return struct.pack(f"<{len(words)}I", *words)
