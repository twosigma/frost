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

"""Test line_port_axi_bridge resets against a continuously running AXI slave.

The DDR controller and interconnect remain active during CPU image-load and
ndmreset resets. The Python slave pairs independent AW and W beats in
arrival order and resets only with i_axi_rst. Across CPU reset, presented
beats must obey AXI's VALID-until-READY rule, stale responses must not
reach the line port, and no request issues until the slave has answered
every transaction from before the reset. AXI reset withdraws beats and
clears pending work.
"""

from collections import deque
from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge, Timer

from cocotb_tests.axi.axi_models import bus_rng
from cocotb_tests.clock_start import start_clock_low
from config import RVY

CLOCK_PERIOD_NS = 10
# The bridge's width below the L2: one 64-byte line per beat (the registry
# builds the bridge with LINE_BYTES=64).
LINE_BYTES = 64
BASE_ADDR = 0x8000_0000
FULL_STRB = (1 << LINE_BYTES) - 1
RESP_TIMEOUT_CYCLES = 200
RESET_CYCLES = 3


class _AxiSlave:
    """Single-beat AXI4 slave reset only by i_axi_rst.

    Drive ready at falling edges and sample handshakes after settling for
    the next rising edge. Queue AW and W separately, pair them in arrival
    order, update byte-addressed memory, and respond on B. Respond to AR
    on R after a delay.

    Check that VALID and payload remain stable until acceptance. During
    i_axi_rst, require all master VALIDs low and drop queued work.
    """

    def __init__(self, dut: Any) -> None:
        """Start the slave; all ready lines begin high."""
        self._dut = dut
        self.awready = True
        self.wready = True
        self.arready = True
        self.aw: deque[tuple[int, int]] = deque()  # (id, addr)
        self.w: deque[tuple[int, int]] = deque()  # (data, strb)
        self.mem: dict[int, int] = {}  # byte address (AXI side) -> byte
        self.performed: list[tuple[int, int, int]] = []  # (addr, data, strb)
        self.reads: list[tuple[int, int]] = []  # accepted AR beats (id, addr)
        self.read_cycles: list[int] = []  # the cycle each AR beat was accepted
        self.r_done: list[tuple[int, int]] = []  # (cycle, id) of each R handshake
        self.r_delay = 4  # cycles from an AR handshake to its R
        self.b_delay = 1
        self.b_done: list[tuple[int, int]] = []
        self._b: deque[tuple[int, int]] = deque()  # (due cycle, ID)
        self._r: deque[tuple[int, int, int]] = deque()  # (due cycle, id, data)
        self.violations: list[str] = []
        self.cycle = 0
        self._held: dict[str, tuple[int, ...] | None] = {
            "aw": None,
            "w": None,
            "ar": None,
        }
        self._task = cocotb.start_soon(self._run())

    def read_line(self, addr: int) -> int:
        """Return the line at an AXI-side address from the slave's memory."""
        return sum(self.mem.get(addr + b, 0) << (8 * b) for b in range(LINE_BYTES))

    def _check_held(self, channel: str, valid: int, payload: tuple[int, ...]) -> None:
        held = self._held[channel]
        if held is not None and (not valid or payload != held):
            self.violations.append(
                f"cycle {self.cycle}: {channel} dropped or changed before its handshake"
            )

    async def _run(self) -> None:
        dut = self._dut
        while True:
            await FallingEdge(dut.i_clk)
            self.cycle += 1
            # The ready values driven now decide this cycle's handshakes; a
            # test that changes them later in this timestep takes effect at
            # the next falling edge.
            awready, wready, arready = self.awready, self.wready, self.arready
            dut.i_axi_awready.value = int(awready)
            dut.i_axi_wready.value = int(wready)
            dut.i_axi_arready.value = int(arready)
            # Allow a reset driven at this same falling edge to settle before
            # offering either response. CPU reset alone leaves AXI running.
            await Timer(1, unit="ps")
            active = not int(dut.i_axi_rst.value)
            b_id = (
                self._b[0][1]
                if active and self._b and self._b[0][0] <= self.cycle
                else None
            )
            dut.i_axi_bvalid.value = int(b_id is not None)
            dut.i_axi_bid.value = b_id or 0
            dut.i_axi_bresp.value = 0
            r = (
                self._r[0]
                if active and self._r and self._r[0][0] <= self.cycle
                else None
            )
            dut.i_axi_rvalid.value = int(r is not None)
            dut.i_axi_rid.value = r[1] if r else 0
            dut.i_axi_rdata.value = r[2] if r else 0
            dut.i_axi_rresp.value = 0
            dut.i_axi_rlast.value = 1
            await ReadOnly()
            awvalid = int(dut.o_axi_awvalid.value)
            wvalid = int(dut.o_axi_wvalid.value)
            arvalid = int(dut.o_axi_arvalid.value)
            if int(dut.i_axi_rst.value):
                if awvalid or wvalid or arvalid:
                    self.violations.append(
                        f"cycle {self.cycle}: a VALID was high in reset"
                    )
                self._held = {"aw": None, "w": None, "ar": None}
                self.aw.clear()
                self.w.clear()
                self._b.clear()
                self._r.clear()
                continue
            aw = (int(dut.o_axi_awid.value), int(dut.o_axi_awaddr.value))
            w = (int(dut.o_axi_wdata.value), int(dut.o_axi_wstrb.value))
            ar = (int(dut.o_axi_arid.value), int(dut.o_axi_araddr.value))
            aw_payload = (
                *aw,
                int(dut.o_axi_awcache.value),
                int(dut.o_axi_awlen.value),
                int(dut.o_axi_awsize.value),
                int(dut.o_axi_awburst.value),
            )
            ar_payload = (
                *ar,
                int(dut.o_axi_arcache.value),
                int(dut.o_axi_arlen.value),
                int(dut.o_axi_arsize.value),
                int(dut.o_axi_arburst.value),
            )
            w_payload = (*w, int(dut.o_axi_wlast.value))
            for valid, payload in ((awvalid, aw_payload), (arvalid, ar_payload)):
                if valid:
                    assert payload[1] % LINE_BYTES == 0 and payload[3:] == (0, 6, 1), (
                        payload
                    )
            if wvalid:
                assert w_payload[-1] == 1, "missing WLAST"
            self._check_held("aw", awvalid, aw_payload)
            self._check_held("w", wvalid, w_payload)
            self._check_held("ar", arvalid, ar_payload)
            self._held["aw"] = aw_payload if awvalid and not awready else None
            self._held["w"] = w_payload if wvalid and not wready else None
            self._held["ar"] = ar_payload if arvalid and not arready else None
            if awvalid and awready:
                self.aw.append(aw)
            if wvalid and wready:
                self.w.append(w)
            if arvalid and arready:
                rid, addr = ar
                self.reads.append(ar)
                self.read_cycles.append(self.cycle)
                self._r.append((self.cycle + self.r_delay, rid, self.read_line(addr)))
            if b_id is not None and int(dut.o_axi_bready.value):
                self._b.popleft()
                self.b_done.append((self.cycle, b_id))
            if r is not None and int(dut.o_axi_rready.value):
                self._r.popleft()
                self.r_done.append((self.cycle, r[1]))
            while self.aw and self.w:
                wid, addr = self.aw.popleft()
                data, strb = self.w.popleft()
                for b in range(LINE_BYTES):
                    if (strb >> b) & 1:
                        self.mem[addr + b] = (data >> (8 * b)) & 0xFF
                self.performed.append((addr, data, strb))
                self._b.append((self.cycle + self.b_delay, wid))

    def stop(self) -> None:
        """Stop the slave."""
        self._task.cancel()


@dataclass
class _Request:
    epoch: int
    ident: int
    write: bool
    offset: int
    cache: int
    data: int
    mask: int
    pending: set[str]


class _ResponseLog:
    """Follow each accepted line through split AXI issue and CPU publication."""

    def __init__(self, dut: Any) -> None:
        self._dut = dut
        self.cycle = 0
        self.epoch = 0
        self.live: dict[int, _Request] = {}
        self.issue: dict[str, _Request] = {}
        self.publish: dict[bool, _Request] = {}
        self.image: dict[int, int] = {}
        self.responses: list[tuple[int, int, int]] = []
        self._task = cocotb.start_soon(self._run())

    def _accept_line(self) -> None:
        d = self._dut
        write = bool(d.i_req_write.value)
        ident = int(d.i_req_id.value)
        assert ident not in self.live
        assert all(req.ident != ident for req in self.publish.values())
        req = _Request(
            self.epoch,
            ident,
            write,
            int(d.i_req_addr.value) - BASE_ADDR,
            int(d.i_req_cache.value),
            int(d.i_req_wdata.value),
            int(d.i_req_wstrb.value),
            {"aw", "w"} if write else {"ar"},
        )
        self.live[ident] = req
        for ch in req.pending:
            assert ch not in self.issue
            self.issue[ch] = req

    def _check_issue(self, ch: str) -> None:
        d = self._dut
        valid = int(getattr(d, f"o_axi_{ch}valid").value)
        assert valid == (ch in self.issue), (self.cycle, ch, self.issue)
        if not valid:
            return
        req = self.issue[ch]
        if ch == "w":
            assert int(d.o_axi_wstrb.value) == req.mask
            assert int(d.o_axi_wdata.value) == req.data
        else:
            addr = tuple(
                int(getattr(d, f"o_axi_{ch}{f}").value) for f in ("id", "addr", "cache")
            )
            assert addr == (req.ident, req.offset, req.cache)
        if int(getattr(d, f"i_axi_{ch}ready").value):
            del self.issue[ch]
            req.pending.remove(ch)
            if not req.pending:
                if req.write:
                    for n in range(LINE_BYTES):
                        if req.mask & (1 << n):
                            self.image[req.offset + n] = (req.data >> (8 * n)) & 255
                else:
                    req.data = sum(
                        self.image.get(req.offset + n, 0) << (8 * n)
                        for n in range(LINE_BYTES)
                    )

    def _reply(self, ch: str) -> None:
        d = self._dut
        if not int(getattr(d, f"i_axi_{ch}valid").value):
            return
        ident = int(getattr(d, f"i_axi_{ch}id").value)
        req = self.live[ident]
        assert not req.pending and req.write == (ch == "b")
        if int(getattr(d, f"o_axi_{ch}ready").value):
            del self.live[ident]
            if req.epoch == self.epoch:
                assert req.write not in self.publish
                self.publish[req.write] = req

    async def _run(self) -> None:
        d = self._dut
        while True:
            await FallingEdge(d.i_clk)
            self.cycle += 1
            # The slave gates this cycle's offers after reset settles.
            # Sample the pins at the accepting edge, before flop updates.
            await RisingEdge(d.i_clk)
            cpu_reset = int(d.i_rst.value)
            if cpu_reset:
                self.epoch += 1
                self.publish.clear()
            if int(d.i_axi_rst.value):
                assert not int(d.i_axi_bvalid.value) and not int(d.i_axi_rvalid.value)
                assert not int(d.o_req_ready.value)
                self.issue.clear()
                self.live.clear()
                self.publish.clear()
                continue
            if cpu_reset or any(req.epoch != self.epoch for req in self.live.values()):
                assert not int(d.o_req_ready.value), (
                    f"cycle {self.cycle}: line admission before stale AXI debt drained: {self.live}"
                )
            if not cpu_reset:
                # R has priority at the registered, single response port.
                assert int(d.o_resp_valid.value) == bool(self.publish), (
                    self.cycle,
                    self.publish,
                )
                if self.publish:
                    req = self.publish.pop(min(self.publish))
                    assert int(d.o_resp_id.value) == req.ident and not int(
                        d.o_resp_error.value
                    )
                    data = int(d.o_resp_rdata.value)
                    if not req.write:
                        assert data == req.data
                    self.responses.append((self.cycle, req.ident, data))
            self._reply("r")
            self._reply("b")
            for ch in ("ar", "aw", "w"):
                self._check_issue(ch)
            if int(d.i_req_valid.value) and int(d.o_req_ready.value):
                self._accept_line()

    async def drain(self) -> None:
        """Reject duplicates and any forgotten line, beat or response."""
        for _ in range(8):
            await RisingEdge(self._dut.i_clk)
        await FallingEdge(self._dut.i_clk)
        assert not self.live and not self.issue and not self.publish

    async def wait_for(self, req_id: int, after: int) -> int:
        """Wait for a response with req_id later than cycle `after`; return rdata."""
        for _ in range(RESP_TIMEOUT_CYCLES):
            for cycle, rid, rdata in self.responses:
                if rid == req_id and cycle > after:
                    return rdata
            await FallingEdge(self._dut.i_clk)
        raise AssertionError(f"no line-port response for id {req_id}")

    def stop(self) -> None:
        """Stop recording."""
        self._task.cancel()


def _pattern(seed: int) -> int:
    return int.from_bytes(
        bytes([(seed * 29 + b * 7) & 0xFF for b in range(LINE_BYTES)]), "little"
    )


async def _start(dut: Any) -> tuple[_AxiSlave, _ResponseLog]:
    """Start with both sides of AXI in reset before testing CPU-only resets."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_axi_rst.value = 1
    dut.i_req_valid.value = 0
    dut.i_req_write.value = 0
    dut.i_req_addr.value = 0
    dut.i_req_wdata.value = 0
    dut.i_req_wstrb.value = 0
    dut.i_req_id.value = 0
    dut.i_req_cache.value = 3
    if RVY:
        dut.i_req_wctag.value = 0
        dut.i_axi_ruser.value = 0
    assert int(dut.LINE_BYTES.value) == LINE_BYTES, (
        "build the bridge with LINE_BYTES=64"
    )
    slave = _AxiSlave(dut)
    log = _ResponseLog(dut)
    await _reset(dut)
    dut.i_axi_rst.value = 0
    return slave, log


async def _reset(dut: Any) -> None:
    """Hold the bridge's reset for RESET_CYCLES cycles, driven at falling edges."""
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 1
    for _ in range(RESET_CYCLES):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0


async def _fire(
    dut: Any, *, write: bool, addr: int, req_id: int, wdata: int = 0, cache: int = 3
) -> None:
    """Present one line request and return in the cycle after it fired."""
    await FallingEdge(dut.i_clk)
    dut.i_req_valid.value = 1
    dut.i_req_write.value = int(write)
    dut.i_req_addr.value = addr
    dut.i_req_wdata.value = wdata
    dut.i_req_wstrb.value = FULL_STRB if write else 0
    dut.i_req_id.value = req_id
    dut.i_req_cache.value = cache
    await Timer(1, unit="ns")
    for _ in range(RESP_TIMEOUT_CYCLES):
        if int(dut.o_req_ready.value):
            break
        await FallingEdge(dut.i_clk)
        await Timer(1, unit="ns")
    else:
        raise AssertionError(f"request id {req_id} never accepted")
    await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_req_valid.value = 0
    assert int((dut.o_axi_awcache if write else dut.o_axi_arcache).value) == cache


async def _cycles(dut: Any, n: int) -> None:
    for _ in range(n):
        await FallingEdge(dut.i_clk)


@cocotb.test()
async def cache_attributes_hold_across_independent_stalls(dut: Any) -> None:
    """Each address channel holds its accepted request's cache attribute."""
    slave, log = await _start(dut)
    slave.awready = False
    slave.arready = False
    await _fire(dut, write=True, addr=BASE_ADDR, req_id=0, wdata=7, cache=15)
    await _fire(dut, write=False, addr=BASE_ADDR + LINE_BYTES, req_id=1, cache=3)
    dut.i_req_cache.value = 7
    for _ in range(8):
        await _cycles(dut, 1)
        assert int(dut.o_axi_awvalid.value) and int(dut.o_axi_awcache.value) == 15
        assert int(dut.o_axi_arvalid.value) and int(dut.o_axi_arcache.value) == 3
    await _reset(dut)
    assert int(dut.o_axi_awcache.value) == 15
    assert int(dut.o_axi_arcache.value) == 3
    slave.awready = True
    slave.arready = True
    await _cycles(dut, 40)
    await log.drain()
    assert not slave.violations, slave.violations


@cocotb.test()
async def test_reset_between_aw_and_w_keeps_writes_paired(dut: Any) -> None:
    """A reset after AW is accepted but before W leaves no orphaned address.

    The slave takes AW and holds off W, the bridge resets, then W is
    accepted. The held W must pair with its own AW, and the next write must
    land at its own address and complete; the first write's response is
    stale after the reset and must not reach the line port.
    """
    slave, log = await _start(dut)
    first = (BASE_ADDR + 0x100, _pattern(1))
    second = (BASE_ADDR + 0x200, _pattern(2))

    slave.wready = False
    await _fire(dut, write=True, addr=first[0], req_id=1, wdata=first[1])
    await _cycles(dut, 3)
    assert len(slave.aw) == 1 and not slave.w, "AW was not accepted ahead of W"
    await _reset(dut)
    reset_end = log.cycle
    await _cycles(dut, 2)
    slave.wready = True

    await _fire(dut, write=True, addr=second[0], req_id=2, wdata=second[1])
    await log.wait_for(2, after=reset_end)
    await _cycles(dut, 8)

    assert [rid for cycle, rid, _ in log.responses if cycle > reset_end] == [2]
    assert not slave.violations, "; ".join(slave.violations)
    assert slave.performed == [
        (first[0] - BASE_ADDR, first[1], FULL_STRB),
        (second[0] - BASE_ADDR, second[1], FULL_STRB),
    ], f"writes paired wrongly: {[(hex(a), hex(d)) for a, d, _ in slave.performed]}"
    assert slave.read_line(second[0] - BASE_ADDR) == second[1]
    assert all(rid != 1 for cycle, rid, _ in log.responses if cycle > reset_end), (
        "the stale response of the write interrupted by the reset reached the line port"
    )
    await log.drain()
    assert not slave.violations, slave.violations
    slave.stop()
    log.stop()


@cocotb.test()
async def test_reset_between_w_and_aw_keeps_writes_paired(dut: Any) -> None:
    """The reverse split: W accepted, AW held across the reset, pairs correctly."""
    slave, log = await _start(dut)
    first = (BASE_ADDR + 0x300, _pattern(3))
    second = (BASE_ADDR + 0x400, _pattern(4))

    slave.awready = False
    await _fire(dut, write=True, addr=first[0], req_id=3, wdata=first[1])
    await _cycles(dut, 3)
    assert len(slave.w) == 1 and not slave.aw, "W was not accepted ahead of AW"
    await _reset(dut)
    reset_end = log.cycle
    await _cycles(dut, 2)
    slave.awready = True

    await _fire(dut, write=True, addr=second[0], req_id=4, wdata=second[1])
    await log.wait_for(4, after=reset_end)
    await _cycles(dut, 8)

    assert [rid for cycle, rid, _ in log.responses if cycle > reset_end] == [4]
    assert not slave.violations, "; ".join(slave.violations)
    assert slave.performed == [
        (first[0] - BASE_ADDR, first[1], FULL_STRB),
        (second[0] - BASE_ADDR, second[1], FULL_STRB),
    ], f"writes paired wrongly: {[(hex(a), hex(d)) for a, d, _ in slave.performed]}"
    await log.drain()
    assert not slave.violations, slave.violations
    slave.stop()
    log.stop()


@cocotb.test()
async def test_unaccepted_write_and_read_complete_across_reset(dut: Any) -> None:
    """A write and a read the slave has not accepted stay presented through reset.

    Both complete once the slave accepts them, their responses are dropped as
    stale, and transactions issued after the reset complete with their own
    data.
    """
    slave, log = await _start(dut)
    wr = (BASE_ADDR + 0x500, _pattern(5))
    rd = BASE_ADDR + 0x500

    slave.awready = False
    slave.wready = False
    slave.arready = False
    await _fire(dut, write=True, addr=wr[0], req_id=5, wdata=wr[1])
    await _fire(dut, write=False, addr=rd, req_id=6)
    await _cycles(dut, 2)
    await _reset(dut)
    reset_end = log.cycle
    await _cycles(dut, 2)
    slave.awready = True
    slave.wready = True
    await _cycles(dut, 2)
    slave.arready = True
    await _cycles(dut, 12)

    assert not slave.violations, "; ".join(slave.violations)
    assert slave.performed == [(wr[0] - BASE_ADDR, wr[1], FULL_STRB)], (
        "the write held across the reset did not complete once"
    )
    assert all(cycle <= reset_end for cycle, _, _ in log.responses), (
        "a stale response reached the line port after the reset"
    )

    # New transactions after the reset complete normally.
    after = (BASE_ADDR + 0x600, _pattern(6))
    await _fire(dut, write=True, addr=after[0], req_id=7, wdata=after[1])
    await log.wait_for(7, after=reset_end)
    await _fire(dut, write=False, addr=after[0], req_id=8)
    assert await log.wait_for(8, after=reset_end) == after[1]
    await _fire(dut, write=False, addr=wr[0], req_id=9)
    assert await log.wait_for(9, after=reset_end) == wr[1]
    assert not slave.violations, "; ".join(slave.violations)
    await log.drain()
    assert not slave.violations, slave.violations
    slave.stop()
    log.stop()


@cocotb.test()
async def test_reused_id_waits_for_the_stale_response(dut: Any) -> None:
    """A request after a reset waits until the slave has answered the older one.

    The slave accepts a read and answers it late. After a reset, a new read
    reuses the id at another address. Issued at once, it would have the id
    in flight again when the late response arrives, and that response would
    pass for the new read's. The bridge must hold the new read until the late
    response has been dropped, then return the new read's own data.
    """
    slave, log = await _start(dut)
    old = (BASE_ADDR + 0x800, _pattern(9))
    new = (BASE_ADDR + 0x840, _pattern(10))
    await _fire(dut, write=True, addr=old[0], req_id=1, wdata=old[1])
    await log.wait_for(1, after=0)
    await _fire(dut, write=True, addr=new[0], req_id=2, wdata=new[1])
    await log.wait_for(2, after=0)

    slave.r_delay = 40
    await _fire(dut, write=False, addr=old[0], req_id=3)
    await _cycles(dut, 2)
    assert slave.reads == [(3, old[0] - BASE_ADDR)], "the first read was not accepted"
    await _reset(dut)
    reset_end = log.cycle
    slave.r_delay = 4
    await _fire(dut, write=False, addr=new[0], req_id=3)
    assert await log.wait_for(3, after=reset_end) == new[1], (
        "the late response of the read from before the reset passed for the new one"
    )
    await _cycles(dut, 8)

    assert not slave.violations, "; ".join(slave.violations)
    assert len(slave.reads) == 2 and len(slave.r_done) == 2
    stale_done = slave.r_done[0][0]
    assert slave.read_cycles[1] > stale_done, (
        f"the new read issued in cycle {slave.read_cycles[1]}, before the stale "
        f"response completed in cycle {stale_done}"
    )
    after_reset = [(c, rid, d) for c, rid, d in log.responses if c > reset_end]
    assert [(rid, d) for _, rid, d in after_reset] == [(3, new[1])], (
        f"unexpected line-port responses after the reset: {after_reset}"
    )
    await log.drain()
    assert not slave.violations, slave.violations
    slave.stop()
    log.stop()


@cocotb.test()
async def test_axi_reset_withdraws_held_beats(dut: Any) -> None:
    """While the AXI side is in reset every VALID is low, and no held beat returns.

    A write and a read the slave has not accepted are pending when the AXI
    reset rises together with the bridge's own, as when the X3 MMCM loses
    lock. The VALIDs must drop in that cycle, and after the resets only new
    transactions reach the slave.
    """
    slave, log = await _start(dut)
    wr = (BASE_ADDR + 0x700, _pattern(7))

    slave.awready = False
    slave.wready = False
    slave.arready = False
    await _fire(dut, write=True, addr=wr[0], req_id=3, wdata=wr[1])
    await _fire(dut, write=False, addr=BASE_ADDR + 0x780, req_id=4)
    await _cycles(dut, 2)
    assert int(dut.o_axi_awvalid.value) and int(dut.o_axi_arvalid.value)

    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 1
    dut.i_axi_rst.value = 1
    await Timer(1, unit="ns")
    assert not (
        int(dut.o_axi_awvalid.value)
        or int(dut.o_axi_wvalid.value)
        or int(dut.o_axi_arvalid.value)
    ), "a VALID stayed high in the cycle the AXI reset rose"
    await _cycles(dut, RESET_CYCLES)
    dut.i_rst.value = 0
    dut.i_axi_rst.value = 0
    reset_end = log.cycle
    slave.awready = True
    slave.wready = True
    slave.arready = True
    await _cycles(dut, 12)

    assert not slave.violations, "; ".join(slave.violations)
    assert not slave.performed and not slave.reads, (
        f"a beat withdrawn by the AXI reset reached the slave: {slave.performed} {slave.reads}"
    )
    after = (BASE_ADDR + 0x740, _pattern(8))
    await _fire(dut, write=True, addr=after[0], req_id=5, wdata=after[1])
    await log.wait_for(5, after=reset_end)
    await _fire(dut, write=False, addr=after[0], req_id=6)
    assert await log.wait_for(6, after=reset_end) == after[1]
    assert not slave.violations, "; ".join(slave.violations)
    await log.drain()
    assert not slave.violations, slave.violations
    slave.stop()
    log.stop()


@cocotb.test()
async def test_wide_axi_addresses_do_not_alias(dut: Any) -> None:
    """Low, highest reachable and optional +4 GiB lines retain their offsets."""
    slave, log = await _start(dut)
    low = BASE_ADDR + 0x100
    capacity_bits = len(dut.o_axi_awaddr)
    lines = [(low, _pattern(11))]
    if capacity_bits > 32:
        lines.append((low + (1 << 32), _pattern(12)))
    # With equal port widths the nonzero base limits the reachable offsets.
    limit = min(BASE_ADDR + (1 << capacity_bits), 1 << len(dut.i_req_addr))
    lines.append((limit - LINE_BYTES, _pattern(13)))
    cocotb.log.info(
        "Highest reachable input line %#x, offset %#x",
        limit - LINE_BYTES,
        limit - LINE_BYTES - BASE_ADDR,
    )

    for req_id, (addr, data) in enumerate(lines):
        after = log.cycle
        await _fire(dut, write=True, addr=addr, req_id=req_id, wdata=data)
        await log.wait_for(req_id, after=after)

    assert [addr for addr, _, _ in slave.performed] == [
        addr - BASE_ADDR for addr, _ in lines
    ]
    for req_id, (addr, data) in enumerate(lines, start=4):
        after = log.cycle
        await _fire(dut, write=False, addr=addr, req_id=req_id)
        assert await log.wait_for(req_id, after=after) == data

    assert [addr for _, addr in slave.reads] == [addr - BASE_ADDR for addr, _ in lines]
    assert not slave.violations, "; ".join(slave.violations)
    await log.drain()
    assert not slave.violations, slave.violations
    slave.stop()
    log.stop()


@cocotb.test()
async def adjacent_ddr_replies_and_read_priority(dut: Any) -> None:
    """Consume and replace R and B, including a B held behind consecutive R beats."""
    slave, log = await _start(dut)
    rng = bus_rng(91)
    slave.r_delay = 1
    await _fire(dut, write=True, addr=BASE_ADDR, req_id=0, wdata=_pattern(42))
    await log.wait_for(0, after=0)
    await _fire(dut, write=False, addr=BASE_ADDR, req_id=1)
    assert await log.wait_for(1, after=0) == _pattern(42)
    assert slave.r_done[0][0] == slave.read_cycles[0] + 1

    # The first pair queues up the two channels for a common deadline.
    # Younger requests have independent short delays and become eligible
    # before the heads. Once released both FIFOs can serve a beat per cycle.
    after = log.cycle
    first_delay = rng.randint(44, 64)
    for n in range(8):
        slave.b_delay = first_delay if not n else rng.randint(1, 9)
        await _fire(
            dut,
            write=True,
            addr=BASE_ADDR + (n + 1) * LINE_BYTES,
            req_id=2 * n,
            wdata=_pattern(n),
        )
        await RisingEdge(dut.i_clk)
        slave.r_delay = first_delay - 2 if not n else rng.randint(1, 9)
        await _fire(dut, write=False, addr=BASE_ADDR + n * LINE_BYTES, req_id=2 * n + 1)
        await RisingEdge(dut.i_clk)
    await log.wait_for(14, after=after)
    await log.drain()
    assert not slave.violations, slave.violations
    reads = [c for c, _ in slave.r_done[1:]]
    writes = [c for c, _ in slave.b_done[1:]]
    assert len(reads) == len(writes) == 8
    assert reads[0] == writes[0] and writes[1] > reads[-1]
    assert all(b == a + 1 for a, b in zip(reads, reads[1:]))
    assert all(b == a + 1 for a, b in zip(writes[1:], writes[2:]))
    assert len([c for c, _, _ in log.responses if c > after]) == 16
    dut._log.info("DDR handshake cycles R=%s B=%s", reads, writes)


@cocotb.test()
async def axi_reset_cancels_due_responses(dut: Any) -> None:
    """Reset both domains on the edge where queued R and B would first be valid."""
    slave, log = await _start(dut)
    slave.b_delay = 3
    slave.r_delay = 1
    await _fire(dut, write=True, addr=BASE_ADDR, req_id=0, wdata=_pattern(10))
    await _fire(dut, write=False, addr=BASE_ADDR + LINE_BYTES, req_id=1)
    await FallingEdge(dut.i_clk)
    assert slave._r and slave._b
    dut.i_rst.value = 1
    dut.i_axi_rst.value = 1
    await _cycles(dut, RESET_CYCLES)
    dut.i_axi_rst.value = 0
    dut.i_rst.value = 0
    await log.drain()
    assert not slave.violations and not log.responses
    assert not slave.b_done and not slave.r_done


if RVY:

    @cocotb.test()
    async def line_tags_go_out_on_wuser_and_return_only_without_error(dut: Any) -> None:
        """Carry a line's tags to WUSER and back from RUSER, zero on an error.

        A tagged slave memory answers the bridge directly. Written tags
        register with the W beat and hold against a changing request input.
        A read returns the tags of its line; a read answered with SLVERR or
        DECERR returns zero although RUSER is driven, and a write response
        returns zero.
        """
        start_clock_low(dut, CLOCK_PERIOD_NS, i_rst=1, i_axi_rst=1)
        granules = LINE_BYTES // 16
        all_tags = (1 << granules) - 1
        for name in (
            "req_valid",
            "req_write",
            "req_addr",
            "req_wdata",
            "req_wstrb",
            "req_id",
            "req_wctag",
            "axi_awready",
            "axi_wready",
            "axi_arready",
            "axi_bvalid",
            "axi_bid",
            "axi_bresp",
            "axi_rvalid",
            "axi_rid",
            "axi_rdata",
            "axi_rresp",
            "axi_ruser",
        ):
            getattr(dut, "i_" + name).value = 0
        dut.i_req_cache.value = 3
        dut.i_axi_rlast.value = 1
        dut.i_rst.value = 1
        dut.i_axi_rst.value = 1
        await _cycles(dut, RESET_CYCLES)
        dut.i_rst.value = 0
        dut.i_axi_rst.value = 0
        # This test injects error responses.
        dut.axi_error_check.value = 0
        await _cycles(dut, 2)

        async def response() -> tuple[int, int, int, int]:
            for _ in range(RESP_TIMEOUT_CYCLES):
                await FallingEdge(dut.i_clk)
                if int(dut.o_resp_valid.value):
                    return (
                        int(dut.o_resp_id.value),
                        int(dut.o_resp_rdata.value),
                        int(dut.o_resp_error.value),
                        int(dut.o_resp_ctag.value),
                    )
            raise AssertionError("no line response")

        async def request(
            write: bool, addr: int, ident: int, data: int, tags: int
        ) -> None:
            await FallingEdge(dut.i_clk)
            dut.i_req_valid.value = 1
            dut.i_req_write.value = int(write)
            dut.i_req_addr.value = addr
            dut.i_req_wdata.value = data
            dut.i_req_wstrb.value = FULL_STRB if write else 0
            dut.i_req_id.value = ident
            dut.i_req_wctag.value = tags
            await Timer(1, unit="ns")
            assert int(dut.o_req_ready.value)
            await FallingEdge(dut.i_clk)
            dut.i_req_valid.value = 0
            # The request's tags are captured: the input may change.
            dut.i_req_wctag.value = tags ^ all_tags

        memory: dict[int, tuple[int, int]] = {}
        for turn in range(16):
            addr = BASE_ADDR + LINE_BYTES * turn
            tags = (turn * 7 + 3) & all_tags
            data = _pattern(turn)
            await request(True, addr, turn % 8, data, tags)
            # Hold W for two cycles: the beat and its tags stay.
            for _ in range(2):
                await FallingEdge(dut.i_clk)
                assert int(dut.o_axi_wvalid.value) and int(dut.o_axi_awvalid.value)
                assert int(dut.o_axi_wdata.value) == data
                assert int(dut.o_axi_wuser.value) == tags
            memory[int(dut.o_axi_awaddr.value)] = (data, int(dut.o_axi_wuser.value))
            dut.i_axi_awready.value = 1
            dut.i_axi_wready.value = 1
            await FallingEdge(dut.i_clk)
            dut.i_axi_awready.value = 0
            dut.i_axi_wready.value = 0
            dut.i_axi_bvalid.value = 1
            dut.i_axi_bid.value = turn % 8
            dut.i_axi_bresp.value = 0
            dut.i_axi_ruser.value = all_tags
            ident, _, error, ctag = await response()
            dut.i_axi_bvalid.value = 0
            dut.i_axi_ruser.value = 0
            assert (ident, error, ctag) == (turn % 8, 0, 0)
        for turn in range(16):
            addr = BASE_ADDR + LINE_BYTES * turn
            status = (0, 0, 2, 3)[turn % 4]
            await request(False, addr, turn % 8, 0, all_tags)
            await FallingEdge(dut.i_clk)
            assert int(dut.o_axi_arvalid.value)
            data, tags = memory[int(dut.o_axi_araddr.value)]
            dut.i_axi_arready.value = 1
            await FallingEdge(dut.i_clk)
            dut.i_axi_arready.value = 0
            dut.i_axi_rvalid.value = 1
            dut.i_axi_rid.value = turn % 8
            dut.i_axi_rdata.value = data
            dut.i_axi_rresp.value = status
            dut.i_axi_ruser.value = tags
            ident, rdata, error, ctag = await response()
            dut.i_axi_rvalid.value = 0
            dut.i_axi_ruser.value = 0
            assert (ident, rdata, error) == (turn % 8, data, status >> 1)
            assert ctag == (tags if status == 0 else 0), (turn, status, tags)
        assert any(tags for _, tags in memory.values())
