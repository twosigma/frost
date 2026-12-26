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

"""Check DDR fetch activity and Debug Mode instruction writes on the RVFI platform."""

from collections import Counter
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge

from cocotb_tests import test_real_program as program
from cocotb_tests.debug.jtag_dtm import (
    DM_PROGBUF0,
    DebugModule,
    Dtm,
    JtagDriver,
    addi,
    store,
)
from cocotb_tests.debug.test_debug import _reset


@cocotb.test()
async def real_memory_fetch(dut: Any) -> None:
    """Require real DDR fills, repeated cache hits, prediction and program output."""
    platform = dut.cpu_and_memory_subsystem
    assert not hasattr(platform, "u_rvfi_dii"), "instruction injection is enabled"
    assert int(platform.EnableCachedFetchProvider.value)
    provider = platform.gen_fetch_provider.u_fetch_provider
    geometry = {
        "direct": int(provider.DIRECT_LOOKUP.value),
        "lines": int(provider.VICTIM_LINES.value),
        "line_bytes": int(provider.LINE_BYTES.value),
        "l1i_bytes": int(platform.L1I_CACHE_BYTES.value),
        "l1i_ways": int(platform.L1I_WAYS.value),
        "response_errors": int(provider.ENABLE_RESPONSE_ERRORS.value),
    }
    assert (geometry["direct"], geometry["lines"], geometry["line_bytes"]) == (
        1,
        64,
        32,
    )
    assert geometry["response_errors"] == 0
    cocotb.log.info("RVFI real-memory geometry: %s", geometry)
    counts: Counter[str] = Counter()

    async def monitor() -> None:
        while True:
            await FallingEdge(dut.i_clk)
            if int(platform.rst_core.value):
                continue
            # Sample non-parameter signals only after reset has settled.
            assert not int(platform.cpu_inst.i_disable_branch_prediction.value)
            counts["cycles"] += 1
            if counts["cycles"] == 10000 or counts["cycles"] % 100000 == 0:
                cocotb.log.info(
                    "RVFI memory progress: %s; fetch_pc=%#x fetch_valid=%d stall=%d",
                    dict(counts),
                    int(platform.program_counter.value),
                    int(platform.instruction_valid.value),
                    int(platform.pipeline_stall.value),
                )
            counts["requests"] += bool(
                int(provider.o_line_req_valid.value)
                and int(provider.i_line_req_ready.value)
            )
            counts["fills"] += bool(
                int(provider.i_line_resp_valid.value)
                and not int(provider.i_line_resp_error.value)
            )
            if int(provider.o_instr_valid.value) and not int(
                provider.i_pipeline_stall.value
            ):
                assert not int(provider.o_served_fault0.value)
                assert not int(provider.o_served_fault1.value)
                counts["windows"] += 1
                if not int(provider.fill_busy_q.value):
                    counts["hits_without_fill"] += 1

    task = cocotb.start_soon(monitor())
    try:
        await program.test_real_program.func(dut)
        for name in ("requests", "fills", "windows", "hits_without_fill"):
            assert counts[name] > 0, (geometry, counts)
        assert counts["windows"] > counts["fills"], (geometry, counts)
    finally:
        cocotb.log.info("RVFI real-memory activity: %s", dict(counts))
        task.cancel()


@cocotb.test()
@program.takes_last_edge
async def debug_bram_patch(dut: Any) -> None:
    """Check both halves of the instruction mirror and byte stores to the program buffer."""
    program.start_clocks((dut.i_clk,), program.CLK_PERIOD_NS * 1000)
    program.start_cpu_clock(dut)
    cocotb.start_soon(program.generate_divided_clock(dut))
    await _reset(dut)
    jtag = JtagDriver(dut, half_period=1)
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=5))
    await dm.activate()
    await dm.halt()

    root = 0x80100000
    pc = 0x1004
    # Root entry 1 maps a 1 GiB page to PA 0 with R, W, A and D set.
    await dm.write_mem(root + 8, 8, (1 << 61) | 0xC7)
    await dm.write_mem(pc, 4, addi(6, 0, 1))
    await dm.write_csr(0x30A, 1 << 62)  # menvcfg.PBMTE
    await dm.write_csr(0x180, (8 << 60) | (root >> 12))
    await dm.exec_progbuf([0x12000073])  # sfence.vma
    status = await dm.read_csr(0x300)
    # MPRV and MPP=S translate program buffer data accesses.
    await dm.write_csr(0x300, (status & ~(3 << 11)) | (1 << 17) | (1 << 11))
    patch = addi(6, 0, 42)
    await dm.write_mem(0x40000000 + pc, 4, patch)
    # The copy takes one word per cycle, so a doubleword also uses its hold.
    pair = addi(6, 6, 1) | (addi(6, 6, 2) << 32)
    await dm.write_mem(0x40000000 + pc + 4, 8, pair)
    # The debug module must see the stores to progbuf5 and progbuf6, byte by byte.
    await dm.write_gpr(dm.S0, 0x40000000 + 0x17C28)
    await dm.write_gpr(dm.S1, 0x66666666_55555555)
    await dm.exec_progbuf([store(dm.S1, dm.S0, 8), store(dm.S0, dm.S0, 1, 2)])
    words = [await dm.dtm.read(DM_PROGBUF0 + i) for i in (5, 6)]
    assert words == [0x55285555, 0x66666666]
    await dm.write_csr(0x300, status)
    # Check both ports. The read through the data port alone can pass even
    # when the instruction port still contains the original addi.
    assert await dm.read_mem(pc, 4) == patch
    await dm.write_dpc(pc)
    await dm.set_step(True)
    assert await dm.step() == pc + 4
    assert await dm.read_gpr(6) == 42
    assert await dm.step() == pc + 8
    assert await dm.step() == pc + 12
    assert await dm.read_gpr(6) == 45
