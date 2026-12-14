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

"""Check whether a CPU program can keep L1D read slot 1 unserviced behind hits."""

from typing import Any

import cocotb

from cocotb_tests.integration.test_coherent_cpu_faults import System, literal
from cocotb_tests.integration.test_cpu_top import addi, load, store

NOP = addi(0, 0, 0)
FENCE_RW = 0x0330000F


def bne(rs1: int, rs2: int, offset: int) -> int:
    """Encode RV64 BNE."""
    imm = offset & 0x1FFF
    return (
        (((imm >> 12) & 1) << 31)
        | (((imm >> 5) & 0x3F) << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (1 << 12)
        | (((imm >> 1) & 0xF) << 8)
        | (((imm >> 11) & 1) << 7)
        | 0x63
    )


def alu(funct3: int, rd: int, rs1: int, rs2: int, funct7: int = 0) -> int:
    """Encode R-type integer instruction."""
    return (
        (funct7 << 25) | (rs2 << 20) | (rs1 << 15) | (funct3 << 12) | (rd << 7) | 0x33
    )


@cocotb.test()
async def check_cpu_l1d_wait(dut: Any) -> None:
    """Measure max L1D lookup wait for a flushed speculative load during a store/load loop."""
    s = System(dut)
    s.fast_axi = True
    a0 = 0x8001_0000
    a1 = 0x8001_8000  # Same 4 KiB L0 index bits [14:3], distinct L1D tag
    s_base = 0x8003_0000
    cold = 0x8004_0000

    # Preload DDR data.
    for addr in (a0, a1, cold, s_base, s_base + 32, s_base + 64, s_base + 96):
        s.memory[addr] = 0x55

    code: list[int] = []
    # x10=a0, x11=a1, x12=s_base, x13=cold
    code += literal(10, a0)
    code += literal(11, a1)
    code += literal(12, s_base)
    code += literal(13, cold)
    code += [addi(6, 0, 7), addi(7, 0, 3), addi(26, 0, 0), addi(14, 0, 1)]
    code += [
        store(14, 12, 0, 3),
        store(14, 12, 32, 3),
        store(14, 12, 64, 3),
        store(14, 12, 96, 3),
        load(20, 10, 0, 3),
        load(21, 11, 0, 3),  # A1 now sits in L0, so A0 next misses L0
        FENCE_RW,
    ]
    # Each 6-cycle block executes 12 instructions:
    # 1 store + 3 L0-conflicting L1D-hit loads (a0/a1 alternating every ~2 cycles).
    pairs = []
    for i in range(16):
        b0 = 10 if ((3 * i + 0) % 2 == 0) else 11
        b1 = 10 if ((3 * i + 1) % 2 == 0) else 11
        b2 = 10 if ((3 * i + 2) % 2 == 0) else 11
        pairs += [
            store(14, 12, 32 * (i % 4), 3),
            alu(4, 27, b0, 26),
            load(22, 27, 0, 3),
            NOP,
            alu(4, 27, b1, 26),
            load(23, 27, 0, 3),
            NOP,
            alu(4, 27, b2, 26),
            load(22, 27, 0, 3),
            NOP,
            NOP,
            NOP,
        ]
    code += pairs[:48]
    code += [
        addi(26, 0, 0),
        load(21, 11, 0, 3),
        FENCE_RW,
    ]  # drain warmup, leave A1 in L0
    # Push 3 stores (sc=3, wb=0) + start slow x5 chain, while x6 is ready fast
    # so early-recovery bne flushes cold while OLDER x5-dependent hits still issue!
    code += [
        (0xB00 << 20) | (2 << 12) | (25 << 7) | 0x73,  # csrr x25, mcycle
        store(14, 12, 0, 3),
        store(14, 12, 32, 3),
        store(14, 12, 64, 3),
        alu(4, 25, 25, 25),  # x25 = 0 (waits for csrr)
        alu(4, 5, 25, 6),  # x5 = 7
        alu(4, 6, 25, 6),  # x6 = 7
        alu(4, 24, 25, 10),  # x24 = 0
        alu(4, 24, 24, 13),  # x24 = cold
        alu(4, 25, 25, 10),  # x25 = a0
        # Slow older chain on x5 (3 muls ~ 12 cycles), plus older store + loads waiting on x5:
        alu(0, 5, 5, 7, 1),
        alu(0, 5, 5, 7, 1),
        alu(0, 5, 5, 7, 1),
        alu(4, 28, 5, 5),  # x28 = 0 (waits for x5!)
        alu(4, 28, 28, 10),  # x28 = a0 (ready right when early recovery runs)
        load(29, 28, 0, 3),  # older hit #1
        alu(4, 28, 28, 10),  # x28 = 0
        alu(4, 28, 28, 11),  # x28 = a1
        load(30, 28, 0, 3),  # older hit #2
        store(14, 12, 96, 3),  # keep store feed topped up (wb+sc=3)
        alu(4, 28, 28, 11),  # x28 = 0
        alu(4, 28, 28, 10),  # x28 = a0
        load(31, 28, 0, 3),  # older hit #3
        addi(6, 6, 0),
        addi(6, 6, 0),
        addi(6, 6, 0),
    ]
    spec_code = [
        load(22, 24, 0, 3),  # cold! ready right away while x5/x6 finish
        load(23, 25, 0, 3),
        0x0000006F,
    ]
    code.append(bne(6, 0, 4 * (1 + len(spec_code))))
    code += spec_code
    # 1 extra prolog store at taken target to start loop with wb+sc >= 3, then infinite loop:
    loop_idx = len(code)
    code += [store(14, 12, 0, 3), NOP]
    code += pairs[:-1]
    code.append(bne(14, 0, -4 * (len(pairs) - 1)))

    s.program(code)
    await s.reset()

    l1d = dut.hart.gen_coherent_tier.hart_cache.l1d
    lq = dut.hart.cpu_inst.u_tomasulo.u_lq
    rob = dut.hart.cpu_inst.u_tomasulo.u_rob

    loop_pc = s.boot + 4 * loop_idx
    loop_back_pc = s.boot + 4 * (len(code) - 1)
    in_loop = False
    observed_flushed_slot = False
    drained_flushed_slot = False
    drain_cycle: int | None = None
    post_drain_retire_cycle: int | None = None
    max_drop_wait = 0
    drop_wait = 0
    retired_in_loop = 0
    retired_after_drain = 0
    loop_iterations = 0

    for cycle in range(6000 + 256):
        # Allow an in-flight flushed slot near cycle 6000 time to drain and retire.
        if (
            cycle >= 6000
            and drained_flushed_slot
            and drop_wait == 0
            and retired_after_drain > 0
        ):
            break
        await s.step()
        rd_v = int(l1d.rd_valid_q.value)
        cs_d = int(lq.cs_drop.value)
        head_pc = int(rob.head_pc.value)
        commit_valid = int(dut.o_debug_commit_valid.value)
        committed_pcs = [
            int(sig.value)
            for lane, sig in enumerate((dut.o_debug_commit_pc, dut.o_debug_commit_2_pc))
            if commit_valid & (1 << lane)
        ]
        if not in_loop and (head_pc == loop_pc or loop_pc in committed_pcs):
            in_loop = True
        if in_loop:
            retired_now = len(committed_pcs)
            retired_in_loop += retired_now
            loop_iterations += sum(1 for pc in committed_pcs if pc == loop_back_pc)
            if rd_v & cs_d:
                observed_flushed_slot = True
                drained_flushed_slot = False
                drain_cycle = None
                post_drain_retire_cycle = None
                retired_after_drain = 0
                drop_wait += 1
                max_drop_wait = max(max_drop_wait, drop_wait)
            else:
                # Count retirements only on clock edges strictly after the drain edge.
                if drained_flushed_slot:
                    retired_after_drain += retired_now
                    if retired_now > 0 and post_drain_retire_cycle is None:
                        post_drain_retire_cycle = cycle
                elif observed_flushed_slot:
                    drained_flushed_slot = True
                    drain_cycle = cycle
                drop_wait = 0
    dut._log.info(
        "CPU L1D max flushed-slot wait=%d cycles (retired_in_loop=%d, loop_iterations=%d, retired_after_drain=%d, drain_cycle=%s, post_drain_retire_cycle=%s)",
        max_drop_wait,
        retired_in_loop,
        loop_iterations,
        retired_after_drain,
        drain_cycle,
        post_drain_retire_cycle,
    )
    assert in_loop, f"Workload never reached loop_pc={loop_pc:#x}"
    assert retired_in_loop > 0 and loop_iterations >= 2, (
        f"Loop failed to make forward progress (retired={retired_in_loop}, iterations={loop_iterations})"
    )
    assert observed_flushed_slot and max_drop_wait > 0, (
        "Flushed live L1D read slot (rd_valid_q & cs_drop) was never observed"
    )
    assert drained_flushed_slot and drop_wait == 0 and drain_cycle is not None, (
        "Flushed live L1D read slot failed to drain before simulation ended"
    )
    assert (
        retired_after_drain > 0
        and post_drain_retire_cycle is not None
        and post_drain_retire_cycle > drain_cycle
    ), (
        "CPU failed to retire instructions on a clock edge after flushed L1D slot drained"
    )
    assert max_drop_wait < 128, (
        f"Flushed L1D read slot waited {max_drop_wait} cycles behind hit/store traffic"
    )
