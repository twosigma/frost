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

"""Shared verification constants and DUT signal paths.

To retarget the framework, set MEMORY_ADDRESS_WIDTH and MEMORY_SIZE_WORDS
for data memory, DUTSignalPaths for the hierarchy, and DEFAULT_* for test
length, coverage floor, clock period, and reset length.

Usage::

    >>> from config import MASK32
    >>> result = (value + immediate) & MASK32

    >>> from config import DUTSignalPaths
    >>> custom_paths = DUTSignalPaths(regfile_ram_rs1_path="my.path.here")
"""

import os
import re
from dataclasses import dataclass
from typing import Any, Final

# ============================================================================
# Memory Configuration
# ============================================================================

MEMORY_ADDRESS_WIDTH: Final[int] = 16
"""Width of memory address bus in bits (default: 16-bit = 64KB address space)."""

MEMORY_ADDRESS_MASK: Final[int] = (1 << MEMORY_ADDRESS_WIDTH) - 1
"""Mask for valid memory addresses (0xFFFF for 16-bit addresses)."""

MEMORY_WORD_ALIGN_MASK: Final[int] = 0xFFFFFFFC
"""Mask for word-aligning addresses: clears bits [1:0] and truncates to 32 bits."""

MEMORY_SIZE_WORDS: Final[int] = 2**14
"""Size of memory in words (16K words = 64KB for 16-bit address space)."""

# ----------------------------------------------------------------------------
# Data-tier beat contract (hw/rtl/README.md, "Data-tier bus contract"): every
# data-side bus carries the aligned dword at addr[31:3] with 8 byte-lane
# strobes. Store data is replicated across the beat and the strobes select the
# lanes.
# ----------------------------------------------------------------------------

MEM_DATA_BITS: Final[int] = 64
"""Data-tier beat width in bits (mirrors riscv_pkg::MemDataBits)."""

MEM_STRB_BITS: Final[int] = MEM_DATA_BITS // 8
"""Byte-lane strobe count per beat (mirrors riscv_pkg::MemStrbBits)."""

MEMORY_DWORD_ALIGN_MASK: Final[int] = 0xFFFFFFF8
"""Mask for dword-aligning addresses: clears bits [2:0] and truncates to 32 bits."""

MEMORY_SIZE_DWORDS: Final[int] = MEMORY_SIZE_WORDS // 2
"""Size of memory in dword rows (the simulation data BRAM's row count)."""

# ============================================================================
# Register File Configuration
# ============================================================================

NUM_REGISTERS: Final[int] = 32
"""Number of general-purpose registers in RISC-V (x0-x31)."""

# ============================================================================
# RISC-V Data Type Masks
# ============================================================================

MASK32: Final[int] = (1 << 32) - 1
"""32-bit mask (0xFFFF_FFFF)."""

MASK64: Final[int] = (1 << 64) - 1
"""64-bit mask."""

# ============================================================================
# Immediate Field Constraints
# ============================================================================

SHIFT_AMOUNT_BITS: Final[int] = 6
"""Number of bits in a base shift amount (6 at XLEN=64)."""

SHIFT_AMOUNT_MASK: Final[int] = (1 << SHIFT_AMOUNT_BITS) - 1
"""Mask for a base shift amount (0x3F at XLEN=64)."""

SHIFT_AMOUNT_MASK_W: Final[int] = 0x1F
"""Mask for RV64 W-form shift amounts (always 5 bits)."""

# ============================================================================
# DUT Signal Path Configuration
# ============================================================================


@dataclass
class DUTSignalPaths:
    """Dot-separated paths to DUT internal signals, relative to the DUT handle.

    The defaults select the cpu_ooo architectural register files under
    ``ooo_register_files_inst``, written at ROB commit. Each read port has a
    ``gen_multi_write`` RAM with one bank per write port and a live-value table.
    Read committed values with ``cocotb_tests.test_helpers.read_port_ram_entry``
    to select the bank through that table.

    Pass a custom instance to DUTInterface for a different hierarchy:

        >>> custom_paths = DUTSignalPaths(
        ...     regfile_ram_rs1_path="cpu_core.registers.port_a.data",
        ...     regfile_ram_rs2_path="cpu_core.registers.port_b.data"
        ... )
        >>> dut_if = DUTInterface(dut, signal_paths=custom_paths)
    """

    regfile_ram_rs1_path: str = (
        "device_under_test.ooo_register_files_inst.regfile_inst"
        ".gen_read_port[0].gen_multi_write.read_port_ram"
    )
    """Path to the integer register file read-port-0 RAM (banked, LVT-steered)."""

    regfile_ram_rs2_path: str = (
        "device_under_test.ooo_register_files_inst.regfile_inst"
        ".gen_read_port[1].gen_multi_write.read_port_ram"
    )
    """Path to the integer register file read-port-1 RAM (banked, LVT-steered)."""

    data_memory_path: str = "data_memory_for_simulation.memory"
    """Path to data memory array in testbench."""


# ============================================================================
# Test Configuration Defaults
# ============================================================================

DEFAULT_NUM_TEST_LOOPS: Final[int] = 16000
"""Default number of instructions a randomized test runs."""

DEFAULT_MIN_COVERAGE_COUNT: Final[int] = 80
"""Default minimum execution count per instruction for coverage."""

DEFAULT_CLOCK_PERIOD_NS: Final[int] = 3
"""Default clock period in nanoseconds."""

DEFAULT_RESET_CYCLES: Final[int] = 3
"""Default number of clock cycles to hold reset."""

# ============================================================================
# RISC-V ISA Constants
# ============================================================================

XLEN: Final[int] = 64
"""RISC-V XLEN parameter.

Matches riscv_pkg::XLEN; the core is RV64 only. Cocotb interfaces and models
import XLEN and FLEN from here rather than keep a private copy.
"""

MASK_XLEN: Final[int] = (1 << XLEN) - 1
"""All-ones mask at XLEN (MASK64)."""

FLEN: Final[int] = 64
"""FP register width (FLEN): 64 for the D extension."""


def _verilog_define(name: str, default: int) -> int:
    """Return the integer a Verilator argument defines for name, or default.

    The checker reads unsigned decimal definitions from single or chained
    +define+ arguments and from -D and --D arguments in
    FROST_VERILATOR_EXTRA_ARGS. The last matching decimal definition wins.
    """
    value = default
    for argument in os.environ.get("FROST_VERILATOR_EXTRA_ARGS", "").split():
        if argument.startswith("+define+"):
            entries = argument[8:].split("+")
        elif argument.startswith("--D"):
            entries = [argument[3:]]
        elif argument.startswith("-D"):
            entries = [argument[2:]]
        else:
            continue
        for entry in entries:
            match = re.fullmatch(rf"{re.escape(name)}=(\d+)", entry)
            if match:
                value = int(match.group(1))
    return value


_rvy = _verilog_define("FROST_RVY", -1)
_rvy_hybrid = _verilog_define("FROST_RVY_HYBRID", -1)
if _rvy != _rvy_hybrid or _rvy not in (-1, 1):
    raise ValueError("Define FROST_RVY=1 and FROST_RVY_HYBRID=1 together or omit both")

RVY: Final[bool] = _rvy == 1
"""Whether the resolved Verilator arguments enable RVY with Zyhybrid."""

RVY_HYBRID: Final[bool] = RVY
"""Compatibility name for monitors that check integer pointer mode."""

INSTR_OP_WIDTH: Final[int] = 9 if RVY else 8
"""Packed width of riscv_pkg::instr_op_e (riscv_pkg::InstrOpWidth).

An RVY build's capability operations need a ninth bit.
"""

RVY_TAG_TABLE: Final[bool] = RVY and _verilog_define("FROST_RVY_EXTERNAL_TAGS", 0) == 0
"""Whether main memory holds a tag table (riscv_pkg::RvyTagTable).

An RVY build with the tag controller keeps its capability tags in the top
1/128 of main memory; FROST_RVY_EXTERNAL_TAGS=1 selects the setup without it.
"""

RVY_TAG_TABLE_BYTES: Final[int] = (1 << 30) >> 7 if RVY_TAG_TABLE else 0
"""Size of the tag table at the default DDR capacity, 1 GiB. Cached memory ends
where it begins (riscv_pkg::PmaCachedLimit)."""


def pma_cached_limit(ddr_capacity_log2_bytes: int, base: int = 0x8000_0000) -> int:
    """Return the end of cached memory as software sees it (riscv_pkg::PmaCachedLimit).

    It is the top of main memory, or the base of the tag table when the build
    has one: an access at or above it takes an access fault.
    """
    size = 1 << ddr_capacity_log2_bytes
    return base + size - (size >> 7 if RVY_TAG_TABLE else 0)


VAL_W: Final[int] = 154 if RVY else FLEN
"""Register-value carrier width (riscv_pkg::ValW).

The value fields of the CDB, ROB, RAT, reservation-station and store-queue
structs have this width: FLEN, or the 154-bit capability value with RVY. A
scalar or FP value occupies the low bits.
"""

MASK_VAL: Final[int] = (1 << VAL_W) - 1
"""Mask for a whole register-value carrier field.

Bench packers and unpackers move the whole field, so a test that expects a
64-bit value fails if the DUT returns anything above bit 63.
"""


def check_port_width(port: Any, expected: int, name: str) -> None:
    """Fail with one message if a packed DUT port is not the width the bench packs.

    The bench sizes value fields from the decimal FROST_RVY definition in
    FROST_VERILATOR_EXTRA_ARGS. A build that selects RVY through FROST_CPU_CONFIG
    can elaborate a different width.
    """
    actual = len(port)
    if actual != expected:
        raise AssertionError(
            f"{name} is {actual} bits in the DUT but the bench packs {expected}: "
            f"VAL_W={VAL_W} (RVY={RVY}) does not match the build; select RVY "
            "with FROST_RVY=0 or FROST_RVY=1"
        )


NOP_INSTRUCTION: Final[int] = 0x00000013
"""32-bit NOP encoding (addi x0, x0, 0)."""

# ============================================================================
# Pipeline Configuration
# ============================================================================

PIPELINE_DEPTH: Final[int] = 6
"""NOP cycles the directed cpu_tb tests drive to fill or drain the pipeline."""

# ============================================================================
# Division Edge Cases (RISC-V Spec)
# ============================================================================

DIVISION_OVERFLOW_DIVIDEND: Final[int] = -(1 << (XLEN - 1))
"""Most negative XLEN-bit signed integer (triggers overflow with divisor=-1)."""

DIVISION_OVERFLOW_DIVISOR: Final[int] = -1
"""Divisor that causes overflow when dividing most negative number."""

DIVISION_BY_ZERO_QUOTIENT: Final[int] = (1 << XLEN) - 1
"""RISC-V spec result for division by zero: -1 (all 1s at XLEN)."""
