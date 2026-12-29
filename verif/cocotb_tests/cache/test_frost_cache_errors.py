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

"""Cache fill progress, recoverable read errors and fatal buffered-write failures."""

from typing import Any

import cocotb
from cocotb.triggers import Timer


class Bench:
    """Drive the public interfaces and track external transactions."""

    def __init__(self, dut: Any) -> None:
        """Initialize the interface and scoreboard."""
        self.dut = dut
        self.down: list[tuple[int, ...]] = []
        self.up: list[tuple[int, ...]] = []
        self.live: set[int] = set()
        self.failed: tuple[int, int, int, int] | None = None
        for name in (
            "i_clk",
            "i_rst",
            "i_up_req_valid",
            "i_up_req_write",
            "i_up_req_addr",
            "i_up_req_wdata",
            "i_up_req_wstrb",
            "i_up_req_id",
            "i_up_req_maintenance",
            "i_up_req_probe",
            "i_up_req_probe_inval",
            "i_probe_release_valid",
            "i_probe_release_id",
            "i_writeback_all",
            "i_invalidate_all",
            "i_down_req_ready",
            "i_down_resp_valid",
            "i_down_resp_id",
            "i_down_resp_rdata",
            "i_down_resp_error",
        ):
            getattr(dut, name).value = 0

    async def step(self, count: int = 1) -> None:
        """Advance one clock edge and sample the interface."""
        d = self.dut
        for _ in range(count):
            await Timer(5, unit="ns")
            if d.o_down_req_valid.value and d.i_down_req_ready.value:
                self.down.append(
                    tuple(
                        int(getattr(d, "o_down_req_" + n).value)
                        for n in ("write", "addr", "id", "wdata", "wstrb")
                    )
                )
                wr, addr, ident, _, mask = self.down[-1]
                assert addr % 32 == 0 and ident not in self.live
                assert ident in (range(8, 10) if wr else range(4))
                assert mask == (0xFFFFFFFF if wr else 0)
                self.live.add(ident)
            if d.o_up_resp_valid.value:
                self.up.append(
                    tuple(
                        int(getattr(d, "o_up_resp_" + n).value)
                        for n in ("id", "rdata", "error")
                    )
                )
            d.i_clk.value = 1
            await Timer(5, unit="ns")
            d.i_clk.value = 0
            if self.failed is not None:
                ident, addr, data, mask = self.failed
                slot = ident & 7
                assert d.o_fatal_error.value and int(d.o_fatal_addr.value) == addr
                assert not d.o_up_req_ready.value
                if ident & 8:
                    assert int(d.wb_valid.value) & (1 << slot)
                    assert int(d.wb_line_q[slot].value) == addr >> 5
                    assert int(d.wb_data_q[slot].value) == data
                    assert int(d.wb_state_q[slot].value) == 3  # WB_SENT
                    assert d.o_maint_busy.value
                else:
                    assert int(d.mshr_valid.value) & (1 << slot)
                    assert int(d.mshr_write_q.value) & (1 << slot)
                    assert int(d.mshr_line_q[slot].value) == addr >> 5
                    assert int(d.mshr_wstrb_q[slot].value) == mask
                    protected = sum(255 << (8 * i) for i in range(32) if mask >> i & 1)
                    assert (
                        int(d.mshr_data_q[slot].value) & protected == data & protected
                    )

    async def reset(self) -> None:
        """Reset the device and initialize its inputs."""
        self.failed = None
        self.live.clear()
        self.dut.i_rst.value = 1
        await self.step(3)
        self.dut.i_rst.value = 0
        self.dut.i_down_req_ready.value = 1
        await self.step(12)
        self.down.clear()
        self.up.clear()

    async def request(
        self,
        address: int,
        ident: int,
        *,
        write: bool = False,
        data: int = 0,
        strobes: int = 0,
    ) -> None:
        """Check request."""
        d = self.dut
        d.i_up_req_valid.value = 1
        d.i_up_req_write.value = int(write)
        d.i_up_req_addr.value = address
        d.i_up_req_id.value = ident
        d.i_up_req_wdata.value = data
        d.i_up_req_wstrb.value = strobes
        for _ in range(80):
            await Timer(1, unit="ns")
            ready = bool(d.o_up_req_ready.value)
            await self.step()
            if ready:
                d.i_up_req_valid.value = 0
                return
        raise AssertionError("Cache did not accept request")

    async def wait_down(self, count: int) -> Any:
        """Check wait down."""
        for _ in range(100):
            if len(self.down) >= count:
                return self.down[count - 1]
            await self.step()
        raise AssertionError("No downstream request")

    async def response(self, ident: int, *, error: bool = False, data: int = 0) -> None:
        """Check response."""
        d = self.dut
        self.live.remove(ident)
        d.i_down_resp_valid.value = 1
        d.i_down_resp_id.value = ident
        d.i_down_resp_error.value = int(error)
        d.i_down_resp_rdata.value = data
        await self.step()
        d.i_down_resp_valid.value = 0
        d.i_down_resp_error.value = 0


@cocotb.test()
async def test_failed_read_answers_waiters_and_does_not_install(dut: Any) -> None:
    """Check failed read answers waiters and does not install."""
    b = Bench(dut)
    await b.reset()
    await b.request(0x1000, 1)
    first = await b.wait_down(1)
    await b.request(0x1000, 2)
    await b.step(12)
    assert not b.up
    assert len(b.down) == 1
    await b.response(first[2], error=True, data=(1 << 256) - 1)
    await b.step(24)
    assert sorted((r[0], r[2]) for r in b.up) == [(1, 1), (2, 1)]
    assert not dut.o_fatal_error.value
    await b.request(0x1000, 3)
    second = await b.wait_down(2)
    await b.response(second[2], data=0x12345678)
    await b.step(24)
    assert b.up[-1] == (3, 0x12345678, 0)
    await b.request(0x1000, 4)
    await b.step(24)
    assert b.up[-1] == (4, 0x12345678, 0)
    assert len(b.down) == 2


@cocotb.test()
async def test_failed_write_allocate_is_fatal(dut: Any) -> None:
    """Check failed write allocate is fatal."""
    b = Bench(dut)
    await b.reset()
    await b.request(0x1800, 1, write=True, data=0x12345678, strobes=15)
    fill = await b.wait_down(1)
    await b.step(12)
    assert [(i, err) for i, _, err in b.up] == [(1, 0)]
    assert fill[:2] == (0, 0x1800)
    await b.request(0x1840, 2)
    other = await b.wait_down(2)
    assert other[:2] == (0, 0x1840)
    b.failed = (fill[2], 0x1800, 0x12345678, 15)
    await b.response(fill[2], error=True, data=0)
    await b.step(12)
    assert len(b.up) == 1
    await b.response(other[2], data=0x89ABCDEF)
    await b.step(30)
    assert b.up[1:] == [(2, 0x89ABCDEF, 0)]
    assert dut.o_fatal_error.value
    assert int(dut.o_fatal_addr.value) == 0x1800
    assert not dut.o_up_req_ready.value
    assert len(b.up) == 2 and len(b.down) == 2
    assert int(dut.mshr_valid.value) != 0
    await b.reset()
    assert not dut.o_fatal_error.value and not dut.mshr_valid.value


@cocotb.test()
async def test_failed_writeback_retains_dirty_slot(dut: Any) -> None:
    """Check failed writeback retains dirty slot."""
    b = Bench(dut)
    await b.reset()
    data = int.from_bytes(bytes(range(32)), "little")
    await b.request(0x2000, 1, write=True, data=data, strobes=0xFFFFFFFF)
    await b.step(30)
    assert len(b.up) == 1 and not b.down
    dut.i_writeback_all.value = 1
    write = await b.wait_down(1)
    assert write[0] == 1 and write[1] == 0x2000 and write[3] == data
    assert write[4] == 0xFFFFFFFF
    b.failed = (write[2], 0x2000, data, 0xFFFFFFFF)
    await b.response(write[2], error=True)
    await b.step(30)
    assert dut.o_fatal_error.value
    assert int(dut.o_fatal_addr.value) == 0x2000
    assert dut.o_maint_busy.value
    assert int(dut.wb_valid.value) != 0
    assert len(b.down) == 1, "Failed writes must not be automatically retried"
    dut.i_writeback_all.value = 0
    await b.reset()
    assert not dut.o_fatal_error.value and not dut.wb_valid.value


@cocotb.test()
async def test_failed_writeback_beside_successful_slot(dut: Any) -> None:
    """A second completion may free only its own dirty image."""
    b = Bench(dut)
    await b.reset()
    words = [int.from_bytes(bytes(range(n, n + 32)), "little") for n in (1, 129)]
    for n, data in enumerate(words):
        await b.request(0x2000 + n * 32, n, write=True, data=data, strobes=0xFFFFFFFF)
        await b.step(20)
    assert [(i, err) for i, _, err in b.up] == [(0, 0), (1, 0)]
    dut.i_writeback_all.value = 1
    first, second = await b.wait_down(1), await b.wait_down(2)
    for n, request in enumerate((first, second)):
        assert request[:2] == (1, 0x2000 + 32 * n) and request[3:] == (
            words[n],
            0xFFFFFFFF,
        )
    b.failed = (first[2], 0x2000, words[0], 0xFFFFFFFF)
    await b.response(first[2], error=True)
    await b.step(6)
    await b.response(second[2])
    await b.step(30)
    assert int(dut.wb_valid.value) == 1 << (first[2] & 7)
    assert len(b.down) == 2 and not b.live
    dut.i_writeback_all.value = 0
    await b.reset()
    assert not dut.o_fatal_error.value and not dut.wb_valid.value


@cocotb.test()
async def test_mixed_out_of_order_read_responses(dut: Any) -> None:
    """Check mixed out of order read responses."""
    b = Bench(dut)
    await b.reset()
    await b.request(0x1000, 1)
    a = await b.wait_down(1)
    await b.request(0x1040, 2)
    c = await b.wait_down(2)
    await b.response(c[2], error=True)
    await b.response(a[2], data=0xABCDEF)
    await b.step(32)
    by_id = {r[0]: r for r in b.up}
    assert len(b.up) == 2 and by_id[2][2] == 1
    assert by_id[1] == (1, 0xABCDEF, 0)
    assert not dut.o_fatal_error.value


@cocotb.test()
async def test_failed_waiter_pair_beside_successful_fill(dut: Any) -> None:
    """An out-of-order good fill is independent of both readers of a failed line."""
    b = Bench(dut)
    await b.reset()
    await b.request(0x1000, 1)
    failed = await b.wait_down(1)
    await b.request(0x1000, 2)
    await b.step(12)
    await b.request(0x1040, 3)
    good = await b.wait_down(2)
    await b.response(good[2], data=0x0123456789ABCDEF)
    await b.response(failed[2], error=True, data=(1 << 256) - 1)
    await b.step(32)
    assert len(b.up) == 3
    by_id = {r[0]: r for r in b.up}
    assert by_id[1][2] == by_id[2][2] == 1
    assert by_id[3] == (3, 0x0123456789ABCDEF, 0)
    assert not int(dut.o_fatal_error.value)
    await b.request(0x1000, 4)
    retry = await b.wait_down(3)
    assert retry[1] == 0x1000, "failed data was installed"
    await b.response(retry[2], data=0xA55AA55A)
    await b.step(24)
    assert b.up[-1] == (4, 0xA55AA55A, 0)
    assert len(b.up) == 4


@cocotb.test()
@cocotb.parametrize(traffic=["reads", "writes", "acks"])
async def test_returned_fill_under_hits(dut: Any, traffic: str) -> None:
    """Keep offering hits through a cold return and bound losses at each port."""
    b = Bench(dut)
    await b.reset()
    hot = [0x1000 + 32 * i for i in range(4)]
    for i, addr in enumerate(hot):
        await b.request(addr, i)
        miss = await b.wait_down(i + 1)
        await b.response(miss[2], data=100 + i)
        await b.step(12)
        assert b.up[-1] == (i, 100 + i, 0)
    b.up.clear()
    await b.request(0x1080, 7)
    cold = await b.wait_down(5)
    assert cold[:2] == (0, 0x1080)
    # Start stores later for "acks" so the fill writes its RAM row just
    # before the first store reaches W. Only its response then competes.
    stores = traffic != "reads"
    installing = traffic == "writes"
    start = 10 if traffic == "acks" else 0
    pending = dut.fw_valid_q if installing else dut.mshr_resp_any
    fire = dut.mshr_write_fire if installing else dut.mshr_resp_fire
    winner = dut.ack_pop if stores else dut.resp_data_now
    sel = dut.fw_sel_q if installing else dut.mshr_resp_sel
    offered = replied = stalls = 0
    live: set[int] = set()
    waited = 0
    cold_cycle = None
    first_loss = None
    for cycle in range(2080):
        # The cold request owns ID 7. Seven other IDs cover the hit pipeline.
        sending = cycle >= start and offered < 2064
        if sending:
            ident = offered % 7
            assert ident not in live
            dut.i_up_req_valid.value = 1
            dut.i_up_req_write.value = int(stores)
            dut.i_up_req_id.value = ident
            dut.i_up_req_addr.value = hot[offered % 4]
            dut.i_up_req_wstrb.value = 0xFF if stores else 0
            dut.i_up_req_wdata.value = offered + 1
        else:
            dut.i_up_req_valid.value = 0
        dut.i_down_resp_valid.value = int(cycle == 8)
        dut.i_down_resp_id.value = cold[2]
        dut.i_down_resp_rdata.value = 0xC01D
        await Timer(1, unit="ns")
        if sending:
            if dut.o_up_req_ready.value:
                live.add(ident)
                offered += 1
            else:
                # Withhold one tag launch to free the contended port.
                assert cycle > 8 and cold_cycle is None
                stalls += 1
        if pending.value and not fire.value:
            if first_loss is None:
                first_loss = cycle
            assert cycle == first_loss + waited
            assert int(sel.value) == cold[2] and winner.value
            waited += 1
        await b.step()
        if b.up:
            rid, data, error = b.up.pop()
            assert not error
            if rid == 7:
                assert data == 0xC01D
                assert cold_cycle is None
                cold_cycle = cycle
            else:
                assert rid == replied % 7
                live.remove(rid)
                if not stores:
                    assert data == 100 + replied % 4
                replied += 1
    assert len(b.down) == 5 and not live and replied == offered == 2064
    assert cold_cycle is not None
    dut._log.info(
        "%s losses=%d, reply at R+%d, stalls=%d, hit replies=%d",
        traffic,
        waited,
        cold_cycle - 8,
        stalls,
        replied,
    )
    # Count losses from selection, including the queued-ack-only case.
    # The install pick comes three cycles after R, the reply pick one
    # cycle after installation. Demand real contention on the chosen port.
    assert 0 < waited <= {"writes": 3, "reads": 4, "acks": 1}[traffic]
    assert cold_cycle - 8 <= 3 + 3 + 1 + 4
    assert stalls <= 1


@cocotb.test()
async def test_no_fetch_refill_waits_for_own_writeback(dut: Any) -> None:
    """Only a probe-free cache may install a full store without a fetch.

    Hold the first dirty eviction until its replacement of the same address
    has been blocked for twenty cycles. Check both generations downstream.
    """
    for k in range(4):
        b = Bench(dut)
        await b.reset()
        base = 0x3000 + 32 * k
        lines = [base + 256 * i for i in range(5)]
        data = [
            int.from_bytes(bytes((i * 37 + k + n) % 256 for n in range(32)), "little")
            for i in range(6)
        ]
        for i, addr in enumerate(lines):
            await b.request(addr, i, write=True, data=data[i], strobes=0xFFFFFFFF)
            await b.step(15)
            assert [(rid, err) for rid, _, err in b.up] == [
                (n, 0) for n in range(i + 1)
            ]
        first = await b.wait_down(1)
        assert first[:2] == (1, base) and first[3] == data[0], first
        await b.request(base, 5, write=True, data=data[5], strobes=0xFFFFFFFF)
        second = await b.wait_down(2)
        expected = dict(zip(lines[1:], data[1:5]))
        assert second[0] and second[3] == expected.pop(second[1])
        await b.response(second[2])
        await b.step(8)
        assert [(rid, err) for rid, _, err in b.up] == [(n, 0) for n in range(6)]
        for _ in range(20):
            await b.step()
            assert any(
                int(dut.mshr_state_q[i].value) == 4  # MS_WRITE
                and int(dut.mshr_line_q[i].value) == base >> 5
                and int(dut.mshr_wb_wait_q[i].value) == 1 << (first[2] & 7)
                for i in range(4)
            ), "no-fetch install did not wait for the old dirty writeback"
        assert len(b.down) == 2
        await b.response(first[2])
        await b.step(15)
        expected[base] = data[5]
        for addr, value in expected.items():
            await b.request(addr, 6)
            await b.step(12)
            assert b.up[-1] == (6, value, 0)
        dut.i_writeback_all.value = 1
        for index in range(3, 7):
            write = await b.wait_down(index)
            assert write[0] and write[3] == expected.pop(write[1])
            await b.response(write[2])
        await b.step(20)
        assert not b.live and not expected and len(b.down) == 6


@cocotb.test()
async def test_invalidate_all_drains_mixed_fills(dut: Any) -> None:
    """Drain an error and a good fill, then invalidate even the late install."""
    b = Bench(dut)
    await b.reset()
    await b.request(0x1000, 1)
    good = await b.wait_down(1)
    await b.request(0x1060, 2)
    bad = await b.wait_down(2)
    dut.i_invalidate_all.value = 1
    await b.response(bad[2], error=True)
    for _ in range(12):
        assert not dut.o_maint_busy.value
        assert not dut.o_up_req_ready.value
        await b.step()
    assert [(tag, error) for tag, _, error in b.up] == [(2, 1)]
    await b.response(good[2], data=0xA5A5)
    for _ in range(80):
        if dut.o_maint_busy.value:
            break
        await b.step()
    else:
        raise AssertionError("invalidate did not start after the fill drained")
    assert b.up[1:] == [(1, 0xA5A5, 0)]
    dut.i_invalidate_all.value = 0
    await b.step()
    await b.request(0x1000, 3)
    retry = await b.wait_down(3)
    assert retry[:2] == (0, 0x1000)
    await b.response(retry[2], data=0x5A5A)
    await b.step(24)
    assert b.up[2:] == [(3, 0x5A5A, 0)]
    assert not dut.o_fatal_error.value
