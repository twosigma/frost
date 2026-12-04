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

"""Memory capture addresses, priming sequences and scalar dependency graphs.

These describe the C kernels without changing calibration parameters. A DMA
case also supplies its transfer schedule; replay requires a DMA-capable home.
Instruction replay of the saved executable is the instruction-exact reference.
Periodic firmware checkpoints are not represented by these scalar operation
graphs; periodic predictions must replay the saved executable and its handler.
"""

from dataclasses import dataclass
from typing import Any


SEED = 0x13579BD


def random32(x: int) -> int:
    """Apply the C unsigned xorshift sequence."""
    x ^= (x << 13) & 0xFFFFFFFF
    x ^= x >> 17
    return (x ^ (x << 5)) & 0xFFFFFFFF


def address(value: int, shift: int) -> int:
    """Relocate a physical address without scaling line or sector sizes."""
    if not 0 <= shift <= 3:
        raise ValueError("capture shift must be 0..3")
    return 0x80000000 + ((value - 0x80000000) >> shift)


@dataclass(frozen=True)
class Capture:
    """A single window and the state preparation needed before it."""

    name: str
    kind: str
    src: int
    dst: int = 0
    size: int = 512 << 10
    dirty: bool = False
    half: int = 0
    dma: str = ""


COPY_CAPTURES = (
    Capture("copy_clean", "copy", 0x91000000, 0x93000000),
    Capture("copy_dirty", "copy", 0x92000000, 0x94000000, dirty=True),
    Capture("write_clean", "write", 0, 0x99000000),
    Capture("write_dirty", "write", 0, 0x9A000000, dirty=True),
    Capture("read_clean", "read", 0x9C000000),
    Capture("read_dirty", "read", 0x9D000000, dirty=True),
    *(
        Capture(f"{name}_h{half + 1}", kind, src, dst, 4 << 20, half=half, dma=dma)
        for name, kind, src, dst, dma in (
            ("copy_steady", "copy", 0x95000000, 0x97000000, ""),
            ("copy_offset", "copy", 0x96000000, 0x98090000, ""),
            ("write_steady", "write", 0, 0x9B000000, ""),
            ("read_steady", "read", 0x9E000000, 0, ""),
            ("copy_dma", "copy", 0xA9000000, 0xAB000000, "continuous"),
            ("read_dma", "read", 0xAD000000, 0, "continuous"),
            ("copy_dmap", "copy", 0xB0000000, 0xB2000000, "periodic"),
            ("read_dmap", "read", 0xB4000000, 0, "periodic"),
        )
        for half in range(2)
    ),
    Capture("chase_l2", "chase", 0x9F000000, size=1 << 20),
    Capture("chase_dram", "chase", 0xA0000000, size=64 << 20),
    Capture("chase_dram_dirty", "chase", 0xA4000000, size=64 << 20, dirty=True),
    *(
        Capture(
            f"stride{stride}{suffix}", f"stride{stride}", base, size=4 << 20, dma=dma
        )
        for suffix, base, dma in (
            ("", 0xBC000000, ""),
            ("_dma", 0xB8000000, "continuous"),
            ("_dmap", 0xBA000000, "periodic"),
        )
        for stride in (16, 32)
    ),
)
DRAM_CAPTURES = (
    Capture("row_hits", "rows", 0xAF000000),
    Capture("row_conflicts", "conflicts", 0x88000000),
    Capture("refresh_samples", "sampled", 0x84000000, size=64 << 20),
    Capture("seven_banks", "banks", 0x82000000),
    Capture("one_bank", "bank", 0x82000000),
)
CAPTURES = {c.name: c for c in (*COPY_CAPTURES, *DRAM_CAPTURES)}


def permutation(shift: int) -> list[int]:
    """Reproduce the 8 KiB table's Fisher-Yates initialization."""
    rows = list(range(2048 >> shift))
    x = SEED
    for i in range(len(rows) - 1, 0, -1):
        x = random32(x)
        j = x % (i + 1)
        rows[i], rows[j] = rows[j], rows[i]
    return rows


def row_address(base: int, row: int, column: int, bank: int = 0) -> int:
    """Encode row, high column and the eight bank selectors."""
    return base + (row << 16) + (column << 9) + bank * 64


def load_addresses(name: str, shift: int = 0) -> list[int]:
    """Return the C kernel's load sequence, including its row-column passes."""
    c = CAPTURES[name]
    base = address(c.src, shift) if c.src else 0
    size = c.size >> shift
    base += c.half * size
    hops = 16384 >> shift
    if c.kind in {"chase", "sampled"}:
        x, result = SEED, []
        for _ in range(hops):
            result.append(base + (x & (size // 8 - 1)) * 8)
            x = random32(x)
        return result
    if c.kind in {"rows", "conflicts"}:
        rows = permutation(shift)
        return [
            row_address(
                base,
                rows[i % len(rows)] if c.kind == "conflicts" else i // 128,
                ((i % len(rows) + i // len(rows)) & 127)
                if c.kind == "conflicts"
                else i & 127,
            )
            for i in range(hops)
        ]
    if c.kind in {"banks", "bank"}:
        return [
            row_address(
                base,
                (group % (32 >> shift)) * 7 + lane,
                (group // (32 >> shift) + lane) & 127,
                0 if c.kind == "bank" else lane,
            )
            for group in range(hops // 7)
            for lane in range(7)
        ]
    if c.kind == "write":
        return []
    stride = int(c.kind[6:]) if c.kind.startswith("stride") else 8
    return list(range(base, base + size, stride))


def dma_schedule(
    name: str, shift: int = 0, length_shift: int = 0
) -> dict[str, Any] | None:
    """Describe one window's transfer, including its mandatory final drain."""
    c = CAPTURES[name]
    if c.dma == "continuous":
        if not 0 <= length_shift <= 3:
            raise ValueError("DMA length exceeds the reserved region")
        return {
            "kind": "fill",
            "dst": address(0x88000000, shift),
            "bytes": ((16 << 20) << length_shift) >> shift,
            "start": 0,
            "line_bytes": 32,
            "inflight": 1,
            "abort_at_window_end": True,
        }
    if c.dma == "periodic":
        return {
            "kind": "copy",
            "src": address(0xB6000000, shift),
            "dst": address(0xB7000000, shift),
            "bytes": 2048,
            "period": 131072,
            "start": 131072,
            "line_bytes": 32,
            "inflight": 1,
            "abort_at_window_end": True,
        }
    return None


def build_capture(builder: Any, name: str, shift: int = 0) -> list[Any]:
    """Emit the scalar memory operations and their data dependencies."""
    c = CAPTURES[name]
    size = c.size >> shift
    loads = load_addresses(name, shift)

    def emit(kind: str, addr: int | None = None, deps: tuple[int, ...] = ()) -> int:
        return builder.emit(kind, 0x1000 + (len(builder.ops) % 64) * 4, addr, deps)

    def alu(deps: tuple[int, ...], count: int = 1) -> int:
        op = emit("alu", deps=deps)
        for _ in range(count - 1):
            op = emit("alu", deps=(op,))
        return op

    index = emit("alu")
    accumulators = [emit("alu") for _ in range(4)]
    dependent = c.kind in {"chase", "sampled", "rows", "conflicts"}
    previous = index
    width = 1 if dependent else 7 if c.kind in {"bank", "banks"} else 4
    count = size // 8 if c.kind == "write" else len(loads)
    for start in range(0, count, width):
        group = []
        for lane in range(min(width, count - start)):
            i = start + lane
            addr_op = alu((previous if dependent else index,), 2)
            if c.kind == "write":
                emit(
                    "store",
                    address(c.dst, shift) + c.half * size + i * 8,
                    (addr_op, index),
                )
            else:
                loaded = emit("load", loads[i], (addr_op,))
                group.append((i, loaded))
                if dependent:
                    # Opaque AND-to-zero still depends on the returned word.
                    previous = alu(
                        (loaded, previous), 8 if c.kind in {"chase", "sampled"} else 1
                    )
                elif c.kind != "copy":
                    accumulators[lane % 4] = alu((loaded, accumulators[lane % 4]))
        if c.kind == "copy":
            for i, loaded in group:
                dst = address(c.dst, shift) + c.half * size + i * 8
                if name.startswith("copy_offset"):
                    dst += 64
                emit("store", dst, (loaded, index))
        index = alu((index,))
        emit("branch", deps=(index,))
    return builder.ops


@dataclass(frozen=True)
class PreparationPhase:
    """Execute these operations, then drain stores, fills and memory writes."""

    name: str
    operations: list[Any]
    drain_after: bool = True


def build_preparation(
    builder_factory: Any, name: str, shift: int = 0
) -> list[PreparationPhase]:
    """Return separate, drained phases; never concatenate them with the window.

    Each phase runs on the same cache hierarchy, preserving dirty/resident lines.
    After retiring its operations, wait for the SQ, L1 records, outstanding fills
    and DDR write responses. This represents the explicit quiescence poll and
    CSR readout between the C program's halves. Retirement alone is insufficient.
    Initialize copy data with its address XOR pattern before these phases.
    """
    c = CAPTURES[name]
    if c.half:
        first = name[:-1] + "1"
        return [
            *build_preparation(builder_factory, first, shift),
            PreparationPhase(first, build_capture(builder_factory(), first, shift)),
        ]
    builder = builder_factory()
    base = address(0x90400000 if c.dirty else 0x90000000, shift)
    for offset in range(0, (4 << 20) >> shift, 8):
        builder.emit(
            "store" if c.dirty else "load", 0x2000 + (offset % 64), base + offset
        )
    phases = [
        PreparationPhase("prime_dirty" if c.dirty else "prime_clean", builder.ops)
    ]
    if name == "chase_l2":
        phases.append(
            PreparationPhase("warm_l2", build_capture(builder_factory(), name, shift))
        )
    return phases
