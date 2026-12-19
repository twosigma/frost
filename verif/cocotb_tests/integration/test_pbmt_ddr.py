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

"""Trace fenced Svpbmt alias loads through the coherent home to DDR."""

from typing import Any

import cocotb
from cocotb.triggers import RisingEdge

from cocotb_tests.cache.home_progress import DMA_READ
from cocotb_tests.cache.l2_index import l2_set
from cocotb_tests.integration.memory_order import SPIN
from cocotb_tests.integration.pbmt import (
    DDR_BASE,
    FENCE_IORW,
    S_PC,
    enter_supervisor,
    map_page,
    put64,
    retired_pcs,
)
from cocotb_tests.integration.test_cpu_top import load, store
from cocotb_tests.integration.test_platform_dma_reset import _start_dma


@cocotb.test()
@cocotb.parametrize(attribute=["NC", "IO"])
async def pbmt_alias_loads_share_l2_line(dut: Any, attribute: str) -> None:
    """Require two coherent reads, one cold way-0 fill and a resident hit."""
    assert int(dut.CACHED_SIZE_BYTES.value) == 1 << 30
    pa, value = 0x81000000, 0x11223344556677A5
    alias = pa | (1 << 30)
    body = [
        load(5, 10, 0, 3),
        FENCE_IORW,
        load(6, 10, 0, 3),
        store(5, 1, 0, 0),  # Report both low bytes through UART.
        store(6, 1, 0, 0),
        SPIN,
    ]
    image = [(4 * i, word) for i, word in enumerate(enter_supervisor())]
    image += [(S_PC + 4 * i, word) for i, word in enumerate(body)]
    ram = await _start_dma(dut, dut.i_clk, image=image, reset_ddr=True)
    map_page(ram.mem, pa, attribute, base=DDR_BASE)
    put64(ram.mem, pa - DDR_BASE, value)

    bridge = dut.soc.gen_cached_tier.dma_bridge
    tier = dut.cpu.cluster_memory.gen_coherent_tier
    home = tier.home
    ingress = tier.gen_dma_ingress.ingress
    geometry = (
        int(dut.L2_CACHE_BYTES.value),
        int(dut.L2_WAYS.value),
        int(dut.L2_LINE_BYTES.value),
    )
    aliases, transfers, ids, requests = [], [], [], []
    replies: list[int] = []
    fills, hits, reads = [], [], []
    commits: list[tuple[int, int]] = []
    reported = []
    for cycle in range(8000):
        await RisingEdge(dut.i_clk)
        commits.extend((cycle, pc) for pc in retired_pcs(dut.cpu))
        if int(dut.soc.gen_cached_tier.alias_start.value):
            assert not int(dut.soc.local_write.value)
            assert int(dut.soc.local_size.value) == 3
            assert int(dut.soc.local_addr.value) == alias
            aliases.append(cycle)
        if bridge.i_axi_arvalid.value and bridge.o_axi_arready.value:
            assert bridge.i_axi_araddr.value == pa
            assert bridge.i_axi_arlen.value == 0 and bridge.i_axi_arsize.value == 3
            assert bridge.i_axi_arcache.value == 0
            transfers.append(cycle)
        if int(ingress.accept_request.value):
            assert not int(ingress.i_req_write.value)
            assert int(ingress.i_req_non_alloc.value)
            assert int(ingress.i_req_addr.value) == pa
            ids.append(int(ingress.i_req_id.value))
        if int(home.o_accepted.value) and int(home.o_accepted_addr.value) == pa:
            assert int(home.o_accepted_opcode.value) == DMA_READ
            requests.append(cycle)
        if int(ingress.o_resp_valid.value):
            assert not int(ingress.o_resp_error.value)
            assert int(ingress.o_resp_id.value) == ids[len(replies)]
            assert int(ingress.o_resp_data.value) & ((1 << 64) - 1) == value
            replies.append(cycle)
        if int(home.array_claim.value):
            addr = int(home.decision_addr.value)
            if addr == pa:
                assert home.decision_opcode.value == DMA_READ
                assert home.array_way.value == 0
                if home.decision_fill.value:
                    fills.append(cycle)
                if home.decision_hit.value:
                    hits.append(cycle)
            elif home.decision_fill.value:
                assert l2_set(addr, *geometry) != l2_set(pa, *geometry)
        if int(home.o_mem_req_valid.value) and int(home.i_mem_req_ready.value):
            if int(home.o_mem_req_addr.value) == pa:
                assert not int(home.o_mem_req_write.value)
                reads.append(cycle)
        if int(dut.o_uart_wr_en.value):
            reported.append(int(dut.o_uart_wr_data.value))
            if len(reported) == 2:
                break
    else:
        raise AssertionError(
            f"Missing UART results: {commits=} {aliases=} {reads=} {reported=}"
        )

    # The slave sees DDR offsets. Exclude unrelated page-table traffic.
    ar = [r for r in ram.reads if r[1] == pa - DDR_BASE]
    dut._log.info(
        f"PBMT {attribute} PA={pa:#x} {alias=:#x} {aliases=} {transfers=} {ids=} "
        f"DMARead={requests} {replies=} {commits=} {fills=} {hits=} "
        f"home_reads={reads} DDR_AR={ar}"
    )
    assert not ram.violations, ram.violations
    assert not ram.writes
    assert reported == [value & 255] * 2
    assert [pc for _, pc in commits] == [S_PC, S_PC + 4, S_PC + 8]
    assert (
        len(aliases) == len(transfers) == len(ids) == len(requests) == len(replies) == 2
    )
    for i in range(2):
        assert aliases[i] < transfers[i] < requests[i] < replies[i] < commits[2 * i][0]
    assert commits[1][0] < aliases[1]
    assert len(ar) == len(reads) == len(fills) == 1
    assert ar[0][2:] == (0, 6, 1)  # One 64-byte INCR beat.
    assert requests[0] < fills[0] < reads[0] < replies[0]
    assert any(requests[1] < hit < replies[1] for hit in hits)
