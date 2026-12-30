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

"""Drive the real VCU118 board's MMCM, subsystem and DDR block-design ports."""

from collections import deque
from typing import Any

import cocotb
from cocotb.triggers import Timer

HOLD_CYCLES = 20
WORDS = 4
WORD_BYTES = 64
FULL_STRB = (1 << WORD_BYTES) - 1
OKAY, SLVERR, DECERR = 0, 2, 3


class Board:
    """Clock and AXI peers for the board's reset shifters and S00 multiplexer."""

    def __init__(self, dut: Any) -> None:
        """Connect at the IP boundaries used on the board."""
        self.dut = dut
        self.clk = dut.u_clock_gen
        self.cpu = dut.u_frost_subsystem
        self.ddr = dut.gen_real_ddr.ddr_subsystem
        self.ui_reset = getattr(self.ddr, "ui_reset", None)
        self.init = dut.gen_real_ddr.u_ddr_init
        self.cycle = 0
        self.epoch = 0
        self.in_reset = False
        self.good_edges = self.loader_edges = 0
        self.hold_aw = self.hold_w = self.hold_b = False
        self.refuse_one = False
        self.ecc_faults = 0
        self.aw: deque[tuple[int, int, bool]] = deque()
        self.w: deque[tuple[int, int, bool]] = deque()
        self.b: deque[tuple[int, int, bool]] = deque()
        self.r: deque[tuple[int, int, int]] = deque()
        self.cpu_b: list[tuple[int, int]] = []
        self.cpu_r: list[tuple[int, int, int]] = []
        self.scrub_writes: list[int] = []
        self.scrub_b: list[int] = []
        self.data: list[int] = []
        self.ecc_valid: list[bool] = []

    def _controller_reset(self) -> None:
        # SmartConnect discards both halves of a write and all pending replies.
        self.aw.clear()
        self.w.clear()
        self.b.clear()
        self.r.clear()
        self.scrub_writes.clear()
        self.scrub_b.clear()
        self.epoch += 1
        self.ecc_valid = [False] * WORDS
        self.data = [self.epoch * 0xFEED if n % 2 else 0 for n in range(WORDS)]
        self.hold_aw = self.hold_w = self.hold_b = self.refuse_one = False

    async def pins(self, button: int, locked: int, ready: int, *, ui: int = 0) -> None:
        """Change asynchronous sources without advancing either clock."""
        self.dut.cpu_reset.value = button
        self.clk.o_locked.value = locked
        self.ddr.mem_ok.value = ready
        if self.ui_reset is not None:
            self.ui_reset.value = ui
        await Timer(1, unit="ns")
        reset = bool(button or not locked)
        assert int(self.clk.i_rst.value) == button
        assert int(self.ddr.sys_reset.value) == reset
        reset |= bool(ui)
        if reset or self.ui_reset is None:
            assert int(self.ddr.cpu_aresetn.value) == (not reset)
        assert self.cpu.i_ddr_axi_rst_n.value == self.ddr.cpu_aresetn.value
        if reset:
            self.good_edges = self.loader_edges = 0
            if not self.in_reset:
                self._controller_reset()
        self.in_reset = reset
        self._drive_slave()

    def _drive_slave(self) -> None:
        d = self.ddr
        ready = int(d.cpu_aresetn.value) and int(d.mem_ok.value)
        d.S00_AXI_awready.value = ready and not self.hold_aw
        d.S00_AXI_wready.value = ready and not self.hold_w
        d.S00_AXI_arready.value = ready
        bid, bresp, _ = self.b[0] if self.b else (0, OKAY, False)
        d.S00_AXI_bid.value = bid
        d.S00_AXI_bresp.value = bresp
        d.S00_AXI_bvalid.value = int(bool(self.b) and not self.hold_b)
        rid, data, rresp = self.r[0] if self.r else (0, 0, OKAY)
        d.S00_AXI_rvalid.value = int(bool(self.r))
        d.S00_AXI_rid.value = rid
        d.S00_AXI_rdata.value = data
        d.S00_AXI_rresp.value = rresp
        d.S00_AXI_rlast.value = 1

    def _sample_axi(self) -> None:
        d = self.ddr
        c = self.cpu
        init = bool(self.init.o_busy.value)
        if d.S00_AXI_bvalid.value and d.S00_AXI_bready.value:
            bid, resp, owner = self.b.popleft()
            assert owner == init, "S00 changed owner with a response outstanding"
            if owner:
                self.scrub_b.append(resp)
            else:
                assert c.i_ddr_axi_bvalid.value
                self.cpu_b.append(
                    (int(c.i_ddr_axi_bid.value), int(c.i_ddr_axi_bresp.value))
                )
                assert self.cpu_b[-1] == (bid, resp)
        if d.S00_AXI_rvalid.value and d.S00_AXI_rready.value:
            assert c.i_ddr_axi_rvalid.value and c.i_ddr_axi_rlast.value
            self.cpu_r.append(
                (
                    int(c.i_ddr_axi_rid.value),
                    int(c.i_ddr_axi_rdata.value),
                    int(c.i_ddr_axi_rresp.value),
                )
            )
            assert self.cpu_r[-1] == self.r.popleft()
        if d.S00_AXI_awvalid.value and d.S00_AXI_awready.value:
            assert int(d.S00_AXI_awlen.value) == 0
            assert (
                int(d.S00_AXI_awsize.value) == 6 and int(d.S00_AXI_awburst.value) == 1
            )
            addr = int(d.S00_AXI_awaddr.value)
            assert addr % WORD_BYTES == 0 and addr < WORDS * WORD_BYTES
            self.aw.append((addr, int(d.S00_AXI_awid.value), init))
        if d.S00_AXI_wvalid.value and d.S00_AXI_wready.value:
            assert d.S00_AXI_wlast.value
            self.w.append(
                (int(d.S00_AXI_wdata.value), int(d.S00_AXI_wstrb.value), init)
            )
        if self.aw and self.w:
            addr, bid, aw_owner = self.aw.popleft()
            data, strobe, w_owner = self.w.popleft()
            assert aw_owner == w_owner, "S00 changed owner between AW and W"
            index = addr // WORD_BYTES
            resp = OKAY
            if aw_owner:
                assert (bid, data, strobe) == (0, 0, FULL_STRB)
                assert addr == len(self.scrub_writes) * WORD_BYTES, (
                    "scrub gap or replay"
                )
                self.scrub_writes.append(addr)
            if self.refuse_one:
                resp = DECERR
                self.refuse_one = False
            elif strobe == FULL_STRB:
                self.data[index] = data
                self.ecc_valid[index] = True
            elif not self.ecc_valid[index]:
                self.ecc_faults += 1
                resp = SLVERR
            else:
                mask = sum(
                    0xFF << (8 * n) for n in range(WORD_BYTES) if strobe & (1 << n)
                )
                self.data[index] = (self.data[index] & ~mask) | (data & mask)
            self.b.append((bid, resp, aw_owner))
        if d.S00_AXI_arvalid.value and d.S00_AXI_arready.value:
            addr = int(d.S00_AXI_araddr.value)
            assert addr % WORD_BYTES == 0 and addr < WORDS * WORD_BYTES
            assert int(d.S00_AXI_arlen.value) == 0
            assert (
                int(d.S00_AXI_arsize.value) == 6 and int(d.S00_AXI_arburst.value) == 1
            )
            index = addr // WORD_BYTES
            resp = OKAY if self.ecc_valid[index] else SLVERR
            self.ecc_faults += int(resp == SLVERR)
            self.r.append((int(d.S00_AXI_arid.value), self.data[index], resp))

    async def tick(self) -> None:
        """Sample the channel handshakes before the main rising edge."""
        self._drive_slave()
        await Timer(4, unit="ns")
        qualified = bool(self.dut.mem_ok_synced.value and self.init.o_done.value)
        released = self.good_edges >= HOLD_CYCLES
        self.good_edges = self.good_edges + 1 if qualified and not self.in_reset else 0
        if self.loader_edges < 2:
            if self.good_edges < HOLD_CYCLES:
                self.loader_edges = 0
            elif released and self.cycle % 4 == 0:
                self.loader_edges += 1
        self._sample_axi()
        self.clk.o_clk_cpu.value = 1
        self.clk.o_clk_div4.value = int(self.cycle % 4 < 2)
        await Timer(5, unit="ns")
        assert int(self.init.b_q.value) == len(self.scrub_b)
        assert int(self.dut.frost_rst_n.value) == int(self.cpu.i_rst_n.value)
        assert bool(self.cpu.i_rst_n.value) == (self.good_edges >= HOLD_CYCLES), (
            f"core at edge {self.cycle}"
        )
        assert bool(self.ddr.jtag_aresetn.value) == (self.loader_edges >= 2), (
            f"JTAG at edge {self.cycle}"
        )
        self.clk.o_clk_cpu.value = 0
        await Timer(1, unit="ns")
        self.cycle += 1

    def reset_quiet(self) -> None:
        """Check the asynchronous reset at the pins before any clock edge."""
        assert not self.cpu.i_rst_n.value and not self.ddr.jtag_aresetn.value
        assert not self.init.i_rst_n.value and self.init.o_busy.value
        assert not self.ddr.S00_AXI_awvalid.value and not self.ddr.S00_AXI_wvalid.value
        assert not self.ddr.S00_AXI_bready.value
        for name in (
            "o_done",
            "o_awvalid",
            "o_wvalid",
            "o_bready",
            "started_q",
            "addr_q",
            "aw_q",
            "w_q",
            "b_q",
            "beat_q",
            "resp_error_q",
        ):
            assert not int(getattr(self.init, name).value), name

    async def release_controller(self, *, check_edges: bool = True) -> None:
        """Keep calibration low through fabric and initializer release."""
        await self.pins(0, 1, 0)
        if self.ui_reset is not None:
            # Count the returning divided-clock edges, then the three
            # CPU clocks that synchronize the fabric release.
            remaining = (-self.cycle) % 4 + 15 * 4 + 1 + 3
            for _ in range(remaining):
                assert (
                    not self.ddr.cpu_aresetn.value
                    and not self.cpu.i_ddr_axi_rst_n.value
                )
                self.reset_quiet()
                await self.tick()
            assert self.ddr.cpu_aresetn.value and self.cpu.i_ddr_axi_rst_n.value
        for edge in range(1, 25):
            if check_edges:
                assert int(self.init.i_rst_n.value) == int(edge > 3)
            await self.tick()
            if check_edges:
                assert int(self.init.i_rst_n.value) == int(edge >= 3)
            assert not self.init.started_q.value and not self.init.o_done.value
            assert (
                not self.ddr.S00_AXI_awvalid.value and not self.ddr.S00_AXI_wvalid.value
            )
            assert not self.cpu.i_rst_n.value and not self.ddr.jtag_aresetn.value
        assert not self.scrub_writes and not self.scrub_b and not any(self.ecc_valid)

    async def sweep(self, *, pause_at_done: bool = False) -> None:
        """Delay the final B and count each requester's release edges from DONE."""
        await self.pins(0, 1, 1)
        self.hold_b = True
        for _ in range(32):
            await self.tick()
            if len(self.scrub_writes) == WORDS:
                break
        assert self.scrub_writes == list(range(0, WORDS * WORD_BYTES, WORD_BYTES))
        assert len(self.b) == WORDS and not self.scrub_b
        self.hold_b = False
        for _ in range(WORDS - 1):
            await self.tick()
        assert self.scrub_b == [OKAY] * (WORDS - 1)
        self.hold_b = True
        for _ in range(4):
            await self.tick()
            assert not self.init.o_done.value
            assert not self.cpu.i_rst_n.value and not self.ddr.jtag_aresetn.value
        if pause_at_done:
            # The last B is buffered in the still-live transport. Drop
            # calibration before forwarding it so the first qualifying
            # sample after DONE is controlled by the test.
            await self.pins(0, 1, 0)
            await self.tick()
            await self.tick()
        self.hold_b = False
        await self.tick()
        assert self.scrub_b == [OKAY] * WORDS and not self.init.o_done.value
        await self.tick()
        assert self.init.o_done.value and not self.init.o_busy.value
        assert all(self.ecc_valid) and self.data == [0] * WORDS
        if pause_at_done:
            assert not self.dut.mem_ok_synced.value
            assert not self.cpu.i_rst_n.value and not self.ddr.jtag_aresetn.value
            return
        done_edge = self.cycle
        jtag_edges = 0
        jtag_release = 0
        for offset in range(1, HOLD_CYCLES + 9):
            jtag_edges += int(offset > HOLD_CYCLES and self.cycle % 4 == 0)
            await self.tick()
            assert bool(self.cpu.i_rst_n.value) == (offset >= HOLD_CYCLES)
            assert bool(self.ddr.jtag_aresetn.value) == (jtag_edges >= 2)
            if self.ddr.jtag_aresetn.value and not jtag_release:
                jtag_release = self.cycle
        self.dut._log.info(
            "sweep %d: offsets %s, %d OKAY responses, DONE edge %d, core edge %d, JTAG edge %d (two div4 edges)",
            self.epoch,
            self.scrub_writes,
            len(self.scrub_b),
            done_edge,
            done_edge + HOLD_CYCLES,
            jtag_release,
        )

    async def read(self, index: int, expected: int) -> None:
        """Read a full word through the CPU's actual S00 read and response pins."""
        c = self.cpu
        count = len(self.cpu_r)
        c.o_ddr_axi_araddr.value = index * WORD_BYTES
        c.o_ddr_axi_arvalid.value = 1
        await self.tick()
        c.o_ddr_axi_arvalid.value = 0
        await self.tick()
        assert self.cpu_r[count:] == [(7, expected, OKAY)]

    async def first_accesses(self) -> None:
        """Read all four scrubbed words, then partially overwrite and read each."""
        c = self.cpu
        for index in range(WORDS):
            await self.read(index, 0)
        for index in range(WORDS):
            data = 0x1234_5678_90AB_CDEF ^ index
            c.o_ddr_axi_awaddr.value = index * WORD_BYTES
            c.o_ddr_axi_wdata.value = (0xBAD << 64) | data
            c.o_ddr_axi_awvalid.value = c.o_ddr_axi_wvalid.value = 1
            count = len(self.cpu_b)
            await self.tick()
            c.o_ddr_axi_awvalid.value = c.o_ddr_axi_wvalid.value = 0
            await self.tick()
            assert self.cpu_b[count:] == [(5, OKAY)]
            await self.read(index, data)
        assert self.ecc_faults == 0
        self.dut._log.info(
            "sweep %d: first reads returned zero; four partial writes and readbacks OKAY",
            self.epoch,
        )

    async def prepare(self, *, check_edges: bool = False) -> None:
        """Reset the controller and start with calibration low."""
        j = self.ddr.s01
        j.start.value = j.awready.value = j.wready.value = j.bvalid.value = 0
        assert int(self.init.REGION_BYTES.value) == WORDS * WORD_BYTES
        self.clk.o_clk_cpu.value = self.clk.o_clk_div4.value = 0
        c = self.cpu
        c.o_ddr_axi_awvalid.value = c.o_ddr_axi_wvalid.value = (
            c.o_ddr_axi_arvalid.value
        ) = 0
        c.o_ddr_axi_rready.value = c.o_ddr_axi_bready.value = 1
        c.o_ddr_axi_awlen.value = c.o_ddr_axi_arlen.value = 0
        c.o_ddr_axi_awsize.value = c.o_ddr_axi_arsize.value = 6
        c.o_ddr_axi_awburst.value = c.o_ddr_axi_arburst.value = 1
        c.o_ddr_axi_awid.value, c.o_ddr_axi_arid.value = 5, 7
        c.o_ddr_axi_wlast.value, c.o_ddr_axi_wstrb.value = 1, 0xFF
        self.ddr.s01.start.value = self.ddr.s01.bvalid.value = 0
        await self.pins(0, 1, 0)
        await self.pins(1, 0, 0)
        for _ in range(4):
            await self.tick()
        self.reset_quiet()
        # Warm-reset cases start from a completed cold sweep. The cold-release
        # case checks the edge count on that first pass as well.
        await self.release_controller(check_edges=check_edges)

    async def boot(self, *, check_edges: bool = False) -> None:
        """Start from a controller reset and exercise the initially released ports."""
        await self.prepare(check_edges=check_edges)
        await self.sweep()
        await self.first_accesses()

    async def pulse(self, form: str) -> None:
        """Reset while clocks run, between rising edges, or with both clocks frozen."""
        keep_lock = form.startswith("button_")
        edge_before = self.cycle
        await self.pins(1, int(keep_lock), 0)
        self.reset_quiet()
        if form == "button_leads_lock":
            await self.tick()
            await self.tick()
            await self.pins(1, 0, 0)
        if form in ("sampled", "button_leads_lock"):
            for _ in range(3):
                await self.tick()
                self.reset_quiet()
        elif form in ("stopped", "button_stopped"):
            await Timer(120, unit="ns")
            self.reset_quiet()
        else:
            await Timer(1, unit="ns")
        self.dut._log.info(
            "%s: lock at assertion %d, core/JTAG/init held before next edge %d, %d main edges during pulse",
            form,
            keep_lock,
            edge_before + 1,
            self.cycle - edge_before,
        )
        await self.release_controller()


@cocotb.test(timeout_time=10, timeout_unit="us")
async def test_cold_release(dut: Any) -> None:
    """Switch from reset to the first full scrub and both qualified releases."""
    await Board(dut).boot(check_edges=True)


@cocotb.test(timeout_time=10, timeout_unit="us")
async def test_ui_or_button_reset(dut: Any) -> None:
    """Discard a CPU response and a JTAG write, then interrupt the new scrub."""
    board = Board(dut)
    ui = int(board.ui_reset is not None)
    await board.boot()
    c, j = board.cpu, board.ddr.s01
    c.o_ddr_axi_rready.value = 0
    c.o_ddr_axi_arvalid.value = 1
    j.start.value = 1
    await board.tick()
    c.o_ddr_axi_arvalid.value = 0
    for _ in range(4):
        await board.tick()
    j.start.value = 0
    assert len(board.r) == 1 and j.busy.value
    # Without a clock edge, lock loss or calibration drop, reset both
    # masters. Use the button on boards with no UI reset output.
    await board.pins(1 - ui, 1, 1, ui=ui)
    board.reset_quiet()
    assert not j.busy.value
    if ui:
        assert not dut.mem_ok_synced.value
    c.o_ddr_axi_rready.value = 1
    await board.release_controller()
    board.hold_b = True
    await board.pins(0, 1, 1)
    for _ in range(12):
        await board.tick()
    assert board.b and not board.init.o_done.value
    await board.pins(1 - ui, 1, 0, ui=ui)
    board.reset_quiet()
    await board.release_controller()
    await board.sweep()
    await board.first_accesses()


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(
    form=(
        "sampled",
        "button_leads_lock",
        "between_edges",
        "button_between_edges",
        "stopped",
        "button_stopped",
        "loss_of_lock",
    )
)
async def test_controller_reset(dut: Any, form: str) -> None:
    """Controller resets invalidate ECC and start a second complete sweep."""
    board = Board(dut)
    await board.boot()
    if form == "loss_of_lock":
        await board.pins(0, 0, 0)
        board.reset_quiet()
        await board.release_controller()
    else:
        await board.pulse(form)
    await board.sweep()
    await board.first_accesses()


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(form=("sampled", "between_edges", "stopped"))
async def test_reset_outstanding_writes(dut: Any, form: str) -> None:
    """Discard an incomplete pass with both write VALIDs and a B outstanding."""
    board = Board(dut)
    await board.boot()
    await board.pulse("sampled")
    board.hold_b = True
    await board.pins(0, 1, 1)
    for _ in range(16):
        await board.tick()
        if board.b and board.init.o_awvalid.value and board.init.o_wvalid.value:
            break
    assert 0 < int(board.init.aw_q.value) < WORDS
    assert len(board.b) == int(board.init.aw_q.value) - int(board.init.b_q.value) > 0
    assert board.init.o_awvalid.value and board.init.o_wvalid.value
    dut._log.info(
        "%s: aborting %d unacknowledged writes with AWVALID and WVALID high",
        form,
        len(board.b),
    )
    await board.pulse(form)
    await board.sweep()
    await board.first_accesses()


@cocotb.test(timeout_time=10, timeout_unit="us")
async def test_reset_after_decerr(dut: Any) -> None:
    """A refused write withholds release until another controller reset."""
    board = Board(dut)
    await board.boot()
    await board.pulse("sampled")
    board.refuse_one = True
    await board.pins(0, 1, 1)
    for _ in range(32):
        await board.tick()
    assert board.scrub_b == [DECERR] + [OKAY] * (WORDS - 1)
    assert board.init.resp_error_q.value and not board.init.o_done.value
    assert not board.cpu.i_rst_n.value and not board.ddr.jtag_aresetn.value
    await board.pulse("stopped")
    await board.sweep()
    await board.first_accesses()


@cocotb.test(timeout_time=10, timeout_unit="us")
async def test_calibration_only(dut: Any) -> None:
    """Preserve ECC and the S00 owner with an accepted AW waiting for data."""
    board = Board(dut)
    await board.boot()
    c, d = board.cpu, board.ddr
    data_before = board.data.copy()
    c.o_ddr_axi_awaddr.value, c.o_ddr_axi_awvalid.value = WORD_BYTES, 1
    await board.tick()
    c.o_ddr_axi_awvalid.value = 0
    assert list(board.aw) == [(WORD_BYTES, 5, False)]
    await board.pins(0, 1, 0)
    c.o_ddr_axi_wdata.value, c.o_ddr_axi_wvalid.value = 0x7654, 1
    for _ in range(24):
        await board.tick()
        assert board.init.o_done.value and not board.init.o_busy.value
        assert d.cpu_aresetn.value and not d.sys_reset.value
        assert d.S00_AXI_wvalid.value and int(d.S00_AXI_wdata.value) == 0x7654
        assert not d.S00_AXI_wready.value and board.data == data_before
    assert not c.i_rst_n.value and d.jtag_aresetn.value
    count = len(board.cpu_b)
    await board.pins(0, 1, 1)
    await board.tick()
    c.o_ddr_axi_wvalid.value = 0
    for _ in range(HOLD_CYCLES + 10):
        await board.tick()
    assert c.i_rst_n.value and d.jtag_aresetn.value
    assert board.cpu_b[count:] == [(5, OKAY)]
    data_before[1] = 0x7654
    for index, expected in enumerate(data_before):
        await board.read(index, expected)
    assert board.epoch == 1 and len(board.scrub_writes) == len(board.scrub_b) == WORDS
    assert all(board.ecc_valid) and not board.ecc_faults
    dut._log.info(
        "24 calibration-low edges: CPU held, JTAG live, split AW/W completed OKAY, all words retained"
    )


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(accepted=("aw", "w"))
async def test_loader_calibration_drain(dut: Any, accepted: str) -> None:
    """S01 must finish the same split write after calibration returns."""
    board = Board(dut)
    await board.boot()
    j = board.ddr.s01

    async def jtag_tick() -> None:
        while board.cycle % 4:
            await board.tick()
        await board.tick()

    j.start.value = 1
    await jtag_tick()
    j.start.value = 0
    assert j.awvalid.value and j.wvalid.value
    j.awready.value = int(accepted == "aw")
    j.wready.value = int(accepted == "w")
    await jtag_tick()
    await board.pins(0, 1, 0)
    for _ in range(24):
        await board.tick()
        assert board.ddr.cpu_aresetn.value and board.ddr.jtag_aresetn.value
        assert bool(j.wvalid.value) == (accepted == "aw")
        assert bool(j.awvalid.value) == (accepted == "w")
        assert not j.bready.value
    assert not board.cpu.i_rst_n.value
    await board.pins(0, 1, 1)
    j.awready.value = j.wready.value = 1
    await jtag_tick()
    assert j.bready.value and not j.awvalid.value and not j.wvalid.value
    j.bvalid.value = 1
    await jtag_tick()
    j.bvalid.value = 0
    assert not j.bready.value and not j.busy.value


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(accepted=("aw", "w"), source=("sw5", "lock"))
async def test_reset_split_write(dut: Any, accepted: str, source: str) -> None:
    """Reset between the two accepted halves of a scrub write with both clocks stopped."""
    board = Board(dut)
    await board.prepare()
    await board.pins(0, 1, 1)
    board.hold_b = True
    for _ in range(16):
        await board.tick()
        if board.b:
            break
    assert len(board.b) == 1
    board.hold_w = accepted == "aw"
    board.hold_aw = accepted == "w"
    for _ in range(4):
        await board.tick()
        if board.aw or board.w:
            break
    init = board.init
    assert (len(board.aw), len(board.w)) == (board.hold_w, board.hold_aw)
    assert (int(init.aw_q.value), int(init.w_q.value)) == (
        1 + board.hold_w,
        1 + board.hold_aw,
    )
    assert init.o_wvalid.value == board.hold_w and init.o_awvalid.value == board.hold_aw
    assert len(board.b) == 1 and not board.scrub_b
    counters = (board.ddr.cpu_edges, board.ddr.jtag_edges)
    before = [int(pin.value) for pin in counters]
    assert all(before)
    await Timer(20, unit="ns")
    await board.pins(int(source == "sw5"), int(source != "lock"), 0)
    board.reset_quiet()
    await Timer(120, unit="ns")
    await board.pins(0, 1, 0)
    assert before == [int(pin.value) for pin in counters]
    assert not board.aw and not board.w and not board.b
    assert not init.o_done.value and not int(init.b_q.value)
    dut._log.info(
        "%s discarded one B and %s-only at offset 64 with clocks stopped",
        source,
        accepted,
    )
    await board.release_controller()
    await board.sweep()
    await board.first_accesses()


async def _calibration_trace(
    board: Board, phase: int, high: int, low: int
) -> tuple[bool, bool, str]:
    """Check release during loss and the first continuous low interval separately."""
    c, d, j = board.cpu, board.ddr, board.ddr.s01
    while board.cycle % 4 != phase:
        await board.tick()
    assert bool(c.i_rst_n.value) == bool(d.jtag_aresetn.value) == (high == 0)
    levels = [1] * high + [0] * low + [1] * 44
    main, loader, synced, raw = [], [], [], []
    div = []
    start = board.cycle
    first_ar = first_aw = None
    ar_pending = reply = False
    c.o_ddr_axi_araddr.value = 0
    j.awready.value = j.wready.value = 1
    for i, level in enumerate(levels):
        await board.pins(0, 1, level)
        assert d.cpu_aresetn.value and board.init.o_done.value
        raw.append(int(d.mem_ok.value))
        synced.append(int(board.dut.mem_ok_synced.value))
        main.append(int(c.i_rst_n.value))
        loader.append(int(d.jtag_aresetn.value))
        div.append(board.cycle % 4 == 0)
        # For a warm interruption begin probing at recovery. A read
        # already offered must stay up until the live transport accepts it.
        probe = high > 0 or i >= low
        if probe and main[-1] and first_ar is None:
            ar_pending = True
        c.o_ddr_axi_arvalid.value = int(ar_pending)
        j.start.value = int(probe and first_aw is None)
        reply = reply and bool(loader[-1])
        j.bvalid.value = int(reply)
        if div[-1] and j.bready.value:
            reply = False
        if div[-1] and j.awvalid.value and j.awready.value:
            assert j.wvalid.value and j.wready.value
            first_aw = i
            reply = True
        count = len(board.r)
        await board.tick()
        if board.r and not count:
            assert first_ar is None and ar_pending
            ar_pending = False
            first_ar = i
        assert bool(d.jtag_clk.value) == ((i + phase) % 4 < 2)
    c.o_ddr_axi_arvalid.value = j.start.value = 0
    assert raw == levels and start % 4 == phase
    assert synced[2:] == levels[:-2]
    assert first_ar is not None and first_aw is not None
    assert main[-1] and loader[-1] and board.cpu_r[-1][2] == OKAY
    assert board.scrub_b == [OKAY] * WORDS and board.epoch == 1
    drop = high + 2

    def width(samples: list[int]) -> tuple[int, int]:
        # Exclude time already spent in reset before this synchronized
        # drop. A later reset cannot repair an intervening early release.
        assert synced[drop - 1] and not synced[drop]
        if 0 not in samples[drop:]:
            return 0, 0
        begin = samples.index(0, drop)
        end = samples.index(1, begin)
        return end - begin, sum(div[begin:end])

    # A pending loader release still restarts. A live one is irrevocable.
    assert all(a <= b for a, b in zip(loader, loader[1:], strict=False))
    widths = (width(main),)

    def bits(samples: list[int]) -> str:
        return "".join(map(str, samples[: high + low + 12]))

    trace = (
        f"phase={phase} high={high} low={low} mem_ok={bits(raw)} synced={bits(synced)} "
        f"frost_rst_n=i_rst_n={bits(main)} jtag_aresetn={bits(loader)} "
        f"low(main,/4)={widths} first AR/AW={first_ar}/{first_aw}"
    )
    # The release flop sees the synchronized value from before the edge.
    # At the threshold it can rise on the edge that drops the synchronizer.
    early = any(
        not samples[n - 1]
        and samples[n]
        and (n < HOLD_CYCLES or not all(synced[n - HOLD_CYCLES : n]))
        for samples in (main, loader)
        for n in range(1, len(levels))
    )
    if high == HOLD_CYCLES:
        assert main[: drop + 2] == [0] * drop + [1, 0], trace
        assert not any(loader[: drop + 2]), trace
    if not high or (high == 1 and low == 8):
        board.dut._log.info(trace)
    return (
        early,
        any(m < HOLD_CYCLES or slow < HOLD_CYCLES // 4 for m, slow in widths),
        trace,
    )


@cocotb.test(timeout_time=2, timeout_unit="ms")
@cocotb.parametrize(phase=(0, 1, 2, 3))
async def test_calibration_bounce(dut: Any, phase: int) -> None:
    """Sweep bounces below, at, and above the release threshold."""
    for high in (
        *range(1, 9),
        HOLD_CYCLES - 1,
        HOLD_CYCLES,
        HOLD_CYCLES + 1,
        HOLD_CYCLES + 8,
    ):
        for low in range(1, 9):
            board = Board(dut)
            await board.prepare()
            await board.sweep(pause_at_done=True)
            early, short, trace = await _calibration_trace(board, phase, high, low)
            assert not early and not short, trace


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(phase=(0, 1, 2, 3), width=(1, 3))
async def test_short_calibration_dip(dut: Any, phase: int, width: int) -> None:
    """Hold the CPU for 20 main clocks and keep a released loader live."""
    board = Board(dut)
    await board.boot()
    early, short, trace = await _calibration_trace(board, phase, 0, width)
    assert not early and not short, trace


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(phase=(0, 1, 2, 3))
async def test_long_calibration_dip(dut: Any, phase: int) -> None:
    """Check the CPU hold and live DDR loader through a 20-clock dip."""
    board = Board(dut)
    await board.boot()
    early, short, trace = await _calibration_trace(board, phase, 0, 20)
    assert not early and not short, trace


@cocotb.test(timeout_time=10, timeout_unit="us")
async def diagnostic_leds(dut: Any) -> None:
    """Distinguish the four GPIO indications while reset and lock diverge."""
    board = Board(dut)
    await board.prepare()
    assert int(dut.gpio_led.value) == 0b0001  # lock only
    # Seed two reachable counter states to cross both heartbeat boundaries
    # without waiting for a complete period. Check the pin after each edge.
    for boundary in (1 << 26, 1 << 27):
        dut.heartbeat_cnt_q.value = boundary - 2
        for offset in (-1, 0, 1):
            await board.tick()
            heartbeat = ((boundary + offset) >> 26) & 1
            assert int(dut.gpio_led.value) == 1 | (heartbeat << 2)
    await board.sweep(pause_at_done=True)
    # DONE precedes the release hold and survives calibration loss.
    assert int(dut.gpio_led.value) == 0b0011
    dut.heartbeat_cnt_q.value = (1 << 26) - 1
    await board.tick()
    assert int(dut.gpio_led.value) == 0b0111
    # Button assertion clears DONE immediately. Only loss of lock clears
    # the heartbeat while the clocks are stopped.
    await board.pins(1, 1, 0)
    assert int(dut.gpio_led.value) == 0b1101
    await board.pins(1, 0, 0)
    assert int(dut.gpio_led.value) == 0b1000
    await board.pins(0, 0, 0)
    assert int(dut.gpio_led.value) == 0
    await board.release_controller()
    await board.sweep()
    assert int(dut.gpio_led.value) == 0b0011
