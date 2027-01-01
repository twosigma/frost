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

"""Replay a DMA completion against the four-way hart's GetMZero completion."""

from collections import defaultdict
from typing import Any

import cocotb
from testrig.cmo import cbo

from cocotb_tests.cache.coherence_oracle import unpack
from cocotb_tests.cache.fence_pair import val
from cocotb_tests.integration.test_coherent_cpu_faults import System, literal
from cocotb_tests.integration.test_cpu_top import load, store

from config import RVY

# RVY capability tags at the end of the D, R, W and G payloads.
CTAG_BITS = 2 if RVY else 0

BLOCK = 0x8000_0000
UPPER = BLOCK + 32
DMA_LINES = (0x8000_1040, 0x8000_1080)
DMA_IDS = (3, 4)
DMA_QS = tuple((2 << 7) | (3 << 5) | (ident << 1) for ident in DMA_IDS)
SIDE = 0x8000_2000
SIDE_DATA = 0x30
GATE = 0x0000_3000
RESULT = 0x4000_0020
DMA_DATAS = (
    int.from_bytes(bytes(range(32)), "little"),
    int.from_bytes(bytes(range(32, 64)), "little"),
)
GET_S, GET_M_ZERO = 0, 10
GRANT_S, GRANT_DATA, GRANT_M_ZERO = 0, 3, 6


def program(s: System, stride: int) -> None:
    """Zero a cold block with one independent load, then evict and reload upper."""
    aliases = [UPPER + n * stride for n in range(1, 5)]
    s.memory.update(enumerate(BLOCK.to_bytes(8, "little"), GATE))
    s.memory.update(enumerate([0xA5] * 64, BLOCK))
    for addr, data in zip(DMA_LINES, DMA_DATAS, strict=True):
        s.memory.update(enumerate(data.to_bytes(32, "little"), addr))
    s.memory.update(enumerate(SIDE_DATA.to_bytes(8, "little"), SIDE))
    for addr, nxt in zip(aliases, [*aliases[1:], UPPER], strict=True):
        s.memory.update(enumerate(nxt.to_bytes(8, "little"), addr))
    s.program(
        literal(10, GATE)
        + literal(11, RESULT)
        + literal(5, aliases[0])
        + literal(12, SIDE)
        + [load(4, 10, 0, 3), cbo("cbo.zero", 4).word, load(16, 12, 0, 3), 0x0330000F]
        + [load(5, 5, 0, 3)] * len(aliases)
        + [load(6, 5, 0, 3), load(7, 4, 0, 3)]
        + [store(6, 11, 0, 3), store(7, 11, 8, 3), 0x0000006F]
    )


class ZeroCompletionTrace:
    """Observe the zero, DMA, and side-load packets at both ends of the hart link."""

    def __init__(self, s: System) -> None:
        """Score the L1D endpoint and the real home interfaces."""
        d = s.dut
        self.s = s
        self.hart = d.hart.gen_coherent_tier.hart_cache
        self.l1d = self.hart.l1d
        self.cluster = d.cluster_memory.gen_coherent_tier
        self.home = self.cluster.home
        self.p = len(self.l1d.i_address)
        self.edges: dict[str, list[int]] = defaultdict(list)
        self.tids: dict[int, int] = {}
        self.home_c_order: list[tuple[int, int, int]] = []
        self.dma_c_by_cycle: dict[int, tuple[int, int]] = {}

    def observe(self) -> None:
        """Sample offers and handshakes before each rising edge."""
        s, l1d, home = self.s, self.l1d, self.home
        d, p, cycle = s.dut, self.p, s.cycle
        if val(l1d.i_write_zero) and val(l1d.i_write_mask):
            assert val(l1d.i_address) == BLOCK
            self.edges["zero write"].append(cycle)
        if val(d.coherent_d_valid) and val(d.coherent_d_ready):
            op, q, addr, *_ = unpack(
                val(d.coherent_d), (4, 9, p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS)
            )
            if addr == BLOCK and q == 0 and op == GET_M_ZERO:
                self.edges["zero D"].append(cycle)
            if addr == UPPER and q < 32 and op == GET_S:
                self.edges["upper D"].append(cycle)
        if val(home.o_g_valid) and val(home.i_g_ready):
            op, q, tid, addr, _, error, _ = unpack(
                val(home.o_g), (3, 9, 6, p, 256, 1, CTAG_BITS)
            )
            if (q, addr) == (0, BLOCK):
                assert not error and op == GRANT_M_ZERO
                self.tids[q] = tid
                self.edges["zero G"].append(cycle)
            elif (q, addr) in zip(DMA_QS, DMA_LINES, strict=True):
                assert not error and op == GRANT_DATA
                self.tids[q] = tid
                self.edges["DMA G"].append(cycle)
            elif addr == SIDE:
                assert not error and op == GRANT_S
                self.edges["side G"].append(cycle)
        if val(l1d.o_c_valid) & val(l1d.i_c_ready) & 1:
            endpoint_c = val(l1d.o_c) & ((1 << (p + 18)) - 1)
            c0 = unpack(endpoint_c, (9, 6, p, 2, 1))
            if (c0[0], c0[2]) == (0, BLOCK):
                assert c0 == (0, self.tids[0], BLOCK, 0, 1)
                self.edges["endpoint C0"].append(cycle)
        if val(d.cm_c_valid):
            cm_c = unpack(val(d.cm_c), (9, 6, p, 2, 1))
            if (cm_c[0], cm_c[2]) == (0, BLOCK):
                assert cm_c == (0, self.tids[0], BLOCK, 0, 1)
                if not val(d.cm_c_ready):
                    self.edges["home C0 stalls"].append(cycle)
        if val(home.i_c_valid) and val(home.o_c_ready):
            q, tid, addr, status, wrote = unpack(val(home.i_c), (9, 6, p, 2, 1))
            if (q, addr) == (0, BLOCK):
                assert (tid, status, wrote) == (self.tids[q], 0, 1)
                assert val(d.cm_c_valid) and val(d.cm_c_ready)
                assert val(home.i_c) == val(d.cm_c)
                self.edges["home C0"].append(cycle)
                self.home_c_order.append((cycle, q, addr))
            elif (q, addr) in zip(DMA_QS, DMA_LINES, strict=True):
                assert (tid, status, wrote) == (self.tids[q], 0, 1)
                assert val(self.cluster.dma_c_valid) and val(self.cluster.dma_c_ready)
                assert val(home.i_c) == val(self.cluster.dma_c)
                self.edges["DMA C"].append(cycle)
                self.home_c_order.append((cycle, q, addr))
                self.dma_c_by_cycle[cycle] = (q, addr)
        if val(home.o_u_valid) and val(home.i_u_ready):
            q, tid, addr = unpack(val(home.o_u), (9, 6, p))
            if (q, addr) == (0, BLOCK):
                assert tid == self.tids[q]
                self.edges["zero U"].append(cycle)
            elif (q, addr) in zip(DMA_QS, DMA_LINES, strict=True):
                assert tid == self.tids[q]
                self.edges["DMA U"].append(cycle)
        if val(l1d.o_w_valid) and val(l1d.i_w_ready):
            _, _, _, addr, data, _, _ = unpack(
                val(l1d.o_w), (1, 1, 1, p, 256, 1, CTAG_BITS)
            )
            if addr == UPPER:
                assert data == 0
                self.edges["upper W"].append(cycle)
        if val(l1d.i_wa_valid) and val(l1d.o_wa_ready):
            _, _, _, addr, absorbed, _, error = unpack(
                val(l1d.i_wa), (1, 1, 1, p, 1, 6, 1)
            )
            if addr == UPPER:
                assert not absorbed and not error
                self.edges["upper WA"].append(cycle)


async def replay(dut: Any, delays: tuple[int, int, int] | None) -> ZeroCompletionTrace:
    """Place DMA read completions beside C0 using only public AXI read delays."""
    s = System(dut)
    s.fast_axi = True
    program(s, val(dut.L1_CACHE_BYTES) // val(dut.L1D_WAYS))
    await s.reset()
    trace = ZeroCompletionTrace(s)
    assert len(trace.hart.completions.i_valid) == 13
    assert len(trace.cluster.completions.i_valid) == 4
    s.before_edge = trace.observe
    # Let the DMA requests cross the reset leaves after cpu_top releases reset.
    for _ in range(8):
        await s.step()
    pending = list(zip(DMA_IDS, DMA_LINES, strict=True))
    held: dict[int, tuple[int, int, int, int]] = {}
    targets = (GATE, *DMA_LINES, SIDE)
    for _ in range(20000):
        if pending and not val(dut.i_coherent_req_valid):
            ident, addr = pending.pop(0)
            dut.i_coherent_req_addr.value = addr
            dut.i_coherent_req_id.value = ident
            dut.i_coherent_req_write.value = 0
            dut.i_coherent_req_wstrb.value = 0
            dut.i_coherent_req_valid.value = 1
        await s.step()
        if len(s.coherent_requests) == len(DMA_LINES) - len(pending):
            dut.i_coherent_req_valid.value = 0
        if s.accepted_read and s.accepted_read[0] in targets:
            addr, ident = s.accepted_read
            assert addr not in held
            held[addr] = s.reads.pop()
            assert held[addr][1] == ident
        if GATE in held and all(addr in held for addr in DMA_LINES):
            s.reads.append((s.cycle + 1, *held.pop(GATE)[1:]))
        if delays is None:
            if trace.edges.get("home C0"):
                for addr in (*DMA_LINES, SIDE):
                    if addr in held:
                        s.reads.append((s.cycle + 1, *held.pop(addr)[1:]))
        else:
            zero_write = trace.edges.get("zero write")
            if zero_write:
                for addr, delay in zip((*DMA_LINES, SIDE), delays, strict=True):
                    if addr in held and s.cycle >= zero_write[0] + delay:
                        trace.edges[f"R {addr:#x}"].append(s.cycle + 1)
                        s.reads.append((s.cycle + 1, *held.pop(addr)[1:]))
        if any(addr == RESULT + 8 for _, addr, _ in s.effects) and (
            len(trace.edges.get("DMA U", ())) == len(DMA_LINES)
        ):
            break
    else:
        raise AssertionError(
            f"Replay timed out: {trace.edges}, AXI {s.transactions[-8:]}"
        )

    assert s.coherent_requests == list(zip(DMA_IDS, DMA_LINES, strict=True))
    assert sorted(s.coherent_responses) == sorted(
        (ident, data, 0) for ident, data in zip(DMA_IDS, DMA_DATAS, strict=True)
    )
    assert [(addr, value) for _, addr, value in s.effects] == [
        (RESULT, 0),
        (RESULT + 8, 0),
    ]
    assert len(trace.edges["endpoint C0"]) == 1
    assert len(trace.edges["home C0"]) == 1
    assert len(trace.edges["DMA C"]) == len(DMA_LINES)
    assert len(trace.edges["zero U"]) == 1
    assert len(trace.edges["upper W"]) == 1
    assert len(trace.edges["upper WA"]) == 1
    assert trace.edges["upper D"]
    assert trace.edges["home C0"][0] < trace.edges["zero U"][0]
    assert trace.edges["home C0"][0] < trace.edges["upper W"][0]
    assert trace.edges["upper W"][0] < trace.edges["upper WA"][0]
    assert trace.edges["upper WA"][0] < trace.edges["upper D"][0]
    dut._log.info(
        "ZERO_C0 delays=%s order=%s edges=%s",
        delays,
        trace.home_c_order,
        dict(trace.edges),
    )
    return trace


@cocotb.test()
async def dma_completion_stalls_getmzero(dut: Any) -> None:
    """Check DMA C transfers while the home stalls the endpoint-zero C."""
    assert (val(dut.L1_CACHE_BYTES), val(dut.L1D_WAYS), val(dut.L1D_NUM_MSHR)) == (
        128 * 1024,
        4,
        8,
    )
    control = await replay(dut, None)
    assert len(control.edges["home C0 stalls"]) == 1
    # C0 comes first. The DMA reads name different lines, so their C transfers
    # may follow in either order: the L1D's page filter can answer the second
    # snapshot without a lookup, which can finish that line first.
    control_order = [entry[1:] for entry in control.home_c_order]
    assert control_order[0] == (0, BLOCK)
    assert sorted(control_order[1:]) == sorted(zip(DMA_QS, DMA_LINES, strict=True))
    assert control.edges["home C0"][0] < control.edges["DMA C"][0]

    # Calibrate the AXI read releases against the control run's uncontended
    # home C0 arrival so CPU or L1D scheduling shifts before GetMZero still
    # place the first DMA C transfer on the first home C0 stall edge.
    control_stall = control.edges["home C0 stalls"][0] - control.edges["zero write"][0]
    link_stages = val(dut.MEMORY_LINK_STAGES)
    if link_stages == 1:
        lead = (25, 19, 7)
    elif link_stages == 0:
        lead = (22, 16, 9)
    else:
        raise AssertionError(f"Unsupported MEMORY_LINK_STAGES={link_stages}")
    dma0_lead, dma1_lead, side_lead = lead
    delays = (
        control_stall - dma0_lead,
        control_stall - dma1_lead,
        control_stall - side_lead,
    )
    assert all(delay >= 0 for delay in delays), (
        f"Unexpected control home C0 lead: link_stages={link_stages} "
        f"control_stall={control_stall} delays={delays} edges={dict(control.edges)}"
    )

    # A pipeline change can move the DMA completions against C0 by a few
    # cycles. Try the calibrated releases first and then their neighbours,
    # nearest first, until the first DMA C takes the edge on which C0 arrives.
    offsets = sorted(
        ((dma, side) for dma in range(-2, 3) for side in range(-2, 3)),
        key=lambda offset: (max(abs(step) for step in offset), offset),
    )
    for dma, side in offsets:
        tried = (delays[0] + dma, delays[1] + dma, delays[2] + side)
        trace = await replay(dut, tried)
        if trace.edges["DMA C"][:1] == trace.edges["home C0 stalls"][:1]:
            break
    overlap = sorted(set(trace.edges["DMA C"]) & set(trace.edges["home C0 stalls"]))
    assert overlap and len(trace.edges["home C0 stalls"]) > 1, (
        f"No DMA C / GetMZero C0 contention: link_stages={link_stages} "
        f"calibrated={delays} last={tried} edges={dict(trace.edges)}"
    )
    assert [entry[1:] for entry in trace.home_c_order] == [
        (DMA_QS[0], DMA_LINES[0]),
        (0, BLOCK),
        (DMA_QS[1], DMA_LINES[1]),
    ]
    assert overlap == [trace.home_c_order[0][0]]
    assert trace.edges["home C0 stalls"] == [
        trace.home_c_order[0][0],
        trace.home_c_order[0][0] + 1,
    ]
    assert trace.home_c_order[1][0] == trace.home_c_order[0][0] + 2
