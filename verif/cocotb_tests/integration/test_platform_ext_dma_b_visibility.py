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


"""Check external DMA write completion at the platform's coherent L2."""

from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.handle import Force, Release
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from cocotb_tests.axi.axi_models import OKAY, SLVERR
from cocotb_tests.axi.test_soc_ext_plugins import DDR_BASE, PackedExtDmaDriver
from cocotb_tests.integration.test_platform_ext_ddr_reset import _boot
from encoders.instruction_encode import enc_j

PORT = 1
WRITE_ID = 13
READ_ID = 10
LINE_BYTES = 32
LINES = 4
STALL_CYCLES = 12
LAST_LINE = (LINES - 1) * LINE_BYTES


@dataclass
class _Access:
    address: int
    ident: int
    write: bool
    accepted: int
    released: int | None = None
    replied: int | None = None


class _Trace:
    """Correlate the actual ingress requests, Releases, and reply IDs."""

    def __init__(
        self,
        dut: Any,
        dma: PackedExtDmaDriver,
        addr: int,
        error: bool,
        beats: list[bytes],
        masks: list[int],
    ) -> None:
        """Observe the four aligned lines from write issue through readback."""
        self.dut = dut
        self.dma = dma
        self.bridge = dut.soc.gen_cached_tier.dma_bridge
        tier = dut.cpu.cluster_memory.gen_coherent_tier
        self.home = tier.home
        self.ingress = tier.gen_dma_ingress.ingress
        self.address_bits = len(self.ingress.i_req_addr)
        self.addr = addr
        self.error = error
        self.beats = beats
        self.masks = masks
        self.lines: list[_Access] = []
        self.cycle = 0
        self.aw: list[int] = []
        self.w: list[tuple[int, int]] = []
        self.ar: list[int] = []
        self.b: list[int] = []
        self.r: list[tuple[int, int]] = []

    def out(self, field: str, width: int = 1) -> int:
        """Read a field at the outside of the DMA port's register slice."""
        return self.dma.get_lane(f"o_ext_dma_{field}", PORT, width)

    def drive(self, field: str, value: int) -> None:
        """Drive one input at the outside of the DMA port's register slice."""
        self.dma.set_lane(f"i_ext_dma_{field}", PORT, value)

    def _in(self, field: str) -> int:
        return self.dma.get_lane(f"i_ext_dma_{field}", PORT, 1)

    def release_fields(self, packet: int) -> tuple[int, int]:
        """Unpack addr and q.id from the coherent U packet."""
        address = packet & ((1 << self.address_bits) - 1)
        # coh_u_t carries q, the six-bit tid, then addr. q ends in id, epoch.
        ident = (packet >> (self.address_bits + 6 + 1)) & 0xF
        return address, ident

    def _sample_line_port(self) -> None:
        ingress = self.ingress
        if int(ingress.i_req_valid.value):
            index = len(self.lines)
            write = index < LINES
            beat = index % LINES
            assert write or (self.ar and index < 2 * LINES), "unexpected line offer"
            addr = int(ingress.i_req_addr.value)
            ident = int(ingress.i_req_id.value)
            assert bool(int(ingress.i_req_write.value)) == write
            assert addr == self.addr + beat * LINE_BYTES, f"line {index} at {addr:#x}"
            if write:
                mask = self.masks[beat]
                data = int(ingress.i_req_data.value).to_bytes(LINE_BYTES, "little")
                assert int(ingress.i_req_mask.value) == mask
                for lane, value in enumerate(self.beats[beat]):
                    if mask & (1 << lane):
                        assert data[lane] == value, f"line {index}, byte {lane}"
            if int(ingress.o_req_ready.value):
                self.lines.append(_Access(addr, ident, write, self.cycle))

        if int(ingress.i_u_valid.value) and int(ingress.o_u_ready.value):
            addr, ident = self.release_fields(int(ingress.i_u.value))
            owners = [
                line
                for line in self.lines
                if (line.address, line.ident) == (addr, ident) and line.released is None
            ]
            assert len(owners) == 1, f"unexpected Release for {addr:#x}, ID {ident}"
            owners[0].released = self.cycle

        if int(ingress.o_resp_valid.value):
            ident = int(ingress.o_resp_id.value)
            owners = [
                line
                for line in self.lines
                if line.ident == ident and line.replied is None
            ]
            assert len(owners) == 1, f"unexpected line reply for ID {ident}"
            line = owners[0]
            if line.write:
                assert line.released is not None and line.released < self.cycle, (
                    f"line {line.address:#x}, ID {ident} replied at cycle {self.cycle} "
                    f"with Release at {line.released}"
                )
            failed = self.error and line.write and line.address == self.addr + LAST_LINE
            assert int(ingress.o_resp_error.value) == int(failed)
            line.replied = self.cycle

    async def run(self) -> None:
        """Count AXI handshakes and assert ordering on each rising edge."""
        while True:
            await RisingEdge(self.dut.i_clk)
            self.cycle += 1
            if self._in("awvalid") and self.out("awready"):
                self.aw.append(self.cycle)
            if self._in("wvalid") and self.out("wready"):
                self.w.append((self.cycle, self._in("wlast")))
            if self._in("arvalid") and self.out("arready"):
                self.ar.append(self.cycle)
            if int(self.bridge.o_axi_bvalid.value) or self.out("bvalid"):
                assert (
                    len(self.w) == LINES
                    and len(self.lines) >= LINES
                    and all(
                        line.replied is not None and line.replied < self.cycle
                        for line in self.lines[:LINES]
                    )
                ), f"early BVALID at cycle {self.cycle}, lines={self.lines}"
            if self.out("bvalid"):
                assert not self.b, f"extra BVALID after cycle {self.b[0]}"
                if self._in("bready"):
                    self.b.append(self.cycle)
            if self.out("rvalid"):
                assert self.ar and len(self.r) < LINES, "unexpected external RVALID"
                if self._in("rready"):
                    self.r.append((self.cycle, self.out("rlast")))
            for channel in ("bvalid", "rvalid"):
                assert not self.dma.get_lane(f"o_ext_dma_{channel}", 1 - PORT, 1)
            self._sample_line_port()


async def _delay_release(trace: _Trace) -> None:
    clk, home, ingress = trace.dut.i_clk, trace.home, trace.ingress
    target = trace.addr + LAST_LINE
    for _ in range(400):
        await FallingEdge(clk)
        if int(ingress.i_u_valid.value):
            packet = int(home.o_u.value)
            addr, ident = trace.release_fields(packet)
            if addr == target:
                break
    else:
        raise AssertionError(
            "cover: the real home did not offer the last write Release"
        )

    assert len(trace.lines) == LINES and len(trace.w) == LINES, (
        "cover: the last Release must be delayed past all four W transfers"
    )
    assert [last for _, last in trace.w] == [0, 0, 0, 1]
    assert trace.lines[-1].ident == ident and int(ingress.o_u_ready.value)
    assert int(ingress.i_u.value) == packet
    assert all(line.replied is not None for line in trace.lines[:-1]), (
        f"cover: earlier line replies did not precede the withheld Release: {trace.lines}"
    )
    # Drive backpressure at the ingress READY output so the home and the
    # completion reserve see the same U handshake while the offer is held.
    ingress.o_u_ready.value = Force(0)
    try:
        for _ in range(STALL_CYCLES):
            await RisingEdge(clk)
            assert int(home.o_u_valid.value) and int(home.o_u.value) == packet, (
                "home changed its held Release"
            )
            assert int(ingress.i_u_valid.value) and int(ingress.i_u.value) == packet, (
                "ingress lost the held Release"
            )
            assert not int(ingress.o_u_ready.value) and not int(home.i_u_ready.value)
            assert trace.lines[-1].replied is None
        trace.dut._log.info(
            "DMA_RELEASE_HOLD addr=%#x id=%d WLAST=%d hold=%d cycles earlier_replies=%s",
            target,
            ident,
            trace.w[-1][0],
            STALL_CYCLES,
            [line.replied for line in trace.lines[:-1]],
        )
    finally:
        await FallingEdge(clk)
        ingress.o_u_ready.value = Release()


async def _accept_b(trace: _Trace, resp: int) -> None:
    def check_b() -> None:
        got = (
            trace.out("bvalid"),
            trace.out("bid", trace.dma.id_bits),
            trace.out("bresp", 2),
        )
        assert got == (1, WRITE_ID, resp), (
            f"held B changed at cycle {trace.cycle}: {got}"
        )

    clk = trace.dut.i_clk
    for _ in range(400):
        await RisingEdge(clk)
        if trace.out("bvalid"):
            break
    else:
        raise AssertionError("BVALID missing after the last line reply")
    for cycle in range(STALL_CYCLES):
        assert not trace._in("bready"), "cover: BREADY was high during the stall"
        check_b()
        if cycle + 1 < STALL_CYCLES:
            await RisingEdge(clk)
    await FallingEdge(clk)
    trace.drive("bready", 1)
    await RisingEdge(clk)
    check_b()


async def _check_readback(trace: _Trace, expected: list[bytes]) -> None:
    clk = trace.dut.i_clk
    # Present AR at the first opportunity after the B handshake.
    await FallingEdge(clk)
    for field, value in (
        ("arid", READ_ID),
        ("araddr", trace.addr),
        ("arlen", LINES - 1),
        ("arsize", 5),
        ("arburst", 1),
        ("arcache", 0xF),
        ("arvalid", 1),
        ("rready", 1),
    ):
        trace.drive(field, value)
    for _ in range(120):
        await RisingEdge(clk)
        if trace.out("arready"):
            break
    else:
        raise AssertionError("readback AR timed out")
    await FallingEdge(clk)
    trace.drive("arvalid", 0)

    for index, data in enumerate(expected):
        stall = STALL_CYCLES if index in (1, 3) else 0
        trace.drive("rready", int(not stall))
        for _ in range(400):
            await RisingEdge(clk)
            if trace.out("rvalid"):
                break
        else:
            raise AssertionError(f"readback R beat {index} timed out")

        for cycle in range(stall + 1):
            got = (
                trace.out("rvalid"),
                trace.out("rid", trace.dma.id_bits),
                trace.out("rresp", 2),
                trace.out("rlast"),
                trace.out("rdata", 256),
            )
            want = (
                1,
                READ_ID,
                OKAY,
                int(index == LINES - 1),
                int.from_bytes(data, "little"),
            )
            assert got == want, f"R beat {index}, held cycle {cycle}: {got} != {want}"
            if cycle < stall:
                await FallingEdge(clk)
                trace.drive("rready", int(cycle == stall - 1))
                await RisingEdge(clk)
        await FallingEdge(clk)


@cocotb.test()
@cocotb.parametrize(error=[False, True])
async def b_visibility_after_delayed_release(dut: Any, error: bool) -> None:
    """Check ordered DMA write completion and propagation of a last-line error."""
    offset = 0x1000
    addr = DDR_BASE + offset
    assert addr % 128 == 0 and int(dut.L2_LINE_BYTES.value) == LINE_BYTES
    seed = bytes(range(LINES * LINE_BYTES))
    ram = await _boot(
        dut, [enc_j(0, 0)], dict(enumerate(seed, offset)), ddr_line_bytes=LINE_BYTES
    )
    dma = PackedExtDmaDriver(dut)
    # Warm the first three lines. The partial last beat needs a real DDR
    # fill, which also provides the end-to-end error injection point.
    warm = await dma.read_burst(PORT, READ_ID, addr, 3, cache=0xF)
    assert warm == seed[:LAST_LINE]
    await ClockCycles(dut.i_clk, 20)
    warm_reads = len(ram.reads)
    if error:
        ram.error_lines.add(offset + LAST_LINE)
    masks = [0xFFFF_FFFF, 0xA55A_6699, 0xFFFF_FFFF, 0x0FF0_C33C]
    beats = [
        bytes(byte ^ 0xFF for byte in seed[start : start + LINE_BYTES])
        for start in range(0, len(seed), LINE_BYTES)
    ]
    expected = [
        bytes(
            byte if mask & (1 << lane) else seed[index * LINE_BYTES + lane]
            for lane, byte in enumerate(beat)
        )
        for index, (beat, mask) in enumerate(zip(beats, masks, strict=True))
    ]

    trace = _Trace(dut, dma, addr, error, beats, masks)
    monitor = cocotb.start_soon(trace.run())
    try:
        await dma.write_burst(PORT, WRITE_ID, addr, beats, masks, wait_b=False)
        await _delay_release(trace)
        assert any(
            entry[1] == offset + LAST_LINE for entry in ram.reads[warm_reads:]
        ), "cover: the last partial write did not fill a cold DDR line"
        await _accept_b(trace, SLVERR if error else OKAY)
        if not error:
            await _check_readback(trace, expected)
        trace.drive("rready", 1)
        await ClockCycles(dut.i_clk, 24)
        await FallingEdge(dut.i_clk)
        assert len(trace.aw) == len(trace.b) == 1
        assert len(trace.w) == LINES
        assert len(trace.ar) == int(not error)
        assert [last for _, last in trace.r] == ([] if error else [0, 0, 0, 1])
        if not error:
            assert trace.ar[0] == trace.b[0] + 1, "cover: AR immediately after B"
        assert len(trace.lines) == (LINES if error else 2 * LINES)
        assert all(
            line.released is not None and line.replied is not None
            for line in trace.lines
        )
        assert not int(trace.ingress.occupied_q.value)
        assert not ram.violations, ram.violations
        dut._log.info(
            "DMA_B_VISIBILITY error=%d aw=%s w=%s b=%s ar=%s r=%s lines=%s",
            error,
            trace.aw,
            trace.w,
            trace.b,
            trace.ar,
            trace.r,
            trace.lines,
        )
    finally:
        monitor.cancel()
