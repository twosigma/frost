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

"""Drive the common-clock cluster and SoC slave through a DDR alias miss."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge

ALIAS = 0xC0000020
SECTOR = 0x80000020
LINE = 0x80000000
FETCH = {34: 0x1000, 35: 0x1020}
LIMIT = 4096
LINE_DATA = int.from_bytes(bytes(range(64, 128)), "little")
BRAM = {
    FETCH[34]: int.from_bytes(bytes(range(32)), "little"),
    FETCH[35]: int.from_bytes(bytes(range(32, 64)), "little"),
}
DWORD_MASK = (1 << 64) - 1


async def _run(dut: Any, fetches: int, warm: bool = False) -> None:
    """Serve one local operation at a time. The RTL owns ARREADY and queuing."""
    for pin in dut:
        if pin._name.startswith("i_"):
            pin.value = 0
    dut.i_rst.value = 1
    dut.i_data_req_addr.value = ALIAS
    dut.i_coherent_req_addr.value = SECTOR
    dut.i_ddr_axi_rdata.value = LINE_DATA
    Clock(dut.i_clk, 2, unit="ns").start()
    for _ in range(4):
        await RisingEdge(dut.i_clk)
    dut.i_rst.value = 0
    home = dut.cluster.gen_coherent_tier.home
    for _ in range(128):
        await RisingEdge(dut.i_clk)
        if int(home.array_init_done.value):
            break
    assert int(home.array_init_done.value)

    # Warm the sector through the real ingress and slave before the alias.
    warming = warm
    dut.i_coherent_req_valid.value = int(warming)
    dut.i_data_req_valid.value = int(not warming)
    target = [32, *list(FETCH)[:fetches]]
    accepted: list[int] = []
    launched: list[int] = []
    replies: list[int] = []
    fills = sent = quiet = 0
    ingress = False
    alias_done = False
    for cycle in range(LIMIT):
        await RisingEdge(dut.i_clk)
        assert not int(dut.o_cache_fatal.value)
        assert not int(dut.cluster.o_axi_awvalid.value)
        assert not int(dut.cluster.o_axi_wvalid.value)
        if int(dut.i_data_req_valid.value) and int(dut.o_data_req_ready.value):
            dut.i_data_req_valid.value = 0
        if int(dut.i_fetch_req_valid.value) and int(dut.o_fetch_req_ready.value):
            sent += 1
            if sent == fetches:
                dut.i_fetch_req_valid.value = 0
                # Start the coherent read on the last hart handshake so a
                # blocked second fetch still contends with the fill on AR.
                assert launched == [ALIAS]
                dut.i_coherent_req_valid.value = 1
                dut.i_coherent_req_non_alloc.value = 1
            else:
                dut.i_fetch_req_id.value = sent
                dut.i_fetch_req_addr.value = FETCH[34 + sent]
        if int(dut.i_coherent_req_valid.value) and int(dut.o_coherent_req_ready.value):
            assert not ingress
            ingress = True
            dut.i_coherent_req_valid.value = 0
            dut._log.info("C%d ingress read %#x warmup=%s", cycle, SECTOR, warming)

        if int(dut.arvalid.value) and int(dut.arready.value):
            rid, addr = int(dut.arid.value), int(dut.araddr.value)
            dut._log.info("C%d AR id=%d addr=%#x", cycle, rid, addr)
            assert not int(dut.arlen.value)
            if rid < 32:
                assert addr == LINE and int(dut.arsize.value) == 6
                assert int(dut.o_ddr_axi_arvalid.value)
                assert int(dut.o_ddr_axi_arid.value) == rid
            else:
                assert addr == (ALIAS if rid == 32 else FETCH[rid])
                assert int(dut.arsize.value) == (3 if rid == 32 else 5)
                accepted.append(rid)
                assert accepted == target[: len(accepted)] and not alias_done
                if rid == 32:
                    dut.i_fetch_req_valid.value = 1
                    dut.i_fetch_req_addr.value = FETCH[34]
                    dut.i_fetch_req_id.value = 0

        if int(dut.i_ddr_axi_rvalid.value) and int(dut.o_ddr_axi_rready.value):
            dut.i_ddr_axi_rvalid.value = 0
        if int(dut.o_ddr_axi_arvalid.value):
            assert not fills and ingress and not int(dut.o_ddr_axi_araddr.value)
            if not warming:
                assert accepted == target and launched == [ALIAS] and not replies
                dut._log.info("C%d fill bypassed pending reads %s", cycle, accepted)
            fills += 1
            dut.i_ddr_axi_rid.value = int(dut.o_ddr_axi_arid.value)
            dut.i_ddr_axi_rvalid.value = 1

        if int(dut.i_local_resp_valid.value) and int(dut.o_local_resp_ready.value):
            dut.i_local_resp_valid.value = 0
        if int(dut.o_local_valid.value):
            addr = int(dut.o_local_addr.value)
            assert not int(dut.o_local_error.value)
            launched.append(addr)
            if addr != ALIAS:
                assert alias_done
                dut.i_local_resp_rdata.value = BRAM[addr]
                dut.i_local_resp_valid.value = 1
        if int(dut.o_coherent_resp_valid.value):
            assert ingress and not int(dut.o_coherent_resp_error.value)
            assert int(dut.o_coherent_resp_id.value) == 8
            sector = int(dut.o_coherent_resp_rdata.value)
            assert sector == LINE_DATA >> 256
            ingress = False
            if warming:
                assert fills == 1
                warming = False
                dut.i_data_req_valid.value = 1
            else:
                assert accepted == target and launched == [ALIAS]
                alias_done = True
                dut.i_local_resp_rdata.value = sector & DWORD_MASK
                dut.i_local_resp_valid.value = 1
        if int(dut.o_data_resp_valid.value):
            assert int(dut.o_data_resp_ok.value)
            data = int(dut.o_data_resp_data.value) >> 256 & DWORD_MASK
            assert data == LINE_DATA >> 256 & DWORD_MASK
            replies.append(32)
        if int(dut.o_fetch_resp_valid.value):
            rid = 34 + int(dut.o_fetch_resp_id.value)
            assert not int(dut.o_fetch_resp_error.value)
            assert int(dut.o_fetch_resp_data.value) == BRAM[FETCH[rid]]
            replies.append(rid)
        assert replies == target[: len(replies)]
        quiet = quiet + 1 if replies == target and int(dut.o_axi_idle.value) else 0
        if quiet == 16:
            assert fills == 1 and alias_done and not ingress
            assert launched == [ALIAS, *list(FETCH.values())[:fetches]]
            dut._log.info("C%d replies=%s warm=%s", cycle, replies, warm)
            return
    raise AssertionError(
        f"No progress in {LIMIT} cycles, {accepted=}, {launched=}, {fills=}, {replies=}"
    )


@cocotb.test()
async def cold_alias_one_fetch(dut: Any) -> None:
    """Check that the DDR fill bypasses one waiting BRAM read."""
    await _run(dut, 1)


@cocotb.test()
async def warm_alias_two_fetches(dut: Any) -> None:
    """Check that a resident sector releases both fetches without a DDR read."""
    await _run(dut, 2, warm=True)


@cocotb.test()
async def clusterfab_alias_two_fetch_progress(dut: Any) -> None:
    """Check that the cold alias fill issues with both fetches queued."""
    await _run(dut, 2)
