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

"""Check FENCE.I coherence on a fetch window spanning BRAM and cached DDR."""

from typing import Any

import cocotb

from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import System, addi, csr, store
from encoders.instruction_encode import (
    enc_csrrc,
    enc_csrrs,
    enc_fence_i,
    enc_i_jalr,
    enc_mret,
    enc_s,
)


class StaleSpanFetchError(AssertionError):
    """A BRAM-to-DDR straddle reads stale external DDR past FENCE.I."""


def _write_pt_and_pages(system: System) -> None:
    """Install Sv39 mappings and initial external BRAM/DDR instruction bytes."""
    for addr, pte in (
        (0x80002000, (0x80003 << 10) | 0x01),
        (0x80003000, (0x80004 << 10) | 0x01),
        (0x80004000 + 8 * 0x01, (0x00001 << 10) | 0xCF),
        (0x80004000 + 8 * 0x40, (0x00010 << 10) | 0x4B),
        (0x80004000 + 8 * 0x41, (0x80010 << 10) | 0xCF),
        (0x80004000 + 8 * 0x42, (0x00011 << 10) | 0x4B),
        (0x80004000 + 8 * 0x43, (0x80011 << 10) | 0xCF),
    ):
        for byte in range(8):
            system.memory[addr + byte] = (pte >> (8 * byte)) & 255

    # Straddle target: 0x10ffe holds 0x0513; 0x80010000 initially holds 0x0010
    # (addi a0, x0, 1) followed by ecall (0x00000073) at +2.
    for addr, word in (
        (0x10FFC, 0x05130001),
        (0x80010000, 0x00730010),
        (0x80010004, 0x00010000),
        # Sequential control: 0x11ff8..0x11fff nops, 0x80011000 addi a0,x0,1; ecall.
        (0x11FF8, 0x00000013),
        (0x11FFC, 0x00000013),
        (0x80011000, 0x00100513),
        (0x80011004, 0x00000073),
    ):
        for byte in range(4):
            system.memory[addr + byte] = (word >> (8 * byte)) & 255


async def _run_variant(
    dut: Any, *, straddle: bool
) -> tuple[int, int, int, int, list[tuple[int, str, int, int, int, int]]]:
    """Patch DDR code, fence.i, and execute into the target BRAM/DDR boundary."""
    system = System(dut)
    _write_pt_and_pages(system)

    patch_va = 0x41000 if straddle else 0x43002
    entry_va = 0x40FFE if straddle else 0x42FF8
    snippet_addr = system.boot + 0x80
    trap_addr = system.boot + 0x100

    boot_code = (
        [0x00000517, addi(10, 10, 0x100), csr(0, 10, 0x305), 0x400000B7]
        + literal(11, (8 << 60) | 0x80002)
        + [csr(0, 11, 0x180), 0x12000073]
        + literal(11, 0x1800)
        + [enc_csrrc(0, 0x300, 11)]
        + literal(11, 0x0800)
        + [enc_csrrs(0, 0x300, 11)]
        + literal(11, snippet_addr)
        + [csr(0, 11, 0x341), enc_mret()]
    )
    system.program(boot_code, system.boot)

    snippet = (
        [addi(10, 0, 0)]
        + literal(5, patch_va)
        + literal(6, entry_va)
        + literal(7, 0x0020)
        + [enc_s(7, 5, 1, 0), enc_fence_i(), enc_i_jalr(0, 6, 0)]
    )
    system.program(snippet, snippet_addr)

    trap_handler = [
        store(10, 1, 0x28, 3),
        csr(7, 0, 0x342, 2),
        store(7, 1, 0x10, 3),
        csr(8, 0, 0x341, 2),
        store(8, 1, 0x18, 3),
        csr(9, 0, 0x343, 2),
        store(9, 1, 0x20, 3),
        0x0000006F,
    ]
    system.program(trap_handler, trap_addr)

    await system.reset()
    await system.until_write(0x40000020)
    effects = {addr: val for _, addr, val in system.effects}
    return (
        effects[0x40000010],
        effects[0x40000018],
        effects[0x40000020],
        effects[0x40000028],
        system.transactions,
    )


# BRAM-to-DDR straddle uses the uncached fetch port for word 1, missing dirty L1D data.
@cocotb.test(expect_error=StaleSpanFetchError)
async def bram_ddr_fence_i_dirty_span(dut: Any) -> None:
    """Compare sequential and straddling FENCE.I patches from BRAM into cached DDR."""
    ctrl_cause, ctrl_epc, _, ctrl_a0, ctrl_tx = await _run_variant(dut, straddle=False)
    dut._log.info("control cause=%d epc=%#x a0=%d", ctrl_cause, ctrl_epc, ctrl_a0)
    assert (ctrl_cause, ctrl_epc, ctrl_a0) == (9, 0x43004, 2)
    assert not any(
        kind == "write" and 0x80011000 <= addr < 0x80011040
        for _, kind, addr, *_ in ctrl_tx
    )

    cause, epc, tval, a0, tx = await _run_variant(dut, straddle=True)
    uncached_ddr_fetch = [
        (addr, size, cache, prot)
        for _, kind, addr, size, cache, prot in tx
        if kind == "read" and 0x80010000 <= addr < 0x80010040 and (prot & 4)
    ]
    dut._log.info(
        "straddle cause=%d epc=%#x tval=%#x a0=%d uncached_ddr_fetch=%s",
        cause,
        epc,
        tval,
        a0,
        uncached_ddr_fetch,
    )
    assert (cause, epc) == (9, 0x41002)
    assert not any(
        kind == "write" and 0x80010000 <= addr < 0x80010040 for _, kind, addr, *_ in tx
    )
    if a0 == 1 and uncached_ddr_fetch:
        raise StaleSpanFetchError(
            f"straddle observed stale a0=1 via uncached DDR fetch {uncached_ddr_fetch}"
        )
    assert a0 == 2
