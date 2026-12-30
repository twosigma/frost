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

"""Sv39 page tables and S-mode entry for directed Svpbmt tests."""

from typing import Any

from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import csr
from cocotb_tests.mmu.test_ptw_walk_cache import A, D, PBMT_IO, PBMT_NC, R, V, W, X, pte
from cocotb_tests.rvy_pointers import rvy_pointer_instructions
from config import RVY_HYBRID

DDR_BASE = 0x80000000
ROOT = DDR_BASE + 0x4000
DEVICE = 0x40000000
DATA_VA = 0x10000
S_PC = 0x1200
FENCE_IORW = 0x0FF0000F


def put64(memory: dict[int, int], address: int, value: int) -> None:
    """Place a little-endian PTE or data word in the AXI slave's memory."""
    memory.update(enumerate(value.to_bytes(8, "little"), address))


def map_page(memory: dict[int, int], pa: int, attribute: str, *, base: int = 0) -> None:
    """Map one 4 KiB data page, the S-mode code page and the reporting device."""
    # Keep all table walks out of the DDR data line's hashed L2 set.
    middle, last = DDR_BASE + 0x8000, DDR_BASE + 0xC000
    rw = V | R | W | A | D
    pbmt = {"PMA": 0, "NC": PBMT_NC, "IO": PBMT_IO}[attribute]
    put64(memory, ROOT - base, pte(middle >> 12, V))
    put64(memory, middle - base, pte(last >> 12, V))
    put64(memory, ROOT - base + 8, pte(DEVICE >> 12, rw))
    put64(memory, last - base + 8 * (S_PC >> 12), pte(S_PC >> 12, V | R | X | A))
    put64(memory, last - base + 8 * (DATA_VA >> 12), pte(pa >> 12, rw, pbmt))


def pointers(*registers: int) -> list[int]:
    """Make the addresses in registers capabilities in a purecap build (x31 is scratch)."""
    if RVY_HYBRID:
        return []  # Integer pointer mode: ddc authorises the addresses.
    return rvy_pointer_instructions(31, registers)


def enter_supervisor(menvcfg: int = 1 << 62) -> list[int]:
    """Enable PBMTE and Sv39, then enter S mode with a0 pointing at the data."""
    code = literal(1, DEVICE) + literal(10, DATA_VA) + pointers(1, 10)
    code += literal(2, menvcfg) + [csr(0, 2, 0x30A)]  # menvcfg
    code += literal(2, (8 << 60) | (ROOT >> 12))
    code += [csr(0, 2, 0x180), 0x12000073]  # satp, sfence.vma x0,x0
    code += literal(2, 1 << 11) + [csr(0, 2, 0x300)]  # mstatus.MPP = S
    code += literal(2, S_PC) + pointers(2)
    return code + [csr(0, 2, 0x341), 0x30200073]  # mepc, mret


def retired_pcs(cpu: Any) -> list[int]:
    """Collect retirements of the two accesses and their intervening fence."""
    # Debug slot zero includes exceptions. o_commit_valid excludes them.
    return [
        int(pc.value)
        for valid, pc in (
            (int(cpu.o_commit_valid.value), cpu.o_debug_commit_pc),
            (int(cpu.o_debug_commit_valid.value) & 2, cpu.o_debug_commit_2_pc),
        )
        if valid and S_PC <= int(pc.value) <= S_PC + 8
    ]
