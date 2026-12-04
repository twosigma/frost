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

"""Narrow accesses must survive queuing without becoming cache-line accesses."""

from typing import Any

import cocotb
from cocotb.triggers import Timer
from config import RVY


class Bench:
    """Sample the adapter's public request and completion interfaces."""

    def __init__(self, dut: Any) -> None:
        """Initialize the interface and scoreboard."""
        self.dut = dut
        self.held: tuple[int, ...] | None = None
        self.resp_valid = 0
        self.resp_status = 0

    async def step(self, **inputs: int) -> dict[str, int]:
        """Advance one clock edge and sample the interface."""
        self.dut.i_clk.value = 0
        for name, value in inputs.items():
            getattr(self.dut, "i_" + name).value = value
        # The fabric decodes an OKAY data response before its response mux.
        self.resp_valid = inputs.get("resp_valid", self.resp_valid)
        self.resp_status = inputs.get("resp_status", self.resp_status)
        self.dut.i_resp_ok.value = int(bool(self.resp_valid) and self.resp_status == 0)
        await Timer(5, unit="ns")
        names = (
            "read_ready",
            "read_valid",
            "read_data",
            "read_status",
            "write_ready",
            "write_done",
            "write_status",
            "write_inflight",
            "fatal_error",
            "fatal_addr",
            "idle",
            "req_valid",
            "req_write",
            "req_addr",
            "req_size",
            "req_cache",
            "req_prot",
            "req_wdata",
            "req_wstrb",
            "read_hi",
            "read_tag",
            "req_wctag",
        )
        s = {n: int(getattr(self.dut, "o_" + n).value) for n in names}
        request = tuple(
            s["req_" + n]
            for n in ("write", "addr", "size", "cache", "prot", "wdata", "wstrb")
        )
        if self.held is not None and not int(self.dut.i_rst.value):
            assert s["req_valid"] and request == self.held
        self.held = (
            request
            if s["req_valid"]
            and not int(self.dut.i_req_ready.value)
            and not int(self.dut.i_rst.value)
            else None
        )
        self.dut.i_clk.value = 1
        await Timer(5, unit="ns")
        return s

    async def reset(self) -> None:
        """Reset the device and initialize its inputs."""
        await self.step(
            rst=1,
            read_enable=0,
            read_addr=0,
            read_size=0,
            read_device=0,
            read_resp_ready=0,
            write_enable=0,
            write_addr=0,
            write_size=0,
            write_device=0,
            write_buffered=0,
            write_data=0,
            write_strb=0,
            req_ready=0,
            resp_valid=0,
            resp_rdata=0,
            resp_status=0,
            read_cap=0,
            write_cap=0,
            write_hi=0,
            write_tag=0,
            resp_ctag=0,
        )
        await self.step(rst=0)


async def debug_byte_requests(dut: Any) -> tuple[int, int, int]:
    """Check both byte lanes and return the second page's request attributes."""
    b = Bench(dut)
    await b.reset()
    dut._log.info("debug base=%#x", int(cocotb.packages.riscv_pkg.DebugSliceBase.value))

    async def read(addr: int) -> tuple[int, int, int]:
        s = await b.step(read_enable=1, read_addr=addr, read_size=0, read_device=0)
        assert s["read_ready"]
        s = await b.step(read_enable=0, req_ready=1)
        assert s["req_valid"] and not s["req_write"]
        issued, size, cache = s["req_addr"], s["req_size"], s["req_cache"]
        dut._log.info(
            f"byte {addr:#x} -> addr={issued:#x} size={size} cache={cache:04b}"
        )
        await b.step(req_ready=0, resp_valid=1, resp_rdata=0xA5 << (8 * (addr & 63)))
        s = await b.step(resp_valid=0, read_resp_ready=1)
        assert s["read_valid"] and s["read_status"] == 0
        assert (s["read_data"] >> (8 * (addr & 7))) & 255 == 0xA5
        assert (await b.step(read_resp_ready=0))["idle"]
        return issued, size, cache

    assert await read(0x17FFF) == (0x17FFF, 0, 2)
    return await read(0x18003)


@cocotb.test()
async def strict_byte_reads_across_debug_page(dut: Any) -> None:
    """With Normal caching off, neither page may widen a byte read."""
    assert await debug_byte_requests(dut) == (0x18003, 0, 2)


@cocotb.test()
async def all_narrow_sizes_and_lanes(dut: Any) -> None:
    """Preserve each naturally aligned byte/half/word/dword transaction."""
    b = Bench(dut)
    await b.reset()
    for size in range(4):
        for offset in range(0, 64, 1 << size):
            addr = 0x12_4000_0040 + offset
            strb = ((1 << (1 << size)) - 1) << (offset & 7)
            data = 0xA2B3_C4D5_E6F7_0819
            s = await b.step(
                write_enable=1,
                write_addr=addr,
                write_size=size,
                write_device=1,
                write_data=data,
                write_strb=strb,
            )
            assert s["write_ready"]
            s = await b.step(write_enable=0)
            assert s["req_valid"] and s["req_write"]
            assert (s["req_addr"], s["req_size"], s["req_cache"]) == (addr, size, 0)
            assert s["req_wstrb"] == ((1 << (1 << size)) - 1) << offset
            assert (s["req_wdata"] >> (8 * (offset & ~7))) & ((1 << 64) - 1) == data
            for _ in range(3):
                assert not (await b.step())["write_done"]
            await b.step(req_ready=1)
            for _ in range(3):
                s = await b.step(req_ready=0)
                assert (
                    not s["req_valid"] and s["write_inflight"] and not s["write_done"]
                )
            await b.step(resp_valid=1)
            assert (await b.step(resp_valid=0))["write_done"]
            await b.step(read_enable=1, read_addr=addr, read_size=size, read_device=1)
            s = await b.step(read_enable=0, req_ready=1)
            assert s["req_valid"] and not s["req_write"]
            assert (s["req_addr"], s["req_size"], s["req_cache"]) == (addr, size, 0)
            await b.step(req_ready=0)
            response = sum((0x100 + lane) << (64 * lane) for lane in range(8))
            await b.step(resp_valid=1, resp_rdata=response)
            s = await b.step(resp_valid=0)
            assert s["read_valid"] and s["read_data"] == 0x100 + (offset // 8)
            await b.step(read_resp_ready=1)
            await b.step(read_resp_ready=0)
    assert (await b.step())["idle"]


@cocotb.test()
async def single_cycle_reset_drops_every_request(dut: Any) -> None:
    """One reset cycle drops active and queued work, whatever arrives on its edge."""
    b = Bench(dut)
    await b.reset()
    await b.step(
        write_enable=1,
        write_addr=0x4000_0000,
        write_size=2,
        write_device=1,
        write_data=0x33,
        write_strb=0xF,
    )
    await b.step(write_addr=0x10008, write_size=3, write_device=0, write_strb=0xFF)
    await b.step(write_enable=0, req_ready=1)
    s = await b.step(
        req_ready=0, read_enable=1, read_addr=0x4000_0040, read_size=2, read_device=1
    )
    assert s["write_inflight"]

    await b.step(rst=1, read_enable=1, write_enable=1, req_ready=1, resp_valid=1)
    s = await b.step(rst=0, read_enable=0, write_enable=0, req_ready=0, resp_valid=0)
    assert s["idle"] and not s["req_valid"] and not s["write_inflight"]
    assert not s["read_valid"] and not s["write_done"]
    assert s["read_ready"] and s["write_ready"]
    for _ in range(3):
        s = await b.step()
        assert s["idle"] and not s["req_valid"]

    # A new read goes out as the first request, and its reply reaches the core.
    await b.step(
        read_enable=1,
        read_addr=0x4000_0080,
        read_size=3,
        read_device=1,
        read_resp_ready=0,
    )
    s = await b.step(read_enable=0, req_ready=1)
    assert s["req_valid"] and not s["req_write"] and s["req_addr"] == 0x4000_0080
    await b.step(req_ready=0)
    await b.step(resp_valid=1, resp_rdata=0x1234)
    s = await b.step(resp_valid=0)
    assert s["read_valid"] and s["read_data"] == 0x1234
    await b.step(read_resp_ready=1)
    assert (await b.step(read_resp_ready=0))["idle"]


@cocotb.test()
async def two_stores_wait_for_real_completion_and_propagate_errors(dut: Any) -> None:
    """Backpressured stores retain order, with one completion per B response."""
    b = Bench(dut)
    await b.reset()
    await b.step(
        write_enable=1,
        write_addr=0x4000_0000,
        write_size=2,
        write_device=1,
        write_data=0x33,
        write_strb=0xF,
    )
    await b.step(write_addr=0x10008, write_size=3, write_device=0, write_strb=0xFF)
    for _ in range(5):
        s = await b.step(write_enable=0)
        assert not s["write_ready"] and not s["write_done"]
        assert s["req_addr"] == 0x4000_0000 and s["req_cache"] == 0
    await b.step(req_ready=1)
    for _ in range(20):
        s = await b.step(req_ready=0)
        assert s["write_inflight"] and not s["req_valid"] and not s["write_done"]
    await b.step(resp_valid=1, resp_status=2)
    s = await b.step(resp_valid=0, req_ready=1)
    assert s["write_done"] and s["write_status"] == 2
    assert s["req_valid"] and s["req_addr"] == 0x10008 and s["req_cache"] == 2
    await b.step(req_ready=0)
    await b.step(resp_valid=1, resp_status=3)
    s = await b.step(resp_valid=0)
    assert s["write_done"] and s["write_status"] == 3
    assert not s["write_inflight"]
    assert (await b.step())["idle"]


@cocotb.test()
async def full_queue_write_turnover(dut: Any) -> None:
    """Replace W0 with W2 as W1 takes the port, then attribute W1's reply."""
    for ready in (0, 1):
        for buffered in (0, 1):
            for status in (0, 2, 3):
                await _write_turnover(dut, ready, buffered, status)


async def _write_turnover(dut: Any, ready: int, buffered: int, status: int) -> None:
    b = Bench(dut)
    await b.reset()
    # Address, size, AxCACHE, data, byte strobes within the CPU dword.
    w0 = (0x4000_0000, 2, 0, 0x1234_5678, 0x0F)
    w1 = (0x10008, 3, 2, 0xA1B2_C3D4_E5F6_0718, 0xFF)
    w2 = (0x10010, 1, 2, 0x9ABC, 0x03)

    async def edge(
        request: tuple[int, ...] | None = None,
        *,
        push: tuple[int, ...] | None = None,
        done: int | None = None,
        fatal: bool = False,
        **inputs: int,
    ) -> dict[str, int]:
        if push is not None:
            addr, size, cache, data, strb = push
            inputs.update(
                write_addr=addr,
                write_size=size,
                write_device=int(cache == 0),
                write_data=data,
                write_strb=strb,
            )
        s = await b.step(write_enable=int(push is not None), **inputs)
        if push is not None:
            assert s["write_ready"]
        assert s["req_valid"] == (request is not None)
        if request is not None:
            addr, size, cache, data, strb = request
            assert s["req_write"]
            assert (s["req_addr"], s["req_size"], s["req_cache"]) == (addr, size, cache)
            assert s["req_wstrb"] == strb << (addr & 63)
            assert (s["req_wdata"] >> (8 * (addr & 63))) & ((1 << 64) - 1) == data
        assert s["write_done"] == (done is not None)
        if done is not None:
            assert s["write_status"] == done
        assert s["fatal_error"] == fatal
        if fatal:
            assert s["fatal_addr"] == w1[0]
            assert not s["write_ready"] and not s["read_ready"]
        return s

    await edge(push=w0, write_buffered=0)
    await edge(w0, push=w1, write_buffered=buffered)
    assert not (await edge(w0, req_ready=1))["write_ready"]
    assert not (await edge(req_ready=ready))["write_ready"]

    # W0 is still counted until this edge. Only its OKAY frees room for W2.
    s = await edge(w1, push=w2, write_buffered=0, resp_valid=1, resp_status=0)
    assert s["write_inflight"] and dut.i_write_enable.value and dut.i_resp_valid.value
    assert int(dut.i_req_ready.value) == ready
    s = await edge(None if ready else w1, done=0, resp_valid=0)
    assert not s["write_ready"]
    if not ready:
        assert not (await edge(w1))["write_ready"]
        assert not (await edge(w1, req_ready=1))["write_ready"]
    assert not (await edge(req_ready=0))["write_ready"]

    # An error cannot turn over the request on the response edge.
    s = await edge(None if status else w2, resp_valid=1, resp_status=status)
    assert s["write_ready"] == (not (buffered and status))
    if buffered and status:
        for _ in range(12):
            await edge(fatal=True, resp_valid=0, req_ready=1)
        await b.reset()
    else:
        await edge(w2, done=status, resp_valid=0, req_ready=1)
        await edge()
        await edge(resp_valid=1, resp_status=0)
        await edge(done=0, resp_valid=0)
    s = await edge()
    assert s["idle"] and s["write_ready"] and not s["write_inflight"]


@cocotb.test()
async def side_effect_read_issues_once_and_holds_its_result(dut: Any) -> None:
    """One request handoff produces one read despite long request/response stalls."""
    b = Bench(dut)
    await b.reset()
    for offset in range(0, 64, 8):
        s = await b.step(read_addr=0x10000 + offset, read_size=3, read_device=0)
        assert s["idle"] and s["read_ready"] and not s["req_valid"]
    await b.step(read_enable=1, read_addr=0x4000_0004, read_size=2, read_device=1)
    for _ in range(12):
        s = await b.step(read_enable=0, read_addr=0x10038, read_size=0, read_device=0)
        assert s["req_valid"] and not s["read_valid"] and not s["read_ready"]
        assert (s["req_addr"], s["req_size"], s["req_cache"]) == (0x4000_0004, 2, 0)
    await b.step(req_ready=1)
    for n in range(30):
        assert not (await b.step(req_ready=0, read_addr=0x10000 + 8 * (n % 8)))[
            "req_valid"
        ]
    await b.step(resp_valid=1, resp_rdata=0xDEADBEEF << 32, resp_status=3)
    for _ in range(15):
        s = await b.step(resp_valid=0)
        assert s["read_valid"] and s["read_status"] == 3
        assert s["read_data"] == 0xDEADBEEF << 32
        assert not s["req_valid"] and not s["read_ready"]
    await b.step(read_resp_ready=1)
    assert (await b.step())["idle"]


@cocotb.test()
async def stalled_read_does_not_change_when_store_arrives(dut: Any) -> None:
    """Check that a queued store cannot replace an already presented request."""
    b = Bench(dut)
    await b.reset()
    await b.step(read_enable=1, read_addr=0x10000, read_size=3)
    await b.step(read_enable=0)
    await b.step(
        write_enable=1,
        write_addr=0x4000_0000,
        write_size=2,
        write_device=1,
        write_strb=15,
    )
    s = await b.step(write_enable=0, req_ready=1)
    assert not s["req_write"] and s["req_addr"] == 0x10000
    await b.step(req_ready=0)
    await b.step(resp_valid=1, resp_rdata=0x99)
    s = await b.step(resp_valid=0, req_ready=1)
    assert s["req_write"] and s["req_addr"] == 0x4000_0000
    assert s["read_valid"] and s["read_data"] == 0x99
    await b.step(req_ready=0, read_resp_ready=1)
    await b.step(resp_valid=1)
    await b.step(resp_valid=0)
    assert (await b.step())["idle"]


@cocotb.test()
async def test_pending_read_under_write_turnover(dut: Any) -> None:
    """Check write-first turnover against a parked read and drain when writes stop."""
    b = Bench(dut)
    await b.reset()
    store, load = 0x4000_0000, 0x4000_0040
    s = await b.step(
        write_enable=1,
        write_addr=store,
        write_device=1,
        write_size=3,
        write_data=123,
        write_strb=0xFF,
        req_ready=1,
    )
    assert s["write_ready"]
    s = await b.step()
    assert s["write_ready"] and s["req_valid"] and s["req_write"]
    s = await b.step(
        write_enable=0, read_enable=1, read_addr=load, read_size=3, read_device=1
    )
    assert s["read_ready"] and s["write_inflight"]
    turns = 2048
    for waited in range(turns + 2):
        s = await b.step(read_enable=0, resp_valid=1, write_enable=int(waited < turns))
        assert s["req_valid"] and s["write_ready"]
        if not s["req_write"]:
            break
        assert s["req_addr"] == store and dut.read_pending_q.value
        assert s["write_done"] == int(waited > 0)
    else:
        raise AssertionError("Read did not drain")
    assert s["req_addr"] == load
    s = await b.step(write_enable=0, resp_rdata=0xABCD)
    assert s["write_done"]
    s = await b.step(resp_valid=0, read_resp_ready=1)
    assert s["read_valid"] and s["read_data"] == 0xABCD
    assert (await b.step())["idle"]
    assert waited >= turns
    dut._log.info("Pending read launched and drained after %d write turnovers", waited)


CAP_LO = 0x1122_3344_5566_7788
CAP_HI = 0x99AA_BBCC_DDEE_F00F
MASK64 = (1 << 64) - 1


@cocotb.test(skip=not RVY)
async def capability_store_is_one_sixteen_byte_request(dut: Any) -> None:
    """Check that a capability store is one 16-byte beat with its tag on the granule's lane."""
    b = Bench(dut)
    await b.reset()
    for granule in range(4):
        for tag in (1, 0):
            addr = 0x2000 + 0x40 + 16 * granule
            s = await b.step(
                write_enable=1,
                write_addr=addr,
                write_size=3,
                write_device=0,
                write_cap=1,
                write_data=CAP_LO,
                write_hi=CAP_HI,
                write_tag=tag,
                write_strb=0xFF,
            )
            assert s["write_ready"]
            # The payload inputs change after the handoff; the request must not.
            s = await b.step(
                write_enable=0, write_cap=0, write_hi=0, write_tag=0, write_data=0
            )
            for _ in range(3):
                assert s["req_valid"] and s["req_write"]
                assert (s["req_addr"], s["req_size"], s["req_cache"]) == (addr, 4, 2)
                assert s["req_wstrb"] == 0xFFFF << (16 * granule)
                assert (s["req_wdata"] >> (128 * granule)) & ((1 << 128) - 1) == (
                    CAP_HI << 64
                ) | CAP_LO
                assert s["req_wctag"] == tag << granule
                assert s["write_inflight"] and not s["write_done"]
                s = await b.step()
            await b.step(req_ready=1)
            for _ in range(2):
                s = await b.step(req_ready=0)
                assert not s["req_valid"] and s["write_inflight"]
            await b.step(resp_valid=1)
            s = await b.step(resp_valid=0)
            assert s["write_done"] and s["write_status"] == 0
    assert (await b.step())["idle"]


@cocotb.test(skip=not RVY)
async def other_stores_never_carry_a_tag(dut: Any) -> None:
    """Check that a store that is not capability-width has no tag, whatever the tag input."""
    b = Bench(dut)
    await b.reset()
    # A capability store queued behind a dword store: each keeps its own form.
    await b.step(
        write_enable=1,
        write_addr=0x2048,
        write_size=3,
        write_device=0,
        write_cap=0,
        write_data=CAP_LO,
        write_hi=CAP_HI,
        write_tag=1,
        write_strb=0xFF,
    )
    await b.step(write_addr=0x2060, write_cap=1, write_tag=1)
    s = await b.step(write_enable=0, write_cap=0, write_tag=0, req_ready=1)
    assert s["req_valid"] and s["req_write"] and s["req_addr"] == 0x2048
    assert s["req_size"] == 3 and s["req_wctag"] == 0
    assert s["req_wstrb"] == 0xFF << 8
    await b.step(req_ready=0)
    await b.step(resp_valid=1)
    s = await b.step(resp_valid=0, req_ready=1)
    assert s["req_valid"] and s["req_write"] and s["req_addr"] == 0x2060
    assert s["req_size"] == 4 and s["req_wctag"] == 1 << 2
    assert s["req_wstrb"] == 0xFFFF << 32
    await b.step(req_ready=0)
    await b.step(resp_valid=1)
    await b.step(resp_valid=0)
    assert (await b.step())["idle"]


@cocotb.test(skip=not RVY)
async def capability_load_returns_both_dwords_and_the_tag(dut: Any) -> None:
    """Check that a capability load is one 16-byte read; its tag needs an OKAY response."""
    b = Bench(dut)
    await b.reset()
    line = sum((0x1000 + lane) << (64 * lane) for lane in range(8))
    for granule in range(4):
        # (tag lanes returned, status, tag expected)
        for ctag, status, expect in (
            (1 << granule, 0, 1),
            (0xF ^ (1 << granule), 0, 0),
            (0xF, 2, 0),
            (0xF, 3, 0),
        ):
            addr = 0x2000 + 0x80 + 16 * granule
            s = await b.step(
                read_enable=1, read_addr=addr, read_size=3, read_device=0, read_cap=1
            )
            assert s["read_ready"]
            s = await b.step(read_enable=0, read_cap=0, read_addr=0)
            # Held whole from the handoff to the response: the read slot shows
            # busy on every cycle, as it does for a dword read.
            for _ in range(3):
                assert s["req_valid"] and not s["req_write"]
                assert (s["req_addr"], s["req_size"], s["req_cache"]) == (addr, 4, 2)
                assert not s["read_ready"] and not s["read_valid"]
                s = await b.step()
            await b.step(req_ready=1)
            for _ in range(2):
                s = await b.step(req_ready=0)
                assert not s["read_ready"] and not s["read_valid"]
            await b.step(
                resp_valid=1, resp_rdata=line, resp_status=status, resp_ctag=ctag
            )
            s = await b.step(resp_valid=0, resp_status=0, resp_ctag=0)
            assert s["read_valid"] and s["read_status"] == status
            assert s["read_data"] == 0x1000 + 2 * granule
            assert s["read_hi"] == 0x1000 + 2 * granule + 1
            assert s["read_tag"] == expect
            assert not s["read_ready"]
            await b.step(read_resp_ready=1)
            await b.step(read_resp_ready=0)
    # A dword read of the same place returns no upper half and no tag.
    await b.step(read_enable=1, read_addr=0x2088, read_size=3, read_device=0)
    s = await b.step(read_enable=0, req_ready=1)
    assert s["req_valid"] and s["req_size"] == 3
    await b.step(req_ready=0)
    await b.step(resp_valid=1, resp_rdata=line, resp_ctag=0xF)
    s = await b.step(resp_valid=0, resp_ctag=0)
    assert s["read_valid"] and s["read_data"] == 0x1001
    assert s["read_hi"] == 0 and s["read_tag"] == 0
    await b.step(read_resp_ready=1)
    assert (await b.step(read_resp_ready=0))["idle"]
