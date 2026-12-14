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

"""Watch the initial restart and three two-line copies in dma_torture."""

from typing import Any

import cocotb
from cocotb.triggers import RisingEdge


async def check_dma_order(dut: Any) -> None:
    """Sample the engine's register port, coherent requests and raw APLIC source 3."""
    soc = dut.cpu_and_memory_subsystem.soc
    axi = soc.gen_cached_tier.dma_engine
    engine = axi.engine
    scratch = 0x81000000
    # CTRL before START, while BUSY and at completion, then SRC/DST offsets.
    trials = (
        ("irq fill", 0, 1, 0xA, None, 0),
        ("restart", 0xA, 9, 2, None, 0),
        ("forward", 0, 1, 2, 0, 32),
        ("disjoint", 0, 1, 2, 0, 128),
        ("reverse", 0, 1, 2, 32, 0),
    )
    registers: dict[int, int] = {}
    cycle = 0
    for name, before, busy, done, src, dst in trials:
        # Sample the values presented to the flops, including on START itself.
        while True:
            await RisingEdge(dut.i_clk)
            cycle += 1
            assert cycle <= 2_000_000, f"Uncovered DMA START for {name}"
            if int(axi.i_rst.value):
                continue
            assert not int(soc.aplic_inst.i_rd_capture.value), "Unexpected APLIC read"
            assert not int(engine.o_dma_req_valid.value)
            assert int(soc.aplic_inst.i_src.value) >> 2 & 1 == before >> 3
            if before:
                assert int(engine.ctrl_rd.value) == before, "Lost pending completion"
            if int(engine.i_wr_en.value):
                offset = int(engine.i_wr_offset.value)
                data = int(engine.i_wr_data.value)
                if offset == 0:
                    assert data == 1 and int(engine.ctrl_rd.value) == before
                    break
                if offset == 4:
                    assert name != "restart", "ACK before second START"
                registers[offset] = data
        # Copy offsets start past the lower guard at DDR_SCRATCH.
        base = scratch if src is None else scratch + 32
        assert registers[0xC] == base + dst
        if src is None:
            assert registers[0x10] == 0 and registers[0x18] == 0x11223344
            assert registers[0x14] == (5 if name == "irq fill" else 1)
        else:
            assert registers[8] == base + src
            assert registers[0x10] == 64 and registers[0x14] == 0

        events: list[tuple[str, int | None, int]] = []
        start = cycle
        for elapsed in range(1, 16_385):
            await RisingEdge(dut.i_clk)
            cycle += 1
            assert not int(engine.i_wr_en.value)
            assert not int(soc.aplic_inst.i_rd_capture.value)
            ctrl = int(engine.ctrl_rd.value)
            irq = int(soc.aplic_inst.i_src.value) >> 2 & 1
            assert irq == ctrl >> 3
            if int(engine.o_dma_req_valid.value) and int(engine.i_dma_req_ready.value):
                op = "W" if int(engine.o_dma_req_write.value) else "R"
                events.append((op, int(engine.o_dma_req_addr.value) - base, elapsed))
            if int(axi.i_dma_axi_bvalid.value) and int(axi.o_dma_axi_bready.value):
                assert int(axi.i_dma_axi_bresp.value) == 0
                events.append(("B", None, elapsed))
            if not ctrl & 1:
                assert elapsed > 1 and ctrl == done
                break
            assert ctrl == busy
        else:
            raise AssertionError(f"{name} still busy after 16384 clocks")
        lines = int(engine.lines_q.value)
        cocotb.log.info(
            "DMA %s START@%d CTRL=%x->%x->%x source3=%d->%d->%d idle_sample=+%d LINES=%d %s",
            name,
            start,
            before,
            busy,
            ctrl,
            before >> 3,
            busy >> 3,
            irq,
            elapsed,
            lines,
            events,
        )
        if src is None:
            assert not events and lines == 0 and elapsed == 2
        else:
            assert lines == 2
            assert [(op, addr) for op, addr, _ in events] == [
                ("R", src),
                ("W", dst),
                ("B", None),
                ("R", src + 32),
                ("W", dst + 32),
                ("B", None),
            ]
            assert events[2][2] < events[3][2], "Second read did not follow the first B"
