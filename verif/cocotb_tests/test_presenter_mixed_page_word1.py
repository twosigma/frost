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

"""Check split-page fetch and same-page backedges on the hart and RVFI fixture."""

from typing import Any

import cocotb
from cocotb.triggers import FallingEdge

from cocotb_tests import test_real_program as program

SPLIT_VA = 0x4000_0FFE
BRAM_CTRL_VA = 0x4000_2FFE
DDR_CTRL_VA = 0x4000_4FFE

REVERSE_VA = 0x4000_8FFE
DDR_WORD1 = 0x8002_4000
EXPECTED_PA = {
    BRAM_CTRL_VA: (0x0001_2FFE, 0x0001_4000),
    DDR_CTRL_VA: (0x8002_2FFE, DDR_WORD1),
    SPLIT_VA: (0x0001_0FFE, DDR_WORD1),
    REVERSE_VA: (0x8002_2FFE, 0x0001_4000),
}
EXPECTED_INSN = 0x0010_0093
# Each loop runs eight times without a trampoline between iterations.
# Map its ...ff4 entry to the physical pair at ...ffc and the branch PC.
LOOPS = {
    0x4000_AFF4: (0x0000_CFFC, 0x8002_C000, 0x4000_AFFA),
    0x4000_CFF4: (0x8002_8FFC, 0x0001_6000, 0x4000_CFFA),
    0x4000_EFF4: (0x0000_EFFC, 0x8002_C000, 0x4000_EFFC),
    0x4001_0FF4: (0x8002_AFFC, 0x0001_6000, 0x4001_0FFC),
}


@cocotb.test()
async def presenter_mixed_page_word1(dut: Any) -> None:
    """Check both physical words, each x1 increment and every loop branch."""
    subsystem = dut.cpu_and_memory_subsystem
    fixture = hasattr(subsystem, "gen_fetch_provider")
    if fixture:
        platform = subsystem
        assert not hasattr(platform, "u_rvfi_dii"), "instruction injection is enabled"
        assert int(platform.EnableCachedFetchProvider.value)
        provider = platform.gen_fetch_provider.u_fetch_provider
        reset = platform.rst_core
    else:
        platform = subsystem.cpu.hart
        provider = platform.cached_fetch
        reset = platform.i_rst
    cpu = platform.cpu_inst

    # The low overlay can publish the VA while translation is still pending.
    # Count only responses between a matching physical request and retirement.
    pending: dict[int, tuple[int, int]] = {}
    certified: set[int] = set()
    retired: dict[int, tuple[int, int, int]] = {}
    traps: list[tuple[int, int]] = []
    cached_line_reqs_during_split: set[int] = set()
    loop_writes: dict[int, list[int]] = {entry: [] for entry in LOOPS}
    branches = {branch: 0 for _, _, branch in LOOPS.values()}
    crossings: set[int] = set()
    live_returns = dict.fromkeys(LOOPS, 0)
    compact = {entry for entry, (_, _, branch) in LOOPS.items() if branch == entry + 8}
    short_exits = dict.fromkeys(compact, 0)
    reloads = dict.fromkeys(compact, 0)
    returning: set[int] = set()
    recovering: set[int] = set()
    # Compact loops with an exit whose ...000 translation is yet to be shown.
    pending_exits: set[int] = set()
    shown_exits = dict.fromkeys(compact, 0)

    async def monitor() -> None:
        cycle = 0
        last_valid_pc = None
        while True:
            await FallingEdge(dut.i_clk)
            cycle += 1
            if int(reset.value):
                last_valid_pc = None
                returning.clear()
                recovering.clear()
                pending_exits.clear()
                continue

            pc = int(platform.program_counter.value)
            pa_valid = int(platform.fetch_pa_valid.value)
            pa0 = int(platform.fetch_pa0.value)
            pa1 = int(platform.fetch_pa1.value)
            need_w1 = int(platform.fetch_need_word1.value)

            split = int(platform.fetch_split_hint.value)
            if pa_valid and pc - 8 in LOOPS:
                assert split and not need_w1, f"expected short split at {pc:#x}"
                assert (pa0, pa1) == LOOPS[pc - 8][:2], f"wrong split pair at {pc:#x}"
                crossings.add(pc - 8)
            if pa_valid and pc in LOOPS and last_valid_pc == pc + 8:
                live_returns[pc] += 1
                assert not int(platform.instruction_valid.value), (
                    f"fetch advanced on split exit at {pc:#x}, cycle {cycle}"
                )

            # A spanning branch can steer from the preceding window. A
            # compressed branch at ...ffc cannot predict from a short split.
            # The ...000 page is in the other PMA tier from the ...ffc word,
            # and the IMMU's second key is eligible only in the primary key's
            # tier (saved_sel_ok). So no exit is translated as the PC changes;
            # it needs an ITLB capture, with delivery held. A redirect back to
            # ...ff4 can arrive before the capture is shown, so only some
            # exits show their translation.
            # After the eighth exit a speculative backedge can reach ...ffc
            # again before the final not-taken redirect to the ...ffe NOP.
            # That is a different starting parcel, so it is captured too, and
            # so is the ...000 page after it.
            if pc - 10 in compact and pc - 2 == last_valid_pc:
                loop = pc - 10
                assert short_exits[loop] == reloads[loop] == 8
                assert not pa_valid
                recovering.add(loop)
            elif (
                last_valid_pc is not None
                and last_valid_pc - 8 in compact
                and pc != last_valid_pc
            ):
                loop = last_valid_pc - 8
                assert pc == loop + 12 and not split, (
                    f"expected page change after {last_valid_pc:#x}, got {pc:#x}"
                )
                assert not pa_valid, (
                    f"unexpected translation on exit {short_exits[loop] + 1} at {pc:#x}"
                )
                assert not int(platform.instruction_valid.value), (
                    f"stale split reply at {pc:#x}, cycle {cycle}"
                )
                assert loop not in returning, f"missing translated return to {loop:#x}"
                short_exits[loop] += 1
                returning.add(loop)
                pending_exits.add(loop)
            if pc - 10 in recovering:
                if pa_valid:
                    first, second, _ = LOOPS[pc - 10]
                    assert split and not need_w1
                    assert (pa0, pa1) == (first + 2, second)
                else:
                    # The owners stay the same at ...ffe. A reply for ...ffc
                    # can remain visible, but the front end must discard it.
                    stage = cpu.if_stage_inst
                    assert not int(stage.f0_launch.value)
                    assert not int(stage.f1_accept.value)
                    assert not int(stage.f1_collapsed_accept.value)
            if (
                last_valid_pc is not None
                and last_valid_pc - 10 in compact
                and pc != last_valid_pc
            ):
                loop = last_valid_pc - 10
                assert pc == loop + 12 and not split
                assert not pa_valid and not int(platform.instruction_valid.value), (
                    f"delivery advanced on final page transition at {pc:#x}, cycle {cycle}"
                )
                recovering.discard(loop)
                pending_exits.add(loop)
            # Every translation shown at ...000 must be the exit page, and the
            # first one after an exit must not deliver.
            if pa_valid and pc - 12 in compact:
                loop = pc - 12
                exit_pa = LOOPS[loop][1]
                assert not split and (pa0, pa1) == (exit_pa, exit_pa + 4), (
                    f"wrong exit page at {pc:#x}: {pa0:#x}, {pa1:#x}, split={split}"
                )
                if loop in pending_exits:
                    assert not int(platform.instruction_valid.value), (
                        f"stale split reply at {pc:#x}, cycle {cycle}"
                    )
                    pending_exits.remove(loop)
                    shown_exits[loop] += 1
            if pa_valid and pc in returning:
                assert pa0 == LOOPS[pc][0] - 8 and not split
                assert not int(platform.instruction_valid.value), (
                    f"stale reply on loop reload at {pc:#x}, cycle {cycle}"
                )
                returning.remove(pc)
                reloads[pc] += 1
            last_valid_pc = pc if pa_valid else None

            # At a tier change the front end consumes a short window while
            # the paired providers must still certify both physical words.
            if pa_valid and pc in EXPECTED_PA:
                assert bool(split) == (pc in (SPLIT_VA, REVERSE_VA))
                if split:
                    assert not need_w1
            if pa_valid and pc in EXPECTED_PA and (need_w1 or split):
                assert (pa0, pa1) == EXPECTED_PA[pc], (
                    f"unexpected translation at {pc:#x}: PA0={pa0:#x} PA1={pa1:#x}"
                )
                if pc not in pending:
                    cocotb.log.info(
                        "cycle %d F0 request pc=%#x pa0=%#x pa1=%#x need_word1=%d",
                        cycle,
                        pc,
                        pa0,
                        pa1,
                        need_w1,
                    )
                pending[pc] = (pa0, pa1)

            if int(provider.o_line_req_valid.value) and int(
                provider.i_line_req_ready.value
            ):
                req_addr = int(provider.o_line_req_addr.value)
                assert req_addr >= 0x8000_0000, f"L1I requested BRAM at {req_addr:#x}"
                if SPLIT_VA in pending:
                    cached_line_reqs_during_split.add(req_addr)
                    cocotb.log.info(
                        "cycle %d cached provider line req %#x", cycle, req_addr
                    )
            if not fixture and int(subsystem.cpu.hart.o_fetch_req_valid.value):
                addr = int(subsystem.cpu.hart.o_fetch_req_addr.value)
                assert addr < 0x8000_0000, f"Normal port requested DDR at {addr:#x}"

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
                entry = served_word + 2
                if entry in pending and pending[entry] == EXPECTED_PA[entry]:
                    instr = int(platform.instruction.value)
                    lo_hw = (instr >> 16) & 0xFFFF
                    hi_hw = (instr >> 32) & 0xFFFF
                    assembled = (hi_hw << 16) | lo_hw
                    w1_ready = int(cpu.i_instr_word1_ready.value)
                    f0 = int(platform.instruction_fault0.value)
                    f1 = int(platform.instruction_fault1.value)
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
                    assert served_high == (pending[entry][0] >= 0x8000_0000)
                    assert w1_ready and not f0 and not f1
                    assert assembled == EXPECTED_INSN, f"{entry:#x}: {assembled:#010x}"
                    certified.add(entry)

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
                    if cpc in loop_writes:
                        assert int(dv_sig.value) and int(rd_sig.value) == 1
                        loop_writes[cpc].append(int(val_sig.value))
                    if cpc in branches:
                        branches[cpc] += 1
                    if cpc in EXPECTED_PA:
                        val = int(val_sig.value)
                        dv = int(dv_sig.value)
                        rd = int(rd_sig.value)
                        assert cpc not in retired, f"duplicate retirement at {cpc:#x}"
                        retired[cpc] = (dv, rd, val)
                        pending.pop(cpc, None)
                        cocotb.log.info(
                            "cycle %d retire pc=%#x rd_valid=%d rd=x%d val=%#x",
                            cycle,
                            cpc,
                            dv,
                            rd,
                            val,
                        )

            if int(cpu.dbg_trap_taken_raw.value):
                tpc = int(cpu.dbg_trap_pc_internal.value)
                tcause = int(cpu.dbg_trap_cause_internal.value)
                if 0x4000_0000 <= tpc < 0x4001_2000:
                    traps.append((tpc, tcause))
                    cocotb.log.info("cycle %d trap pc=%#x cause=%d", cycle, tpc, tcause)

    task = cocotb.start_soon(monitor())
    try:
        await program.test_real_program.func(dut)
    finally:
        task.cancel()

    assert not recovering, f"incomplete final redirects: {recovering}"
    # Each loop's last exit reaches the ecall at ...000, so it is shown.
    assert not pending_exits, f"exit page never translated: {pending_exits}"
    expected_traps = [(pc + 6, 9) for pc in EXPECTED_PA]
    expected_traps.extend((pc + 12, 9) for pc in LOOPS)
    assert traps == expected_traps, f"unexpected trap list: {traps}"
    for entry, (_, _, branch) in LOOPS.items():
        cocotb.log.info(
            "loop %#x branch %#x retired %d times, x1=%s, live split exits=%d",
            entry,
            branch,
            branches[branch],
            loop_writes[entry],
            live_returns[entry],
        )
        assert entry in crossings, f"no translated crossing for loop {entry:#x}"
        if entry in compact:
            cocotb.log.info(
                "loop %#x short exits=%d translated returns=%d shown exits=%d",
                entry,
                short_exits[entry],
                reloads[entry],
                shown_exits[entry],
            )
            assert short_exits[entry] == 8, f"missing short exit at {branch:#x}"
            # The fall-through iteration can also redirect speculatively.
            assert 7 <= reloads[entry] <= 8, f"missing loop reload at {entry:#x}"
            assert shown_exits[entry], f"exit page never translated for {entry:#x}"
        else:
            assert live_returns[entry], f"no live split exit to {entry:#x}"
        assert loop_writes[entry] == list(range(1, 9)), f"loop at {entry:#x}"
        assert branches[branch] == 8, f"branch at {branch:#x}"
    assert DDR_WORD1 in cached_line_reqs_during_split, "no DDR fill for split word 1"
    for pc in EXPECTED_PA:
        assert pc in certified, f"no matching certificate at {pc:#x}"
        assert retired.get(pc) == (1, 1, 1), (
            f"expected x1=1 at {pc:#x}, got (valid, rd, value)={retired.get(pc)}"
        )
