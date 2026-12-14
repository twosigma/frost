#    Copyright (c) 2026 John Goodacre.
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

"""Check Zicbom write-backs against the behavioral DDR model.

A program opens a window by writing sscratch with

    bits 63:48  0xCB0C (the window marker)
    bits 47:40  a sequence number (a new value opens a new window)
    bits 39:38  the expectation: 1 the window must write the line to DDR,
                0 it must not, 2 either, 3 an eviction must write the line
    bits 35:0   the 64-byte line's physical address

and closes it by writing any value without the marker. The program fences
before closing a window, so a CMO's write-back, which precedes its completion,
lands inside it. The watch checks the home's request against program
stores and pairs independent AW and W handshakes in bus order. Only a
successful B before GrantAck (for maintenance) and window close counts.
FROST_CMO_DDR_MIN_WINDOWS
(default 1) is the number of windows the program must open.
FROST_CMO_DDR_MIN_EVICTIONS (default 0) requires that many eviction windows,
each with a write-back of its marked line. Unrelated DDR writes cannot satisfy it.
"""

from collections import defaultdict, deque
import os
import re
from typing import Any

import cocotb
from cocotb.triggers import RisingEdge

from .coherence_oracle import Demand, unpack

MARKER = 0xCB0C
DDR_BASE = 0x80000000
EXPECT_NAME = {0: "none", 1: "write-back", 2: "either", 3: "eviction write-back"}


class CmoDdrWatch:
    """Attribute behavioral-DDR writes to the program's CMO windows."""

    def __init__(self, dut: Any) -> None:
        """Observe the CPU and DDR interfaces in their own clock domains."""
        self.cpu_clk = (
            dut.i_cpu_clk if os.environ.get("FROST_CPU_PERIOD_PS") else dut.i_clk
        )
        self.ddr_clk = dut.i_clk
        top = dut.cpu_and_memory_subsystem
        self.soc = top.soc
        self.bus = self.soc.gen_behavioral_ddr.ddr_model
        self.cluster = top.cpu.cluster_memory
        self.home = self.cluster.gen_coherent_tier.home
        self.scratch = top.cpu.hart.cpu_inst.csr_file_inst.sscratch
        self.p = len(self.cluster.i_coherent_d) - 312
        self.min_windows = int(os.environ.get("FROST_CMO_DDR_MIN_WINDOWS", "1"))
        self.min_evictions = int(os.environ.get("FROST_CMO_DDR_MIN_EVICTIONS", "0"))
        self.clear()

    def clear(self) -> None:
        """Start a fresh program, including new AXI and CMO histories."""
        self.windows: list[list[int]] = []
        self.current: list[int] | None = None
        self.marker = 0
        self.aw: deque[tuple[int, int, list[int] | None]] = deque()
        self.w: deque[tuple[int, int]] = deque()
        self.pending: dict[int, deque[tuple[int, list[int] | None]]] = defaultdict(
            deque
        )
        self.cmo: Demand | None = None
        self.ack = False
        self.issued = False
        self.expected = 0

    def mark(self, marker: int) -> None:
        """Open and close windows on the hart's sscratch transitions."""
        if marker == self.marker:
            return
        if self.current is not None:
            window = self.current
            assert self.cmo is None and (window[1] == 3 or self.ack), window
            assert self.issued == bool(window[3]), ("unanswered write", window)
            assert window[3] == int(window[1] in (1, 3)) or window[1] == 2, window
        self.marker = marker
        self.current = None
        self.issued = self.ack = False
        if marker >> 48 == MARKER:
            seq, kind = (marker >> 40) & 255, (marker >> 38) & 3
            line = marker & ((1 << 36) - 1) & ~63
            self.expected = self.image(seq, kind, line)
            self.current = [seq, kind, line, 0]
            self.windows.append(self.current)

    def image(self, seq: int, kind: int, line: int) -> int:
        """Reconstruct the stores in svpbmt_cmo_test and cbo_zero_pages."""
        if line >= 0x82000000:
            flags = os.environ.get("EXTRA_CFLAGS", "")
            match = re.search(r"-DCBO_PAGES_ROUNDS=(\d+)", flags)
            rounds = int(match[1]) if match else 16
            stride = 32 if "-DCBO_PAGES_OBJ=32" in flags else 256
            visit, page = divmod(seq, rounds)
            base = (0xFFFFFFD800000000, 0xFFFFFFC000000000, 0xFFFFFFE000000000)[
                (page + visit) % 3
            ]
            va = base + line - DDR_BASE
            # The freelist fills one dword per object after clearing the page.
            return sum((va + off + stride) << (8 * off) for off in range(0, 64, stride))
        index = (line - 0x81100000) // 64
        assert index in range(9) and seq in (index * 2, index * 2 + 1, 18 + index)
        base = 0xBA5E000000000000 | index << 8
        dirty = 0xD1D7000000000011 | index << 8
        words = [base + i for i in range(8)]
        if kind != 3 or self.windows[2 * index][1] == 1:
            words[0], words[7] = dirty, dirty ^ ((1 << 64) - 1)
            if seq % 2 or kind == 3:
                words[1] = words[7] ^ 0x5A5A
        if kind == 3:
            words[2] = 0xE71C000000000000 | index
        return sum(word << (64 * i) for i, word in enumerate(words))

    def writeback(self, line: int, mask: int, data: int) -> None:
        """Classify the home request before it can enter the AXI queues."""
        window = self.current
        if window is None or window[2] != line:
            return
        assert not self.issued and not self.ack and window[1] != 0, window
        assert (self.cmo is None) == (window[1] == 3), ("wrong cause", window)
        assert mask == (1 << 64) - 1 and data == self.expected, (
            window,
            hex(mask),
            hex(data),
            hex(self.expected),
        )
        self.issued = True

    def grant(self, packet: tuple[int, ...]) -> None:
        """Require write visibility by the GrantAck handshake."""
        assert self.current and self.cmo
        self.cmo.check_grant(packet, 64)
        if self.current[1] == 1 or self.issued:
            assert self.current[3] == 1, ("CMO grant before B", self.current)
        self.ack = True
        self.cmo = None

    async def hart(self) -> None:
        """Follow the request, home writeback and acknowledgement."""
        c, h = self.cluster, self.home
        while True:
            await RisingEdge(self.cpu_clk)
            if c.i_rst.value:
                continue
            self.mark(int(self.scratch.value))
            if self.current is None:
                continue
            if c.i_coherent_d_valid.value and c.o_coherent_d_ready.value:
                d = Demand.decode(int(c.i_coherent_d.value), self.p)
                if d.opcode in (11, 12, 13):
                    assert self.cmo is None and not self.ack and self.current[1] != 3
                    assert d.address & ~63 == self.current[2]
                    self.cmo = d
            if (
                h.o_mem_req_valid.value
                and h.i_mem_req_ready.value
                and h.o_mem_req_write.value
            ):
                self.writeback(
                    int(h.o_mem_req_addr.value),
                    int(h.o_mem_req_mask.value),
                    int(h.o_mem_req_data.value),
                )
            if self.cmo and c.o_coherent_g_valid.value and c.i_coherent_g_ready.value:
                g = unpack(int(c.o_coherent_g.value), (3, 9, 6, self.p, 256, 1))
                if g[1] == self.cmo.q:
                    self.grant(g)

    def address(self, ident: int, line: int, length: int, size: int) -> None:
        """Freeze attribution at AW, independently of W timing."""
        assert line % 64 == length == 0 and size == 6, (ident, line, length, size)
        window = self.current if self.current and line == self.current[2] else None
        if window:
            assert self.issued and not self.ack and window[3] == 0, window
        self.aw.append((ident, line, window))
        self.pair()

    def beat(self, data: int, mask: int, last: int) -> None:
        """Retain W even when the corresponding AW is still stalled."""
        assert last == 1 and mask == (1 << 64) - 1, (last, hex(mask))
        self.w.append((data, mask))
        self.pair()

    def pair(self) -> None:
        """Match the oldest AW and W and enqueue a debt for that BID."""
        if self.aw and self.w:
            ident, line, window = self.aw.popleft()
            data, _ = self.w.popleft()
            if window:
                assert window is self.current and data == self.expected, (
                    window,
                    hex(data),
                    hex(self.expected),
                )
            self.pending[ident].append((line, window))

    def response(self, ident: int, status: int) -> None:
        """Only B for an earlier complete transfer counts."""
        assert self.pending.get(ident) and status == 0, (ident, status)
        line, window = self.pending[ident].popleft()
        if not self.pending[ident]:
            del self.pending[ident]
        if window:
            assert window is self.current and window[2] == line and not window[3]
            window[3] += 1

    async def run(self) -> None:
        """Check responses before accepting any new AW or W on this edge."""
        cocotb.start_soon(self.hart())
        b = self.bus
        while True:
            await RisingEdge(self.ddr_clk)
            if b.i_rst.value:
                continue
            if b.o_axi_bvalid.value and b.i_axi_bready.value:
                self.response(int(b.o_axi_bid.value), int(b.o_axi_bresp.value))
            if b.i_axi_awvalid.value and b.o_axi_awready.value:
                self.address(
                    int(b.i_axi_awid.value),
                    int(b.i_axi_awaddr.value) + DDR_BASE,
                    int(b.i_axi_awlen.value),
                    int(self.soc.axi_awsize.value),
                )
            if b.i_axi_wvalid.value and b.o_axi_wready.value:
                self.beat(
                    int(b.i_axi_wdata.value),
                    int(b.i_axi_wstrb.value),
                    int(self.soc.axi_wlast.value),
                )

    def verify(self) -> None:
        """Fail any window whose DDR writes break its expectation."""
        assert self.current is None and not (self.aw or self.w or self.pending), (
            self.current,
            self.aw,
            self.w,
            self.pending,
        )
        bad = []
        for seq, expect, line, writes in self.windows:
            if (expect in (1, 3) and writes == 0) or (expect == 0 and writes != 0):
                bad.append(
                    f"window {seq} line {line:#x}: expected {EXPECT_NAME[expect]}, "
                    f"{writes} successful DDR write(s)"
                )
        cocotb.log.info(
            f"cmo_ddr_watch: {len(self.windows)} window(s), "
            f"{sum(1 for w in self.windows if w[3])} with a write of the line"
        )
        evictions = [w for w in self.windows if w[1] == 3]
        cocotb.log.info(
            f"cmo_ddr_watch: {len(evictions)} eviction window(s), "
            f"{sum(1 for w in evictions if w[3])} with a write of the line, "
            f"{sum(w[3] for w in evictions)} successful DDR write(s)"
        )
        assert len(self.windows) >= self.min_windows, (
            f"cmo_ddr_watch: {len(self.windows)} window(s) < {self.min_windows}"
        )
        assert len(evictions) >= self.min_evictions, (
            f"cmo_ddr_watch: {len(evictions)} eviction window(s) < {self.min_evictions}"
        )
        assert not bad, "cmo_ddr_watch: " + "; ".join(bad)
