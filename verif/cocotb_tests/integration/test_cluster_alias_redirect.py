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

"""Overlap a DDR alias load with two cold BRAM fetches after an execute redirect.

Hold the cold conditional branch's prediction at not taken until recovery.
"""

from asyncio import CancelledError
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.handle import Force, Release
from cocotb.triggers import RisingEdge

from cocotb_tests.axi.axi_models import AxiSlaveMemory

from cocotb_tests.cache.test_cluster_alias import (
    ALIAS,
    FETCH,
    LIMIT,
    LINE,
    SECTOR,
)
from cocotb_tests.integration.test_ddr_dma_reset import _alias_setup, map_alias
from cocotb_tests.integration.test_platform_dma_reset import _start_dma
from config import RVY
from encoders.instruction_encode import (
    enc_b,
    enc_csr,
    enc_i,
    enc_i_load,
    enc_j,
    enc_r,
    enc_s,
)

VALUE = 0x87654321ABCDEF71
PRIME = 0xC0000080
EARLY_DELAYS = [2, 4, 6, 8, 10, 12]
LATE_DELAYS = [14, 16]
DELAYS = EARLY_DELAYS + LATE_DELAYS


def _program(delay: int) -> list[tuple[int, int]]:
    va, value, mask, counter, base = 5, 6, 7, 8, 9
    # ADD, or with RVY the YADD that keeps the base a pointer.
    add_base = enc_r(0, counter, va, 0, base)
    if RVY:
        add_base = enc_r(3, counter, va, 0, base) & ~0x7F | 0x7B
    # Prime the translation on another line. The zero result feeds both
    # the cold load address and the chain of adds that times the taken BNE.
    words = _alias_setup(va, mask) + [
        enc_i_load(128, va, 3, counter),
        add_base,
        enc_i_load(32, base, 3, value),
    ]
    words += [enc_i(1, counter, 0, counter)] * delay
    words += [enc_b(0, counter, 1, FETCH[34] - len(words) * 4), enc_j(0, 0)]
    # BRAM survives reset. Overwrite branches left by longer programs so
    # speculative fetch cannot warm the target before this branch resolves.
    words += [enc_i(0, 0, 0, 0)] * (max(DELAYS) - delay)
    target = [
        enc_csr(0x300, mask, 3, 0),  # Clear MPRV before writing the byte to UART.
        enc_s(value, va, 0, 0),
        enc_j(0, 0),
    ]
    # Give both complete 32-byte fetches distinct, known contents.
    target += [enc_i(i, 0, 0, 0) for i in range(len(target), 16)]
    return [(4 * i, word) for i, word in enumerate(words)] + [
        (FETCH[34] + 4 * i, word) for i, word in enumerate(target)
    ]


async def _run(
    dut: Any, delay: int, *, fetch_queued_at_fill: bool | None = None
) -> tuple[str, AxiSlaveMemory]:
    image = _program(delay)
    clk = Clock(dut.i_clk, 10, unit="ns")
    clk_div4 = Clock(dut.i_clk_div4, 40, unit="ns")
    ram: AxiSlaveMemory | None = None
    cpu = dut.cpu
    slave = dut.soc.bus_slave
    tier = dut.soc.gen_cached_tier
    if_stage = cpu.hart.cpu_inst.if_stage_inst
    dir_taken = if_stage.dir_taken_f0
    tage_cov = if_stage.f1_tage_cov
    pending: dict[int, int] = {}
    returned: set[int] = set()
    redirected = ingress = overlap = forced = False
    fill_ar_id: int | None = None
    fill_ar_cycle: int | None = None
    fill_ddr_cycle: int | None = None
    second_fetch_ar_cycle: int | None = None
    cancelled = False
    try:
        ram = await _start_dma(
            dut,
            dut.i_clk,
            clock=clk,
            div4_clock=clk_div4,
            image=image,
            reset_ddr=True,
        )
        map_alias(ram, LINE)
        ram.mem.update(
            {SECTOR - LINE + n: b for n, b in enumerate(VALUE.to_bytes(8, "little"))}
        )
        ram.ready_bias = 1.0
        ram.max_latency = 3

        code = dict(image)
        # AXI returns the alias doubleword and fetch lines in their addressed
        # lanes. The fill itself must return the entire 64-byte backing line.
        line = bytes(ram.mem.get(n, 0) for n in range(64))
        expected = {
            PRIME: (64, 0),
            ALIAS: (64, VALUE),
            LINE: (512, int.from_bytes(line, "little")),
        }
        for pc in FETCH.values():
            expected[pc] = (256, sum(code[pc + n] << (8 * n) for n in range(0, 32, 4)))

        # A tagged hit takes priority over the bimodal direction. Suppress both
        # so the cold branch redirects after its prime-load dependency resolves.
        dir_taken.value = Force(0)
        tage_cov.value = Force(0)
        forced = True
        for cycle in range(LIMIT):
            await RisingEdge(dut.i_clk)
            if (
                int(cpu.hart.fetch_redirect.value)
                and int(cpu.hart.cpu_pc_xlen.value) == FETCH[34]
            ):
                if not redirected:
                    dir_taken.value = Release()
                    tage_cov.value = Release()
                redirected = True
                dut._log.info("C%d redirect to %#x", cycle, FETCH[34])
            if int(cpu.o_axi_arvalid.value) and int(cpu.i_axi_arready.value):
                rid = int(cpu.o_axi_arid.value)
                addr = int(cpu.o_axi_araddr.value)
                assert rid not in pending
                if addr in FETCH.values():
                    assert PRIME in returned and redirected, (
                        f"Early target fetch at C{cycle}"
                    )
                    if (
                        rid == 35
                        and addr == FETCH[35]
                        and second_fetch_ar_cycle is None
                    ):
                        assert pending.get(34) == FETCH[34] or FETCH[34] in returned
                        second_fetch_ar_cycle = cycle
                if addr == LINE:
                    assert rid < 32 and pending.get(32) == ALIAS
                    assert fill_ar_cycle is None
                    if fetch_queued_at_fill is not None:
                        assert (pending.get(35) == FETCH[35]) == fetch_queued_at_fill, (
                            f"C{cycle} delay={delay} fill AR id={rid} pending={pending}"
                        )
                    fill_ar_id = rid
                    fill_ar_cycle = cycle
                    dut._log.info(
                        "C%d fill AR id=%d second_fetch_pending=%s",
                        cycle,
                        rid,
                        pending.get(35) == FETCH[35],
                    )
                pending[rid] = addr
                if addr in expected:
                    dut._log.info("C%d AR id=%d addr=%#x", cycle, rid, addr)
            if int(dut.o_ddr_axi_arvalid.value) and int(dut.i_ddr_axi_arready.value):
                if int(dut.o_ddr_axi_araddr.value) == 0:
                    assert fill_ddr_cycle is None
                    assert fill_ar_id is not None and (
                        int(dut.o_ddr_axi_arid.value) == fill_ar_id
                    )
                    fill_ddr_cycle = cycle
                    dut._log.info(
                        "C%d fill DDR AR id=%d second_fetch_left=%s",
                        cycle,
                        fill_ar_id,
                        second_fetch_ar_cycle is not None,
                    )
            if int(cpu.i_axi_rvalid.value) and int(cpu.o_axi_rready.value):
                rid = int(cpu.i_axi_rid.value)
                addr = pending.pop(rid)
                assert int(cpu.i_axi_rlast.value) and not int(cpu.i_axi_rresp.value)
                if addr in expected:
                    width, wanted = expected[addr]
                    data = (int(cpu.i_axi_rdata.value) >> (8 * (addr % 64))) & (
                        (1 << width) - 1
                    )
                    assert data == wanted
                    returned.add(addr)
                    dut._log.info(
                        "C%d R id=%d addr=%#x data=%#x", cycle, rid, addr, data
                    )
            if int(cpu.i_coherent_req_valid.value) and int(
                cpu.o_coherent_req_ready.value
            ):
                if int(cpu.i_coherent_req_addr.value) == SECTOR:
                    assert not ingress and not int(cpu.i_coherent_req_write.value)
                    ingress = True
                    dut._log.info("C%d ingress read %#x", cycle, SECTOR)

            # Both fetches must leave AR while the alias still owns the local port.
            if (
                not overlap
                and pending.get(32) == ALIAS
                and pending.get(34) == FETCH[34]
                and pending.get(35) == FETCH[35]
                and int(tier.alias_wait.value)
                and int(slave.local_busy_q.value)
                and int(slave.local_id_q.value) == 32
                and int(slave.ar_valid_q.value)
                and int(slave.ar_tail_valid_q.value)
            ):
                overlap = True
                dut._log.info("C%d local=32 queued fetches=34,35", cycle)
            if int(dut.o_uart_wr_en.value):
                break
    except CancelledError:
        cancelled = True
        raise
    finally:
        drivers = []
        if ram is not None:
            ram._task.cancel()
            drivers.append(ram._task)
        for clock in (clk, clk_div4):
            task = clock._task
            if task is not None:
                clock.stop()
                drivers.append(task)
        if forced and not redirected:
            dir_taken.value = Release()
            tage_cov.value = Release()
        if not cancelled:
            for task in drivers:
                await task.complete
            for task in drivers:
                if not task.cancelled():
                    task.result()

    assert not ram.violations, ram.violations
    assert not ram.writes
    assert int(dut.o_uart_wr_en.value), (
        f"No UART result in {LIMIT} cycles, pending={pending}"
    )
    assert redirected and ingress and overlap
    fills = [ar for ar in ram.reads if ar[1] == 0]
    byte = int(dut.o_uart_wr_data.value)
    dut._log.info("C%d UART %#x", cycle, byte)
    assert byte == VALUE & 0xFF
    assert len(fills) == 1 and returned == set(expected) and not pending
    assert fill_ar_cycle is not None and fill_ddr_cycle is not None
    assert second_fetch_ar_cycle is not None
    assert fill_ar_cycle <= fill_ddr_cycle
    if fill_ddr_cycle < second_fetch_ar_cycle:
        order = "fill_before_second_fetch"
    elif second_fetch_ar_cycle < fill_ddr_cycle:
        order = "second_fetch_before_fill"
    else:
        order = "same_cycle"
    dut._log.info(
        "delay=%d fill_ar=C%d fill_ddr=C%d second_fetch_ar=C%d order=%s",
        delay,
        fill_ar_cycle,
        fill_ddr_cycle,
        second_fetch_ar_cycle,
        order,
    )
    return order, ram


@cocotb.test(timeout_time=400, timeout_unit="us")
async def redirect_alias_orders(dut: Any) -> None:
    """Check all replies and require both fill and second-fetch orders."""
    counts = {
        "fill_before_second_fetch": 0,
        "second_fetch_before_fill": 0,
        "same_cycle": 0,
    }
    finished_responders: list[tuple[int, AxiSlaveMemory, int, int]] = []
    for delay in DELAYS:
        order, ram = await _run(dut, delay)
        assert ram._task.done(), (
            f"DDR responder for delay={delay} remained active after teardown"
        )
        for prev_delay, prev_ram, prev_reads, prev_r_fires in finished_responders:
            assert (
                len(prev_ram.reads) == prev_reads
                and len(prev_ram.r_fires) == prev_r_fires
            ), (
                f"Earlier DDR responder from delay={prev_delay} answered after "
                f"teardown during delay={delay}: "
                f"reads {prev_reads}->{len(prev_ram.reads)}, "
                f"r_fires {prev_r_fires}->{len(prev_ram.r_fires)}"
            )
        finished_responders.append((delay, ram, len(ram.reads), len(ram.r_fires)))
        counts[order] += 1
    dut._log.info("order counts=%s", counts)
    missing = [
        name
        for name in ("fill_before_second_fetch", "second_fetch_before_fill")
        if counts[name] == 0
    ]
    assert not missing, (
        f"Missing order(s) {missing} in counts={counts}; "
        f"adjust DELAYS={DELAYS} (dependent-add counts before the taken branch) "
        "so both strict orderings occur"
    )


@cocotb.test(skip=not RVY, timeout_time=50, timeout_unit="us")
@cocotb.parametrize(delay=LATE_DELAYS)
async def fill_before_second_fetch(dut: Any, delay: int) -> None:
    """Check the replies when the fill leaves CPU AR before the second fetch."""
    await _run(dut, delay, fetch_queued_at_fill=False)


@cocotb.test(skip=not RVY, timeout_time=50, timeout_unit="us")
@cocotb.parametrize(delay=EARLY_DELAYS)
async def second_fetch_before_fill(dut: Any, delay: int) -> None:
    """Check the replies when both fetches leave CPU AR before the fill."""
    await _run(dut, delay, fetch_queued_at_fill=True)
