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
lands inside it. The watch pairs the DDR model's accepted AW addresses with W
beats, attributes each write of a window's line to that window, and verify()
fails a window whose writes break its expectation. FROST_CMO_DDR_MIN_WINDOWS
(default 1) is the number of windows the program must open.
FROST_CMO_DDR_MIN_EVICTIONS (default 0) requires that many eviction windows,
each with a write-back of its marked line. For svpbmt_cmo_test all nine
evictions must transfer the marked word at offset 16 and receive an OKAY
response on the matching AXI ID.
"""

import os
from typing import Any

import cocotb
from cocotb.triggers import RisingEdge

MARKER = 0xCB0C
DDR_BASE = 0x80000000
EXPECT_NAME = {0: "none", 1: "write-back", 2: "either", 3: "eviction write-back"}


class CmoDdrWatch:
    """Attribute behavioral-DDR writes to the program's CMO windows."""

    def __init__(self, dut: Any, *, svpbmt: bool = False) -> None:
        """Resolve the DDR model's write channel and the hart's sscratch."""
        base = "cpu_and_memory_subsystem.soc.gen_behavioral_ddr.ddr_model"
        cpu = "cpu_and_memory_subsystem.cpu.hart.cpu_inst"
        self.dut = dut
        self.svpbmt = svpbmt
        self.signals = {}
        for name, path in (
            ("awv", f"{base}.i_axi_awvalid"),
            ("awr", f"{base}.o_axi_awready"),
            ("awa", f"{base}.i_axi_awaddr"),
            ("awid", f"{base}.i_axi_awid"),
            ("wv", f"{base}.i_axi_wvalid"),
            ("wr", f"{base}.o_axi_wready"),
            ("data", f"{base}.i_axi_wdata"),
            ("strb", f"{base}.i_axi_wstrb"),
            ("bv", f"{base}.o_axi_bvalid"),
            ("br", f"{base}.i_axi_bready"),
            ("bid", f"{base}.o_axi_bid"),
            ("resp", f"{base}.o_axi_bresp"),
            ("ss", f"{cpu}.csr_file_inst.sscratch"),
        ):
            handle = dut
            for part in path.split("."):
                handle = getattr(handle, part)
            self.signals[name] = handle
        self.min_windows = int(os.environ.get("FROST_CMO_DDR_MIN_WINDOWS", "1"))
        self.min_evictions = int(os.environ.get("FROST_CMO_DDR_MIN_EVICTIONS", "0"))
        self.clear()

    def clear(self) -> None:
        """Forget every window (a new run)."""
        # window: [sequence, expectation, line, writes]
        self.windows: list[list[int]] = []
        self.current: list[int] | None = None
        self.addresses: list[tuple[int, int]] = []
        self.beats: list[tuple[int, int]] = []
        self.responses: dict[int, list[int]] = {}
        self.marker = 0

    def _read(self, name: str) -> int:
        value = self.signals[name].value
        return int(value) if value.is_resolvable else 0

    async def run(self) -> None:
        """Watch every clock edge."""
        while True:
            await RisingEdge(self.dut.i_clk)
            mark = self._read("ss")
            if mark != self.marker:
                self.marker = mark
                if (mark >> 48) == MARKER:
                    self.current = [
                        (mark >> 40) & 0xFF,
                        (mark >> 38) & 3,
                        mark & ((1 << 36) - 1) & ~63,
                        0,
                    ]
                    self.windows.append(self.current)
                else:
                    self.current = None
            if self.responses and self._read("bv") and self._read("br"):
                window = self.responses.pop(self._read("bid"), None)
                if window is not None:
                    assert self._read("resp") == 0, (
                        f"DDR write failed for {window[2]:#x}"
                    )
                    window[3] += 1
            # The model takes one W beat per AW. Either may arrive first.
            if self._read("awv") and self._read("awr"):
                self.addresses.append(
                    (self._read("awa") + DDR_BASE, self._read("awid"))
                )
            if self._read("wv") and self._read("wr"):
                self.beats.append((self._read("data"), self._read("strb")))
            if self.addresses and self.beats:
                addr, tag = self.addresses.pop(0)
                data, strb = self.beats.pop(0)
                window = self.current
                if window is None or (addr & ~63) != window[2]:
                    continue
                if self.svpbmt and window[1] == 3:
                    index = (window[2] - 0x81100000) // 64
                    assert addr == window[2] and 0 <= index < 9, (
                        f"eviction address {addr:#x}"
                    )
                    assert strb == (1 << 64) - 1, f"eviction {addr:#x} WSTRB {strb:#x}"
                    word = (data >> 128) & ((1 << 64) - 1)
                    assert word == 0xE71C000000000000 | index, (
                        f"eviction {addr:#x} WDATA bytes 16..23 {word:#x}"
                    )
                    assert tag not in self.responses, f"reused pending DDR ID {tag}"
                    self.responses[tag] = window
                else:
                    window[3] += 1

    def verify(self) -> None:
        """Fail any window whose DDR writes break its expectation."""
        bad = []
        for seq, expect, line, writes in self.windows:
            if (expect in (1, 3) and writes == 0) or (expect == 0 and writes != 0):
                bad.append(
                    f"window {seq} line {line:#x}: expected {EXPECT_NAME[expect]}, "
                    f"{writes} DDR write beat(s)"
                )
        cocotb.log.info(
            f"cmo_ddr_watch: {len(self.windows)} window(s), "
            f"{sum(1 for w in self.windows if w[3])} with a write of the line"
        )
        evictions = [w for w in self.windows if w[1] == 3]
        cocotb.log.info(
            f"cmo_ddr_watch: {len(evictions)} eviction window(s), "
            f"{sum(1 for w in evictions if w[3])} with a write of the line, "
            f"{sum(w[3] for w in evictions)} DDR write beat(s)"
        )
        assert len(self.windows) >= self.min_windows, (
            f"cmo_ddr_watch: {len(self.windows)} window(s) < {self.min_windows}"
        )
        assert len(evictions) >= self.min_evictions, (
            f"cmo_ddr_watch: {len(evictions)} eviction window(s) < {self.min_evictions}"
        )
        if self.svpbmt:
            assert not self.responses, f"unanswered DDR writes: {self.responses}"
            assert sorted(w[2] for w in evictions) == [
                0x81100000 + i * 64 for i in range(9)
            ]
        assert not bad, "cmo_ddr_watch: " + "; ".join(bad)
