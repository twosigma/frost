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

"""Exercise BRAM-to-DDR split fetch word-1 certification in the RVFI memory fixture."""

from typing import Any

import cocotb
from cocotb.triggers import FallingEdge

from cocotb_tests import test_real_program as program

SPLIT_VA = 0x4000_0FFE
BRAM_CTRL_VA = 0x4000_2FFE
DDR_CTRL_VA = 0x4000_4FFE

SPLIT_WORD_ADDR = 0x4000_0FFC
BRAM_CTRL_WORD_ADDR = 0x4000_2FFC
DDR_CTRL_WORD_ADDR = 0x4000_4FFC

SPLIT_PA0 = 0x0001_0FFE
SPLIT_PA1 = 0x8002_4000
BRAM_ALIAS_HALFWORD = 0x0020
EXPECTED_INSN = 0x0010_0093
ALIAS_INSN = 0x0020_0093


class LowBramAliasCertifiedError(AssertionError):
    """The RVFI memory fixture certified a low-BRAM alias for the DDR word 1."""


@cocotb.test(expect_error=LowBramAliasCertifiedError)
async def presenter_mixed_page_word1(dut: Any) -> None:
    """Check whether the RVFI memory fixture certifies BRAM 0x4000 for PA1 0x80024000."""
    platform = dut.cpu_and_memory_subsystem
    assert not hasattr(platform, "u_rvfi_dii"), "instruction injection is enabled"
    assert int(platform.EnableCachedFetchProvider.value)
    gen_fetch = platform.gen_fetch_provider
    presenter = gen_fetch.u_low_bram_fetch_presenter
    imem = platform.instruction_memory
    provider = gen_fetch.u_fetch_provider
    cpu = platform.cpu_inst

    need_word1_seen: set[int] = set()
    published_windows: dict[int, list[tuple[int, int, int, int, int, int]]] = {
        BRAM_CTRL_WORD_ADDR: [],
        DDR_CTRL_WORD_ADDR: [],
        SPLIT_WORD_ADDR: [],
    }
    retired_x1: dict[int, int] = {}
    traps: list[tuple[int, int]] = []
    cached_line_reqs_during_split: list[int] = []
    split_active = False

    async def monitor() -> None:
        nonlocal split_active
        cycle = 0
        while True:
            await FallingEdge(dut.i_clk)
            cycle += 1
            if int(platform.rst_core.value):
                continue

            pc = int(platform.program_counter.value)
            pa_valid = int(platform.fetch_pa_valid.value)
            pa0 = int(platform.fetch_pa0.value)
            pa1 = int(platform.fetch_pa1.value)
            need_w1 = int(platform.fetch_need_word1.value)

            if pa_valid and pc in (BRAM_CTRL_VA, DDR_CTRL_VA, SPLIT_VA) and need_w1:
                need_word1_seen.add(pc)
                cocotb.log.info(
                    "cycle %d F0 request pc=%#x pa0=%#x pa1=%#x need_word1=%d cached0=%d owner_low=%d",
                    cycle,
                    pc,
                    pa0,
                    pa1,
                    need_w1,
                    int(platform.fetch_pa0_is_cached.value),
                    int(presenter.i_owner_low.value),
                )
            if pa_valid and pa0 == SPLIT_PA0 and pa1 == SPLIT_PA1:
                split_active = True

            imem_pa0 = int(imem.i_port_b_byte_address.value)
            imem_pa1 = int(imem.i_port_b_next_byte_address.value)
            if imem_pa0 == SPLIT_PA0 and imem_pa1 == SPLIT_PA1:
                cocotb.log.info(
                    "cycle %d imem pins pa0=%#x pa1=%#x overlay_hit=%d ready=%d data=%#018x presenter_valid=%d",
                    cycle,
                    imem_pa0,
                    imem_pa1,
                    int(imem.o_port_b_window_overlay_hit.value),
                    int(imem.o_port_b_response_ready.value),
                    int(imem.o_port_b_read_data.value),
                    int(presenter.o_response_valid.value),
                )

            if (
                split_active
                and int(provider.o_line_req_valid.value)
                and int(provider.i_line_req_ready.value)
            ):
                req_addr = int(provider.o_line_req_addr.value)
                cached_line_reqs_during_split.append(req_addr)
                cocotb.log.info(
                    "cycle %d cached provider line req %#x", cycle, req_addr
                )

            if int(platform.instruction_valid.value):
                served_high = int(platform.instruction_served_high.value)
                served_word = (
                    int(
                        platform.instruction_served_word_high.value
                        if served_high
                        else platform.instruction_served_word_low.value
                    )
                    << 2
                )
                if served_word in published_windows:
                    instr = int(platform.instruction.value)
                    lo_hw = (instr >> 16) & 0xFFFF
                    hi_hw = (instr >> 32) & 0xFFFF
                    assembled = (hi_hw << 16) | lo_hw
                    w1_ready = int(platform.instruction_word1_ready.value)
                    f0 = int(platform.instruction_fault0.value)
                    f1 = int(platform.instruction_fault1.value)
                    published_windows[served_word].append(
                        (cycle, served_high, w1_ready, f0, f1, assembled)
                    )
                    cocotb.log.info(
                        "cycle %d publish word=%#x high=%d word1_ready=%d fault=%d/%d insn=%#010x",
                        cycle,
                        served_word,
                        served_high,
                        w1_ready,
                        f0,
                        f1,
                        assembled,
                    )

            for valid_sig, pc_sig, dv_sig, rd_sig, val_sig in (
                (
                    cpu.dbg_commit_valid,
                    cpu.dbg_commit_pc,
                    cpu.dbg_commit_dest_valid,
                    cpu.dbg_commit_dest_reg,
                    cpu.dbg_commit_value,
                ),
                (
                    cpu.dbg_commit_2_valid,
                    cpu.dbg_commit_2_pc,
                    cpu.dbg_commit_2_dest_valid,
                    cpu.dbg_commit_2_dest_reg,
                    cpu.dbg_commit_2_value,
                ),
            ):
                if int(valid_sig.value):
                    cpc = int(pc_sig.value)
                    if cpc in (BRAM_CTRL_VA, DDR_CTRL_VA, SPLIT_VA):
                        val = int(val_sig.value)
                        dv = int(dv_sig.value)
                        rd = int(rd_sig.value)
                        retired_x1[cpc] = val
                        cocotb.log.info(
                            "cycle %d retire pc=%#x rd_valid=%d rd=x%d val=%#x",
                            cycle,
                            cpc,
                            dv,
                            rd,
                            val,
                        )
                        if cpc == SPLIT_VA:
                            split_active = False

            if int(cpu.dbg_trap_taken_raw.value):
                tpc = int(cpu.dbg_trap_pc_internal.value)
                tcause = int(cpu.dbg_trap_cause_internal.value)
                if 0x4000_0000 <= tpc < 0x4000_8000:
                    traps.append((tpc, tcause))
                    cocotb.log.info("cycle %d trap pc=%#x cause=%d", cycle, tpc, tcause)

    task = cocotb.start_soon(monitor())
    try:
        await program.test_real_program.func(dut)
    finally:
        task.cancel()

    assert traps == [
        (BRAM_CTRL_VA + 6, 9),
        (DDR_CTRL_VA + 6, 9),
        (SPLIT_VA + 6, 9),
    ], f"unexpected trap list: {traps}"

    for label, entry_va, word_addr, expect_high in (
        ("BRAM control", BRAM_CTRL_VA, BRAM_CTRL_WORD_ADDR, 0),
        ("DDR control", DDR_CTRL_VA, DDR_CTRL_WORD_ADDR, 1),
    ):
        assert entry_va in need_word1_seen, f"{label} did not request word 1"
        assert retired_x1.get(entry_va) == 1, f"{label} x1={retired_x1.get(entry_va)}"
        assert any(
            served_high == expect_high
            and w1_ready == 1
            and f0 == 0
            and f1 == 0
            and insn == EXPECTED_INSN
            for _, served_high, w1_ready, f0, f1, insn in published_windows[word_addr]
        ), f"{label} did not publish {EXPECTED_INSN:#x}: {published_windows[word_addr]}"

    assert SPLIT_VA in need_word1_seen, "split fetch did not request word 1"
    alias_certified = [
        rec
        for rec in published_windows[SPLIT_WORD_ADDR]
        if rec[1] == 0
        and rec[2] == 1
        and rec[3] == 0
        and rec[4] == 0
        and rec[5] == ALIAS_INSN
    ]
    cocotb.log.info(
        "Split summary: published=%s retired_x1=%s cached_reqs_during_split=%s",
        published_windows[SPLIT_WORD_ADDR],
        retired_x1.get(SPLIT_VA),
        [hex(a) for a in cached_line_reqs_during_split],
    )
    if alias_certified:
        raise LowBramAliasCertifiedError(
            f"Fixture certified low-BRAM alias {BRAM_ALIAS_HALFWORD:#06x} as word 1 "
            f"(published={published_windows[SPLIT_WORD_ADDR]}, retired x1={retired_x1.get(SPLIT_VA)})"
        )

    assert any(
        w1_ready == 1 and f0 == 0 and f1 == 0 and insn == EXPECTED_INSN
        for _, _, w1_ready, f0, f1, insn in published_windows[SPLIT_WORD_ADDR]
    ), f"split did not certify {EXPECTED_INSN:#x}: {published_windows[SPLIT_WORD_ADDR]}"
    if retired_x1.get(SPLIT_VA) != 1:
        cocotb.log.info(
            "Separate hart behavior: split retired x1=%s instead of 1",
            retired_x1.get(SPLIT_VA),
        )
