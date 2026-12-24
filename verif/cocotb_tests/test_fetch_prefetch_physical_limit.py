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

"""Check speculative and translated demand fetches at the line below 4 GiB."""

from typing import Any

import cocotb
from cocotb.triggers import FallingEdge

from cocotb_tests import test_real_program as program

ENTRY = 0xFFFF_FFE0
# The cache reads a 64-byte line over AXI. The entry is its upper 32-byte
# sector, which the L1I, home and instruction training identify directly.
AXI_ENTRY = ENTRY & ~0x3F
SUCCESSOR = 0x1_0000_0000
STRADDLE_VA = 0x4000_0FFC
SECOND_PA = 0x8100_4000


async def _run_fetch(dut: Any, *, room_for_successor: bool) -> None:
    platform = dut.cpu_and_memory_subsystem
    hart = platform.cpu.hart
    soc = platform.soc
    cluster = platform.cpu.cluster_memory.gen_coherent_tier
    streams = cluster.gen_prefetch.agent.gen_if_table.if_streams
    l1i = hart.gen_coherent_tier.hart_cache.l1i
    provider = hart.cached_fetch
    cpu = hart.cpu_inst
    l1i_reads: list[int] = []
    home_requests: list[int] = []
    cache_reads: list[int] = []
    if_training: list[int] = []
    lookahead = False
    demand = False
    delivered = False
    bare_counts: tuple[int, ...] | None = None
    buses = {
        "L1I": l1i_reads,
        "home": home_requests,
        "CPU AR": cache_reads,
        "L2 instruction training": if_training,
    }
    traps: list[tuple[int, int]] = []

    async def monitor() -> None:
        nonlocal lookahead, demand, delivered, bare_counts
        cycle = 0
        while True:
            await FallingEdge(dut.i_clk)
            cycle += 1
            if int(hart.i_rst.value):
                continue
            pc = int(provider.i_pc.value)
            if pc == 0x4000_0000 and bare_counts is None:
                # Freeze the Bare control before any translated fetch activity.
                bare_counts = tuple(map(len, buses.values()))
            if int(provider.i_pa_valid.value):
                pa0 = int(provider.i_pa0.value)
                if bare_counts is None and pa0 == ENTRY:
                    lookahead |= bool(int(provider.i_line_after_ok.value))
                if pc == STRADDLE_VA and int(provider.i_need_word1.value):
                    assert pa0 == 0xFFFF_FFFC and int(provider.i_pa1.value) == SECOND_PA
                    # The successor line is a physical address at both sizes;
                    # at 2 GiB it lies past DDR, and only PMA rejects it.
                    assert not int(provider.load_line_carry.value)
                    if not demand:
                        cocotb.log.info("Sv39 demand %#x -> %#x", pa0, SECOND_PA)
                    demand = True
            if (
                demand
                and int(provider.o_instr_valid.value)
                and int(provider.o_served_word.value) == STRADDLE_VA >> 2
            ):
                assert int(provider.o_instr_word1_ready.value)
                assert int(provider.o_instr.value) == 0x0001_02A0_0513_0001
                delivered = True
            if int(l1i.i_up_req_valid.value) and int(l1i.o_up_req_ready.value):
                address = int(l1i.i_up_req_addr.value)
                l1i_reads.append(address)
                cocotb.log.info("cycle %d L1I request %#x", cycle, address)
            if int(cluster.home_accepted.value):
                address = int(cluster.home_accepted_addr.value)
                home_requests.append(address)
                cocotb.log.info(
                    "cycle %d home request %#x opcode=%d q=%#x",
                    cycle,
                    address,
                    int(cluster.home_accepted_opcode.value),
                    int(cluster.home_accepted_q.value),
                )
            if int(streams.i_miss_valid.value):
                address = int(streams.i_miss_addr.value)
                if_training.append(address)
                cocotb.log.info("cycle %d L2 instruction training %#x", cycle, address)
            if int(soc.i_axi_arvalid.value) and int(soc.o_axi_arready.value):
                address = int(soc.i_axi_araddr.value)
                tag = int(soc.i_axi_arid.value)
                if tag < 32:
                    if address == AXI_ENTRY:
                        assert int(soc.i_axi_arlen.value) == 0
                        assert int(soc.i_axi_arsize.value) == 6
                    cache_reads.append(address)
                cocotb.log.info(
                    "cycle %d CPU AR %#x id=%d len=%d size=%d prot=%#x",
                    cycle,
                    address,
                    tag,
                    int(soc.i_axi_arlen.value),
                    int(soc.i_axi_arsize.value),
                    int(soc.i_axi_arprot.value),
                )
            if int(soc.o_axi_rvalid.value) and int(soc.i_axi_rready.value):
                response = int(soc.o_axi_rresp.value)
                if response:
                    cocotb.log.info(
                        "cycle %d CPU R id=%d resp=%d",
                        cycle,
                        int(soc.o_axi_rid.value),
                        response,
                    )
            if int(cpu.dbg_trap_taken_raw.value):
                traps.append(
                    (
                        int(cpu.dbg_trap_pc_internal.value),
                        int(cpu.dbg_trap_cause_internal.value),
                    )
                )

    task = cocotb.start_soon(monitor())
    try:
        await program.test_real_program.func(dut)
    finally:
        task.cancel()

    assert traps == [(0x4000_1004, 9)], traps
    assert demand and delivered, "missing translated word-1 demand or response"
    assert bare_counts is not None and lookahead, "missing Bare lookahead"
    cocotb.log.info(
        "L2 instruction training addresses %s", [hex(a) for a in if_training]
    )
    ddr_base = 0x8000_0000
    ddr_limit = ddr_base + (4 if room_for_successor else 2) * (1 << 30)
    for (name, addresses), count in zip(buses.items(), bare_counts, strict=True):
        expected_entry = AXI_ENTRY if name == "CPU AR" else ENTRY
        assert expected_entry in addresses[:count], f"{name} missed Bare entry"
        for address in addresses:
            assert ddr_base <= address < ddr_limit, (
                f"{name} outside DDR at {address:#x}"
            )
        if room_for_successor:
            assert SUCCESSOR in addresses[:count], (
                f"{name} missed legal successor {SUCCESSOR:#x}"
            )
    assert SECOND_PA in l1i_reads[bare_counts[0] :], (
        "no L1I demand for translated word 1"
    )


@cocotb.test()
async def fetch_prefetch_physical_limit_carry(dut: Any) -> None:
    """Reject a prefetch past 2 GiB of DDR and require the translated second word."""
    await _run_fetch(dut, room_for_successor=False)


@cocotb.test()
async def fetch_prefetch_physical_limit_carry_4g(dut: Any) -> None:
    """Check both requests with room for the physical successor in DDR."""
    await _run_fetch(dut, room_for_successor=True)
