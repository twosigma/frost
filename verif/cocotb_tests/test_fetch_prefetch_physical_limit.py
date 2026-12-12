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

"""Exercise the cached fetch successor of the last 32-byte line below 4 GiB."""

from typing import Any

import cocotb
from cocotb.triggers import FallingEdge

from cocotb_tests import test_real_program as program

ENTRY = 0xFFFF_FFE0
SUCCESSOR = 0x1_0000_0000


class UnexpectedFetchSuccessorError(AssertionError):
    """The cached fetch path requested the wrapped successor."""


async def _run_fetch(dut: Any, *, wider_address: bool) -> None:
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
    traps: list[tuple[int, int]] = []

    async def monitor() -> None:
        nonlocal lookahead
        cycle = 0
        while True:
            await FallingEdge(dut.i_clk)
            cycle += 1
            if int(hart.i_rst.value):
                continue
            if int(provider.i_pa_valid.value) and int(provider.i_pa0.value) == ENTRY:
                lookahead |= bool(int(provider.i_line_after_ok.value))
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

    assert not traps, traps
    assert lookahead and ENTRY in l1i_reads, "last line was not fetched with lookahead"
    cocotb.log.info(
        "L2 instruction training addresses %s", [hex(a) for a in if_training]
    )
    zero_requests = [
        name
        for name, addresses in (
            ("L1I", l1i_reads),
            ("home", home_requests),
            ("CPU AR", cache_reads),
        )
        if 0 in addresses
    ]
    cocotb.log.info(
        "Fetch completed without a trap. Address-zero requests: %s", zero_requests
    )
    if zero_requests:
        raise UnexpectedFetchSuccessorError(
            f"Cached fetch successor requested address zero at {', '.join(zero_requests)}"
        )
    if wider_address:
        cocotb.log.info(
            "Legal successor %#x observed at L1I=%s home=%s CPU AR=%s",
            SUCCESSOR,
            SUCCESSOR in l1i_reads,
            SUCCESSOR in home_requests,
            SUCCESSOR in cache_reads,
        )


# The 32-bit cached fetch line increment drops the carry and requests address zero.
@cocotb.test(expect_error=UnexpectedFetchSuccessorError)
async def fetch_prefetch_physical_limit_carry(dut: Any) -> None:
    """Check the successor of the final 2 GiB DDR line for address wrap."""
    await _run_fetch(dut, wider_address=False)


@cocotb.test()
async def fetch_prefetch_physical_limit_carry_4g(dut: Any) -> None:
    """Check the same fetch address with room for the successor in DDR."""
    await _run_fetch(dut, wider_address=True)
