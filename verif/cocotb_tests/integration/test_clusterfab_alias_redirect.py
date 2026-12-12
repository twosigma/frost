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

"""Redirect a running hart into two cold BRAM fetches during a DDR alias load."""

from typing import Any

import cocotb
from cocotb.triggers import RisingEdge

from cocotb_tests.cache.test_clusterfab_alias import (
    ALIAS,
    FETCH,
    LIMIT,
    LINE,
    MIN_STABLE,
    SECTOR,
    AliasFetchNoProgress,
    fill_blocked,
)
from cocotb_tests.integration.test_ddr_dma_reset import _alias_setup
from cocotb_tests.integration.test_platform_dma_reset import _start_dma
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


def _program(delay: int) -> list[tuple[int, int]]:
    va, value, mask, counter, base = 5, 6, 7, 8, 9
    # Prime the translation on another line. The zero result feeds both
    # the cold load address and the chain of adds that times the taken BNE.
    words = _alias_setup(va, mask) + [
        enc_i_load(128, va, 3, counter),
        enc_r(0, counter, va, 0, base),
        enc_i_load(32, base, 3, value),
    ]
    words += [enc_i(1, counter, 0, counter)] * delay
    words += [enc_b(0, counter, 1, FETCH[34] - len(words) * 4), enc_j(0, 0)]
    # BRAM survives reset. Overwrite branches left by longer programs so
    # speculative fetch cannot warm the target before this branch resolves.
    words += [enc_i(0, 0, 0, 0)] * (max(LATE_DELAYS) - delay)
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


async def _run(dut: Any, delay: int) -> None:
    image = _program(delay)
    ram = await _start_dma(dut, dut.i_clk, image=image, reset_ddr=True)
    leaf = (1 << 61) | ((LINE >> 12) << 10) | 0xC7
    for offset, word in ((0x1008, leaf), (SECTOR - LINE, VALUE)):
        ram.mem.update(
            {offset + n: b for n, b in enumerate(word.to_bytes(8, "little"))}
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
    cpu = dut.cpu
    slave = dut.soc.bus_slave
    tier = dut.soc.gen_cached_tier
    fabric = cpu.cluster_memory.memory_fabric
    pending: dict[int, int] = {}
    returned: set[int] = set()
    redirected = ingress = held = False
    blocked = 0
    for cycle in range(LIMIT):
        await RisingEdge(dut.i_clk)
        if (
            int(cpu.hart.fetch_redirect.value)
            and int(cpu.hart.cpu_pc_xlen.value) == FETCH[34]
        ):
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
            pending[rid] = addr
            if addr in expected:
                dut._log.info("C%d AR id=%d addr=%#x", cycle, rid, addr)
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
                dut._log.info("C%d R id=%d addr=%#x data=%#x", cycle, rid, addr, data)
        if int(cpu.i_coherent_req_valid.value) and int(cpu.o_coherent_req_ready.value):
            if int(cpu.i_coherent_req_addr.value) == SECTOR:
                assert not ingress and not int(cpu.i_coherent_req_write.value)
                ingress = True
                dut._log.info("C%d ingress read %#x", cycle, SECTOR)

        # Observe the real slave's active owner and waiting AR. A temporary
        # stall is normal when the fill reached DDR before the second fetch.
        waiting = (
            int(cpu.o_axi_arvalid.value)
            and not int(cpu.i_axi_arready.value)
            and int(cpu.o_axi_arid.value) == 35
            and int(cpu.o_axi_araddr.value) == FETCH[35]
            and int(tier.alias_wait.value)
            and int(slave.local_busy_q.value)
            and int(slave.local_id_q.value) == 32
            and int(slave.ar_valid_q.value)
            and int(slave.ar_id_q.value) == 34
        )
        if waiting and not held:
            held = True
            dut._log.info("C%d local=32 slot=34 AR=35 stalled", cycle)
        stuck = waiting and ingress and fill_blocked(fabric)
        if stuck:
            assert int(dut.i_ddr_axi_arready.value) and not int(
                dut.o_ddr_axi_arvalid.value
            )
            assert int(cpu.o_axi_rready.value) and not int(cpu.i_axi_rvalid.value)
        blocked = blocked + 1 if stuck else 0
        if blocked == 1:
            dut._log.info("C%d queued fill %#x, master_ready=0", cycle, LINE)
        if int(dut.o_uart_wr_en.value):
            break

    assert not ram.violations, ram.violations
    assert not ram.writes
    assert redirected and ingress and held
    fills = [ar for ar in ram.reads if ar[1] == 0]
    if int(dut.o_uart_wr_en.value):
        byte = int(dut.o_uart_wr_data.value)
        dut._log.info("C%d UART %#x", cycle, byte)
        assert byte == VALUE & 0xFF
        assert len(fills) == 1 and returned == set(expected) and not pending
        return
    assert blocked >= MIN_STABLE, f"No UART result in {LIMIT} cycles, pending={pending}"
    assert pending == {32: ALIAS, 34: FETCH[34]} and returned == {PRIME}
    assert not fills
    raise AliasFetchNoProgress(blocked)


@cocotb.test(timeout_time=50, timeout_unit="us")
@cocotb.parametrize(delay=LATE_DELAYS)
async def fill_before_second_fetch(dut: Any, delay: int) -> None:
    """Check all replies when the fill reaches DDR before the second fetch."""
    await _run(dut, delay)


@cocotb.test(expect_error=AliasFetchNoProgress, timeout_time=50, timeout_unit="us")
@cocotb.parametrize(delay=EARLY_DELAYS)
async def second_fetch_before_fill(dut: Any, delay: int) -> None:
    """Reproduce the second fetch holding AR before the fill can issue."""
    await _run(dut, delay)
