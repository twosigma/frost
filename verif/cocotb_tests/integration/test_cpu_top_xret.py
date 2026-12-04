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

"""Check refill ownership across the two fetch providers of a production hart."""

from typing import Any

import cocotb
from cocotb_tests.integration.test_cpu_top import (
    TAG_TABLE_LATENCY,
    System,
    addi,
    csr,
    store,
)


@cocotb.test()
async def test_xret_borrow_error_after_interrupt(dut: Any) -> None:
    """A late cached error must not fault or replace the low interrupt handler."""
    s = System(dut, boot=0x8000_0200)
    blocker = s.boot + 64
    target = 0x8000_0300
    handler = 0x1008
    # Put MRET in the second half of the first home line. Its next-line
    # prefetch then has a separate AXI response we can hold on engine 0.
    s.program(
        [
            0x000010B7,  # lui x1, 1
            addi(1, 1, 8),
            csr(0, 1, 0x305),  # mtvec
            csr(0, 8, 0x304, 5),  # enable MSIP
            0x00000117,  # auipc x2, 0
            addi(2, 2, target - (s.boot + 16)),
            csr(0, 2, 0x341),  # mepc
            0x00000013,
            0x30200073,  # mret to U-mode
            0x0000006F,
        ]
    )
    marker = addi(3, 0, 0x135)
    poison = addi(3, 0, 0xBAD)
    s.program([marker, 0x400000B7, store(3, 1, 0x10, 3), 0x0000006F], handler)
    s.program([poison] * 8, target)
    s.error_reads.add(target)
    await s.reset()
    await s.start_with_memory()
    hart = dut.hart
    cpu = hart.cpu_inst
    events: list[tuple[str, int, int]] = []
    traps: list[tuple[int, int]] = []
    collisions: list[int] = []
    retired: list[int] = []
    windows: list[int] = []

    def watch() -> None:
        if hart.fetch_xret_retarget.value:
            events.append(
                ("xret", int(hart.program_counter.value), int(hart.provider_q.value))
            )
        if hart.cached_fetch.borrow_demand.value:
            events.append(
                (
                    "borrow",
                    int(hart.cached_fetch.ask_pa0_q.value),
                    int(hart.cached_fetch.fill_busy_q.value),
                )
            )
        if hart.iup_req_valid.value and hart.iup_req_ready.value:
            addr = int(hart.iup_req_addr.value)
            if addr in (blocker, target):
                events.append(("cached", addr, int(hart.iup_req_id.value)))
        if hart.o_fetch_req_valid.value and hart.i_fetch_req_ready.value:
            if int(hart.o_fetch_req_addr.value) == handler:
                events.append(("low", handler, int(hart.o_fetch_req_id.value)))
        if hart.iup_resp_valid.value and hart.iup_resp_error.value:
            # The providers use the same local ID for different windows.
            assert int(hart.cached_fetch.fill_busy_q.value) == 0b11
            assert int(hart.iup_resp_id.value) == 1
            assert hart.i_fetch_resp_valid.value and not hart.i_fetch_resp_error.value
            assert int(hart.i_fetch_resp_id.value) == 1
            assert not hart.provider_q.value
            collisions.append(s.cycle)
        if hart.instruction_valid.value:
            assert (
                not hart.instruction_fault0.value and not hart.instruction_fault1.value
            )
            if traps:
                assert not hart.provider_q.value
                data = int(hart.instruction.value)
                assert poison not in (data & 0xFFFF_FFFF, data >> 32)
                if int(hart.instruction_served_word_low.value) == handler >> 2:
                    windows.append(data & 0xFFFF_FFFF)
        if cpu.trap_taken.value:
            traps.append(
                (int(cpu.trap_cause_internal.value), int(cpu.trap_pc_internal.value))
            )
        for slot, pc in enumerate((dut.o_debug_commit_pc, dut.o_debug_commit_2_pc)):
            if int(dut.o_debug_commit_valid.value) & (1 << slot):
                retired.append(int(pc.value))

    s.before_edge = watch
    held: dict[int, tuple[int, int, int, int]] = {}
    for _ in range(300):
        await s.step()
        if not s.transactions or s.transactions[-1][:2] != (s.cycle, "read"):
            continue
        # System appends the reply for this accepted AR at the end of reads.
        addr = s.transactions[-1][2]
        if addr in (blocker, target):
            assert addr not in held
            held[addr] = s.reads.pop()
            if addr == target:
                assert blocker in held
                dut.i_interrupts.value = 1
        elif addr == handler:
            dut.i_interrupts.value = 0
            # The cached error traverses eight more stages than the low
            # reply, and RVY's tag controller. Require coincidence at the provider inputs above.
            due = s.reads[-1][0]
            s.reads.append((due - 8 - TAG_TABLE_LATENCY, *held.pop(target)[1:]))
            s.reads.append((due + 1, *held.pop(blocker)[1:]))

    assert events == [
        ("cached", blocker, 0),
        ("xret", target, 0b11),  # Both fetch words use the cached provider.
        ("borrow", target, 0b01),
        ("cached", target, 1),
        ("low", handler, 1),
    ], events
    assert not held and len(collisions) == 1
    assert traps == [((1 << 63) | 3, target)], traps
    assert windows and all(word == marker for word in windows)
    assert retired.count(handler) == 1 and target not in retired
    assert [(addr, data) for _, addr, data in s.effects] == [(0x40000010, 0x135)]
    dut._log.info(
        "MRET to %#x borrowed ID 1, error coincided with low ID 1 on cycle %d, retired %#x once",
        target,
        collisions[0],
        handler,
    )
