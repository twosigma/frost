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

"""Check unmapped device stores and strict-port acquire ordering at the CPU AXI boundary.

The acquire cases check both architectural RVWMO outcomes and this design's
read-hold policy (bus AR order, AW-before-AR, and unconstrained SC success),
where another RVWMO implementation could legally replay or fail SC spuriously.
"""

from typing import Any

import cocotb
from cocotb_tests.integration.test_cpu_top import (
    System,
    addi,
    load,
    pointers,
    store,
    trap_program,
)

FLAG_ADDR = 0x20000
DATA_ADDR = 0x20040
DIV_X5_X12_X13 = (0x01 << 25) | (13 << 20) | (12 << 15) | (4 << 12) | (5 << 7) | 0x33
OR_X12_X12_X15 = (15 << 20) | (12 << 15) | (6 << 12) | (12 << 7) | 0x33
LR_W_X15_X10 = (0x08 << 25) | (0 << 20) | (10 << 15) | (2 << 12) | (15 << 7) | 0x2F
LR_W_AQ_X6_X10 = (0x0A << 25) | (0 << 20) | (10 << 15) | (2 << 12) | (6 << 7) | 0x2F
SC_W_AQ_X6_X16_X10 = (
    (0x0E << 25) | (16 << 20) | (10 << 15) | (2 << 12) | (6 << 7) | 0x2F
)
FENCE_RR = 0x0220000F


def _put_word(mem: dict[int, int], addr: int, val: int) -> None:
    for i, b in enumerate(val.to_bytes(4, "little")):
        mem[addr + i] = b


@cocotb.test()
async def unmapped_device_store_faults_without_an_axi_transaction(dut: Any) -> None:
    """Trap an untranslated store outside configured Device regions before AXI."""
    s = System(dut)
    body = [0x40100237] + pointers(4)
    fault_pc = trap_program(s, body + [store(0, 4, 0, 2)]) + 4 * len(body)
    await s.reset()
    await s.until_write(0x40000020)
    values = {addr: value for _, addr, value in s.effects}
    assert values[0x40000010] == 7
    assert values[0x40000018] == fault_pc
    assert values[0x40000020] == 0x40100000
    assert 0x40000008 not in values
    assert not any(addr == 0x40100000 for _, _, addr, *_ in s.transactions)


@cocotb.test()
async def strict_fence_rr_orders_younger_load(dut: Any) -> None:
    """Control: FENCE R,R holds a younger strict-Normal load until the older read."""
    s = System(dut)
    s.fast_axi = True
    _put_word(s.memory, FLAG_ADDR, 0)
    _put_word(s.memory, DATA_ADDR, 0)
    published = False

    def peer() -> None:
        nonlocal published
        if not published and any(
            kind == "read" and addr == DATA_ADDR for _, kind, addr, *_ in s.transactions
        ):
            published = True
            _put_word(s.memory, DATA_ADDR, 1)
            _put_word(s.memory, FLAG_ADDR, 1)

    s.before_edge = peer
    s.program(
        [
            0x400000B7,  # lui x1, 0x40000
            0x00020537,  # lui x10, 0x20 (FLAG_ADDR)
            addi(11, 10, DATA_ADDR - FLAG_ADDR),  # x11 = DATA_ADDR
            0x00100637,  # lui x12, 0x100
            addi(13, 0, 3),
            addi(16, 0, 1),
            DIV_X5_X12_X13,
            load(6, 10, 0, 2),
            FENCE_RR,
            load(7, 11, 0, 2),
            store(6, 1, 0x10, 2),
            store(7, 1, 0x18, 2),
            store(16, 1, 0x20, 2),
            0x0000006F,
        ]
    )
    await s.reset()
    await s.until_write(0x40000020)
    values = {addr: value for _, addr, value in s.effects}
    flag, data = values[0x40000010], values[0x40000018]
    flag_cycs = [c for c, k, a, *_ in s.transactions if k == "read" and a == FLAG_ADDR]
    data_cycs = [c for c, k, a, *_ in s.transactions if k == "read" and a == DATA_ADDR]
    assert flag_cycs and data_cycs and flag_cycs[0] < data_cycs[0], (
        f"FENCE R,R reordered reads: flag={flag} data={data} "
        f"flag_cycs={flag_cycs} data_cycs={data_cycs}"
    )
    assert (flag, data) != (1, 0), (flag, data)


async def _ordered_peer(
    dut: Any, sc: bool, width: int, rl: bool, fail: bool = False
) -> None:
    """Two ordered peer accesses at fixed cycles. The peer never writes a reserved word.

    In addition to checking RVWMO value outcomes, the bus AR order, AW-before-AR,
    and SC-success checks assert this design's acquire-hold policy rather than
    universal RVWMO requirements (replay or spurious SC failure can be legal on
    other designs).
    """
    s = System(dut)
    s.fast_axi = True
    _put_word(s.memory, FLAG_ADDR, 0)
    _put_word(s.memory, DATA_ADDR, 0)
    width_bits = (width == 8) << 12
    rl_bit = int(rl) << 25
    code = [
        0x400000B7,
        0x00020537,
        addi(11, 10, DATA_ADDR - FLAG_ADDR),
        0x00100637,
        addi(13, 0, 3),
        addi(16, 0, 1),
    ]
    if sc:
        code += [
            LR_W_X15_X10 | (0 if fail else width_bits),
            OR_X12_X12_X15,
            DIV_X5_X12_X13,
            SC_W_AQ_X6_X16_X10 | width_bits | rl_bit,
        ]
    else:
        code += [DIV_X5_X12_X13, LR_W_AQ_X6_X10 | width_bits | rl_bit]
    code += [
        load(7, 11, 0, 2),
        store(6, 1, 0x10, 2),
        store(7, 1, 0x18, 2),
        store(16, 1, 0x20, 2),
        0x0000006F,
    ]
    s.program(code)
    peer_start = 67 if sc else 59
    peer_flag = None

    def peer() -> None:
        nonlocal peer_flag
        if s.cycle == peer_start:
            _put_word(s.memory, DATA_ADDR, 1)
        if s.cycle == peer_start + 1:
            if sc:
                peer_flag = s.memory[FLAG_ADDR]
            else:
                _put_word(s.memory, FLAG_ADDR, 1)

    s.before_edge = peer
    await s.reset()
    await s.until_write(0x40000020)
    while sc and peer_flag is None:
        await s.step()
    values = {addr: value for _, addr, value in s.effects}
    result, data = values[0x40000010], values[0x40000018]
    events = [
        (c, k, hex(a), 1 << size)
        for c, k, a, size, *_ in s.transactions
        if a in (FLAG_ADDR, DATA_ADDR)
    ]
    dut._log.info(
        "Peer case sc=%s width=%s rl=%s fail=%s peer_start=%s peer_flag=%s "
        "result=%s data=%s bus=%s",
        sc,
        width,
        rl,
        fail,
        peer_start,
        peer_flag,
        result,
        data,
        events,
    )
    if sc:
        assert peer_flag is not None
        if fail:
            assert result != 0 and not any(k == "write" for _, k, *_ in events)
        else:
            wr_cycs = [
                c for c, k, a, *_ in s.transactions if k == "write" and a == FLAG_ADDR
            ]
            rd_cycs = [
                c for c, k, a, *_ in s.transactions if k == "read" and a == DATA_ADDR
            ]
            assert result == 0 and s.memory[FLAG_ADDR] == 1
            assert (peer_flag, data) != (0, 0), (
                "SC.aqrl and peer both observed old values"
            )
            assert wr_cycs and rd_cycs and wr_cycs[0] < rd_cycs[0], (
                f"SC.aqrl reordered younger load: wr_cycs={wr_cycs} rd_cycs={rd_cycs}"
            )
    else:
        flag_cycs = [
            c for c, k, a, *_ in s.transactions if k == "read" and a == FLAG_ADDR
        ]
        data_cycs = [
            c for c, k, a, *_ in s.transactions if k == "read" and a == DATA_ADDR
        ]
        assert (result, data) != (1, 0), "LR acquire saw publication with old data"
        assert flag_cycs and data_cycs and flag_cycs[0] < data_cycs[0], (
            f"LR acquire reordered younger load: flag_cycs={flag_cycs} "
            f"data_cycs={data_cycs}"
        )


@cocotb.test()
async def peer_lr_w_aq(dut: Any) -> None:
    """RVWMO PPO 5: LR.W.aq orders a younger load against an ordered peer."""
    await _ordered_peer(dut, False, 4, False)


@cocotb.test()
async def peer_lr_w_aqrl(dut: Any) -> None:
    """RVWMO PPO 5: LR.W.aqrl orders a younger load against an ordered peer."""
    await _ordered_peer(dut, False, 4, True)


@cocotb.test()
async def peer_lr_d_aq(dut: Any) -> None:
    """RVWMO PPO 5: LR.D.aq orders a younger load against an ordered peer."""
    await _ordered_peer(dut, False, 8, False)


@cocotb.test()
async def peer_lr_d_aqrl(dut: Any) -> None:
    """RVWMO PPO 5: LR.D.aqrl orders a younger load against an ordered peer."""
    await _ordered_peer(dut, False, 8, True)


@cocotb.test()
async def peer_sc_w_aqrl(dut: Any) -> None:
    """RVWMO PPO 5: successful SC.W.aqrl orders a younger load against an ordered peer."""
    await _ordered_peer(dut, True, 4, True)


@cocotb.test()
async def peer_sc_d_aqrl(dut: Any) -> None:
    """RVWMO PPO 5: successful SC.D.aqrl orders a younger load against an ordered peer."""
    await _ordered_peer(dut, True, 8, True)


@cocotb.test()
async def peer_failed_sc_d_aqrl(dut: Any) -> None:
    """Failed SC.D.aqrl after mismatched-width LR.W writes nothing and still commits."""
    await _ordered_peer(dut, True, 8, True, fail=True)
