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

"""Unit tests for nic_rx_engine (hw/rtl/peripherals/nic/nic_rx_engine.sv).

The engine runs against the DMA model of dma_model.py (a memory with
out-of-order responses) and a beat source standing in for the RX FIFO.
Frames must land byte-exact at any buffer offset, with nothing written
outside the buffers and the status words. A status write is issued only
after the data writes are answered, and only one is in flight at a time.
"""

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from cocotb_tests.nic.page_edges import page_bins, page_edges
from cocotb_tests.nic.dma_model import (
    ABORT,
    DONE,
    ERR,
    KIND_DATA,
    KIND_DESC,
    KIND_STATUS,
    LINE,
    TRUNC,
    DmaModel,
    Memory,
    desc_addr,
    desc_status,
    post_desc,
    post_desc64,
)

RING = 0x8010_0000
SIZE_LOG2 = 3
ENTRIES = 1 << SIZE_LOG2
BUF = 0x8020_0000
STATION = bytes([0x02, 0x11, 0x22, 0x33, 0x44, 0x55])
OTHER = bytes([0x02, 0xAA, 0xBB, 0xCC, 0xDD, 0xEE])
BROADCAST = bytes([0xFF] * 6)
MULTICAST = bytes([0x01, 0x00, 0x5E, 0x01, 0x02, 0x03])


class _Env:
    def __init__(
        self,
        dut: Any,
        seed: int,
        latency: tuple[int, int] = (2, 14),
        status_latency: tuple[int, int] | None = None,
    ) -> None:
        self.dut = dut
        self.rng = random.Random(seed)
        self.mem = Memory()
        self.model = DmaModel(
            dut,
            self.mem,
            seed=seed + 100,
            latency=latency,
            status_latency=status_latency,
        )
        self.completions: list[tuple[int, int]] = []  # (flags, bytes)
        self.posted: dict[int, bytes] = {}
        self.filtered = 0
        self.beats_taken = 0
        self.abort_source = False
        self._task = cocotb.start_soon(self._collect())

    async def _collect(self) -> None:
        dut = self.dut
        while True:
            await FallingEdge(dut.i_clk)
            if int(dut.o_complete.value):
                self.completions.append(
                    (int(dut.o_complete_flags.value), int(dut.o_complete_bytes.value))
                )
            if int(dut.o_filtered.value):
                self.filtered += 1

    def stop(self) -> None:
        self._task.cancel()
        self.model.stop()

    async def push_frame(self, payload: bytes, gap: float = 0.1) -> bool:
        """Offer the frame beat by beat; False if the push was abandoned."""
        dut = self.dut
        pos = 0
        while pos < len(payload):
            n = min(8, len(payload) - pos)
            while self.rng.random() < gap:
                await FallingEdge(dut.i_clk)
            await FallingEdge(dut.i_clk)
            chunk = payload[pos : pos + n] + bytes(8 - n)
            dut.i_fifo_data.value = int.from_bytes(chunk, "little")
            dut.i_fifo_code.value = ((1 if pos + n == len(payload) else 0) << 3) | (
                n - 1
            )
            dut.i_fifo_valid.value = 1
            for _ in range(5000):
                await Timer(2, unit="ps")  # after the memory model's decision
                if int(dut.o_fifo_ready.value) == 1:
                    break
                if self.abort_source:
                    dut.i_fifo_valid.value = 0
                    return False
                await FallingEdge(dut.i_clk)
            else:
                raise AssertionError("beat never taken")
            await RisingEdge(dut.i_clk)
            await Timer(1, unit="ps")
            dut.i_fifo_valid.value = 0
            self.beats_taken += 1
            pos += n
        return True

    async def wait_completions(self, n: int, limit: int = 20000) -> None:
        for _ in range(limit):
            await FallingEdge(self.dut.i_clk)
            if len(self.completions) >= n:
                return
        raise AssertionError(f"{len(self.completions)} of {n} completions")

    async def wait_descriptor_fetched(self, limit: int = 2000) -> None:
        """Wait until the engine's descriptor read has been answered.

        A test may then withhold responses or acceptance without starving it.
        """
        for _ in range(limit):
            await FallingEdge(self.dut.i_clk)
            if (
                any(r["kind"] == KIND_DESC for r in self.model.log)
                and not self.model.pending
            ):
                return
        raise AssertionError("descriptor never fetched")

    async def wait_idle(self, limit: int = 2000) -> None:
        for _ in range(limit):
            await FallingEdge(self.dut.i_clk)
            if int(self.dut.o_idle.value) == 1:
                return
        raise AssertionError("engine never idle")

    def frame(self, length: int, da: bytes = STATION) -> bytes:
        body = bytes(self.rng.getrandbits(8) for _ in range(length - 6))
        return da + body

    def post(self, index: int, buf_addr: int, buf_len: int) -> None:
        post = post_desc64 if int(self.dut.i_wide_mode.value) else post_desc
        post(self.mem, RING, index, buf_addr, buf_len)
        self.posted[index] = self.mem.read_bytes(desc_addr(RING, index), 16)

    async def doorbell(self, tail: int) -> None:
        await FallingEdge(self.dut.i_clk)
        self.dut.i_tail.value = tail % ENTRIES

    def check_written(
        self, expected_ranges: list[tuple[int, int]], first: int = 0
    ) -> None:
        """Check each frame's data lanes and every status attempt's address and mask."""
        wide = bool(self.dut.i_wide_mode.value)
        checksum = bool(self.dut.i_rx_csum_en.value)
        status_offset = 12 if wide and not checksum else 8
        status_size = 8 if checksum else 4
        writes = iter(r for r in self.model.log if r["write"])
        for n, (addr, length) in enumerate(expected_ranges):
            index = (first + n) % ENTRIES
            base = desc_addr(RING, index)
            remaining = set(range(addr, addr + length))
            for r in writes:
                line, mask = r["addr"], r["wstrb"]
                assert line % LINE == 0 and mask
                if r["kind"] == KIND_STATUS:
                    status = base + status_offset
                    assert line == status & -LINE and mask == (
                        (1 << status_size) - 1
                    ) << (status % LINE), (
                        f"descriptor {index}: expected status at {status:#x}, got line {line:#x} mask {mask:#x}"
                    )
                    assert not remaining, (
                        f"descriptor {index}: missing {len(remaining)} bytes"
                    )
                    if r.get("withdrawn"):
                        continue
                    break
                assert r["kind"] == KIND_DATA, r
                lanes = {line + i for i in range(LINE) if mask >> i & 1}
                assert lanes <= remaining, (
                    f"descriptor {index}: stray DMA bytes {lanes - remaining}"
                )
                remaining -= lanes
            else:
                raise AssertionError(f"missing status for descriptor {index}")
            before = self.posted[index]
            after = self.mem.read_bytes(base, 16)
            # Extended checksum writes repeat the buffer length in bytes 8-9.
            start = 10 if wide and checksum else status_offset
            end = 14 if checksum and not wide else status_offset + status_size
            assert after[:start] == before[:start] and after[end:] == before[end:], (
                f"descriptor {index}: overwritten field {before.hex()} -> {after.hex()}"
            )
        assert next(writes, None) is None, "extra DMA write"


async def _setup(
    dut: Any,
    seed: int,
    promisc: int = 1,
    latency: tuple[int, int] = (2, 14),
    status_latency: tuple[int, int] | None = None,
) -> _Env:
    Clock(dut.i_clk, 10, unit="ns").start()
    for sig in (
        dut.i_enable,
        dut.i_wide_mode,
        dut.i_rx_csum_en,
        dut.i_base,
        dut.i_size_log2,
        dut.i_tail,
        dut.i_restart,
        dut.i_promisc,
        dut.i_mac,
        dut.i_stop,
        dut.i_abort,
        dut.i_fifo_valid,
        dut.i_fifo_data,
        dut.i_fifo_code,
        dut.i_req_ready,
        dut.i_resp_valid,
        dut.i_resp_kind,
        dut.i_resp_tag,
        dut.i_resp_error,
        dut.i_resp_rdata,
    ):
        sig.value = 0
    dut.i_rst.value = 1
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    dut.i_base.value = RING
    dut.i_size_log2.value = SIZE_LOG2
    dut.i_promisc.value = promisc
    dut.i_mac.value = int.from_bytes(STATION, "little")
    env = _Env(dut, seed, latency, status_latency)
    await FallingEdge(dut.i_clk)
    dut.i_enable.value = 1
    return env


@cocotb.test()
@cocotb.parametrize(wide=[False, True])
async def test_frames_into_buffers(dut: Any, wide: bool) -> None:
    """Frames at random offsets preserve data and status without stray writes."""
    env = await _setup(dut, 1)
    dut.i_wide_mode.value = int(wide)
    await FallingEdge(dut.i_clk)
    frames = []
    ranges = []
    for i in range(ENTRIES - 1):
        addr = BUF + i * 0x3000 + env.rng.randrange(64)
        length = env.rng.choice([60, 61, 64, 65, 100, 1518, 1500, 9000]) if i else 60
        env.post(i, addr, 9216)
        frames.append((addr, env.frame(length)))
        ranges.append((addr, length))
    await env.doorbell(ENTRIES - 1)
    for _, f in frames:
        assert await env.push_frame(f)
    await env.wait_completions(ENTRIES - 1)
    await env.wait_idle()
    for i, (addr, f) in enumerate(frames):
        status = env.mem.read_word32(desc_addr(RING, i) + (12 if wide else 8))
        assert status == DONE | len(f), f"desc {i} status {status:#x}"
        assert env.mem.read_bytes(addr, len(f)) == f, f"frame {i} data differs"
    assert [c for c in env.completions] == [(0, len(f)) for _, f in frames]
    env.check_written(ranges)
    assert int(dut.o_head.value) == ENTRIES - 1
    assert not env.model.violations, env.model.violations
    env.stop()


@cocotb.test()
async def test_status_after_data_slow_memory(dut: Any) -> None:
    """Slow memory must preserve status and completion order across a ring wrap."""
    env = await _setup(dut, 2, latency=(10, 60))
    expected = []
    for first, count in ((0, ENTRIES - 1), (ENTRIES - 1, 3)):
        frames = []
        env.model.log.clear()
        for n in range(count):
            index = (first + n) % ENTRIES
            addr = BUF + index * 0x1000 + env.rng.randrange(64)
            env.post(index, addr, 2048)
            frames.append((addr, env.frame(env.rng.randrange(60, 200))))
        await env.doorbell(first + count)
        for _, f in frames:
            assert await env.push_frame(f, gap=0.0)
            expected.append((0, len(f)))
        await env.wait_completions(len(expected))
        await env.wait_idle()
        env.check_written([(addr, len(f)) for addr, f in frames], first)
        assert env.completions == expected
        for n, (addr, f) in enumerate(frames):
            assert desc_status(env.mem, RING, (first + n) % ENTRIES) == DONE | len(f)
            assert env.mem.read_bytes(addr, len(f)) == f
    assert not env.model.violations, env.model.violations
    env.stop()


@cocotb.test()
async def test_one_status_write_in_flight(dut: Any) -> None:
    """With slow status responses, each status write waits for the previous one's response."""
    env = await _setup(dut, 12, latency=(1, 4), status_latency=(150, 150))
    frames = []
    for i in range(4):
        addr = BUF + i * 0x1000 + env.rng.randrange(64)
        env.post(i, addr, 2048)
        frames.append((addr, env.frame(64)))
    await env.doorbell(4)
    for _, f in frames:
        assert await env.push_frame(f, gap=0.0)
    await env.wait_completions(4)
    status_cycles = [r["cycle"] for r in env.model.log if r["kind"] == 2]
    assert len(status_cycles) == 4
    assert all(b - a >= 150 for a, b in zip(status_cycles, status_cycles[1:])), (
        status_cycles
    )
    assert not env.model.violations, env.model.violations
    env.stop()


@cocotb.test()
async def test_filter(dut: Any) -> None:
    """Station, broadcast, and multicast frames are taken; another unicast is filtered.

    A filtered frame is consumed without a descriptor.
    """
    env = await _setup(dut, 3, promisc=0)
    for i in range(3):
        env.post(i, BUF + i * 0x1000 + 2, 2048)
    await env.doorbell(3)
    plan = [STATION, OTHER, BROADCAST, OTHER, MULTICAST]
    frames = [env.frame(64 + 7 * k, da) for k, da in enumerate(plan)]
    for f in frames:
        assert await env.push_frame(f)
    await env.wait_completions(3)
    await env.wait_idle()
    taken = [f for f in frames if f[:6] != OTHER]
    for i, f in enumerate(taken):
        assert desc_status(env.mem, RING, i) == DONE | len(f)
        assert env.mem.read_bytes(BUF + i * 0x1000 + 2, len(f)) == f
    assert env.filtered == 2
    assert int(dut.o_head.value) == 3
    env.check_written([(BUF + i * 0x1000 + 2, len(f)) for i, f in enumerate(taken)])
    assert not env.model.violations, env.model.violations
    env.stop()


@cocotb.test()
async def test_truncation_and_bad_descriptors(dut: Any) -> None:
    """A short buffer truncates; bad buffers complete with ERR and the ring moves on.

    The bad buffers have length 0, lie outside the aperture, or straddle its end.
    """
    env = await _setup(dut, 4)
    cases = [
        (BUF + 5, 100, 300, DONE | TRUNC | 300),
        (BUF + 0x1000, 0, 80, DONE | ERR | 80),
        (0x1000_0000, 100, 90, DONE | ERR | 90),
        (0xBFFF_FFF0, 100, 70, DONE | ERR | 70),
        (BUF + 0x2000 + 31, 2048, 200, DONE | 200),
    ]
    frames = []
    for i, (addr, buf_len, length, _) in enumerate(cases):
        env.post(i, addr, buf_len)
        frames.append(env.frame(length))
    await env.doorbell(len(cases))
    for f in frames:
        assert await env.push_frame(f)
    await env.wait_completions(len(cases))
    await env.wait_idle()
    for i, (addr, buf_len, length, status) in enumerate(cases):
        assert desc_status(env.mem, RING, i) == status, (
            f"desc {i}: {desc_status(env.mem, RING, i):#x} != {status:#x}"
        )
    assert env.mem.read_bytes(BUF + 5, 100) == frames[0][:100]
    assert env.mem.read_bytes(BUF + 0x2000 + 31, 200) == frames[4]
    env.check_written(
        [
            (addr, 0 if status & ERR else min(size, length))
            for addr, size, length, status in cases
        ]
    )
    flags = [c[0] for c in env.completions]
    assert flags == [1, 2, 2, 2, 0], flags  # TRUNC, ERR, ERR, ERR, clean
    assert int(dut.o_head.value) == len(cases)
    assert not env.model.violations, env.model.violations
    env.stop()


@cocotb.test()
async def test_ring_empty_holds_frame(dut: Any) -> None:
    """With no descriptor posted the frame waits in the FIFO; posting one releases it."""
    env = await _setup(dut, 5)
    f = env.frame(200)
    push = cocotb.start_soon(env.push_frame(f))
    for _ in range(300):
        await FallingEdge(dut.i_clk)
        assert int(dut.o_fifo_ready.value) == 0
    assert env.beats_taken == 0
    assert not [r for r in env.model.log], "a request was issued with nothing posted"
    env.post(0, BUF + 9, 2048)
    await env.doorbell(1)
    assert await push
    await env.wait_completions(1)
    assert desc_status(env.mem, RING, 0) == DONE | 200
    assert env.mem.read_bytes(BUF + 9, 200) == f
    assert not env.model.violations, env.model.violations
    env.stop()


@cocotb.test()
async def test_doorbell_rereads_posted_descriptor(dut: Any) -> None:
    """Descriptor 1 shares its line with 0; posted after that line was prefetched, it is re-read."""
    env = await _setup(dut, 6)
    stale = BUF + 0x3000
    real = BUF + 0x4000 + 3
    env.post(0, BUF + 1, 2048)
    env.post(1, stale, 2048)  # the image the prefetch of line 0 will see
    await env.doorbell(1)
    for _ in range(200):
        await FallingEdge(dut.i_clk)
        if any(r["kind"] == KIND_DESC for r in env.model.log) and not env.model.pending:
            break
    assert len([r for r in env.model.log if r["kind"] == KIND_DESC]) == 1
    env.post(1, real, 2048)
    await env.doorbell(2)
    f0, f1 = env.frame(80), env.frame(90)
    assert await env.push_frame(f0)
    assert await env.push_frame(f1)
    await env.wait_completions(2)
    assert env.mem.read_bytes(real, 90) == f1, (
        "frame 1 did not land at the posted buffer"
    )
    assert desc_status(env.mem, RING, 1) == DONE | 90
    env.check_written([(BUF + 1, 80), (real, 90)])
    assert len([r for r in env.model.log if r["kind"] == KIND_DESC]) >= 2, (
        "the line was not re-read after the doorbell"
    )
    assert not env.model.violations, env.model.violations
    env.stop()


@cocotb.test()
@cocotb.parametrize(bad_buffer=[False, True], stop=[False, True])
async def test_discard_interrupted(dut: Any, bad_buffer: bool, stop: bool) -> None:
    """Only a MAC abort of an accepted bad buffer owes a completion."""
    env = await _setup(dut, 15, promisc=0)
    env.post(0, BUF, 0 if bad_buffer else 128)
    await env.doorbell(1)
    frame = env.frame(64, STATION if bad_buffer else OTHER)
    push = cocotb.start_soon(env.push_frame(frame, gap=0.0))
    for _ in range(200):
        await FallingEdge(dut.i_clk)
        if env.beats_taken:
            break
    assert env.beats_taken == 1
    assert int(dut.o_head.value) == int(bad_buffer)
    env.abort_source = True
    dut.i_stop.value = int(stop)
    dut.i_abort.value = int(not stop)
    assert not await push
    assert env.beats_taken == 1
    if bad_buffer and not stop:
        await env.wait_completions(1, limit=200)
    # A stopped discard has no writes to drain. Check the first idle
    # edge because a held stop also suppresses any status write.
    await env.wait_idle(limit=1 if stop else 200)
    assert env.filtered == 0
    if bad_buffer and not stop:
        assert env.completions == [(0b110, 8)]
        assert desc_status(env.mem, RING, 0) == DONE | ERR | ABORT | 8
        env.check_written([(BUF, 0)])
    else:
        assert not env.completions
        assert desc_status(env.mem, RING, 0) == 0
        env.check_written([])
    assert not env.model.violations, env.model.violations
    env.stop()


@cocotb.test()
async def test_stop_while_flushing(dut: Any) -> None:
    """RESET after the last beat drains the accepted line and drops the held one."""
    env = await _setup(dut, 16)
    env.post(0, BUF, 2 * LINE)
    await env.doorbell(1)
    await env.wait_descriptor_fetched()
    env.model.cap = 1
    env.model.gap = 0.0
    env.model.hold = True
    frame = env.frame(2 * LINE)
    assert await env.push_frame(frame, gap=0.0)
    for _ in range(10):
        await FallingEdge(dut.i_clk)
        if int(dut.o_req_valid.value):
            break
    assert env.model.data_inflight == 1
    assert int(dut.o_req_valid.value) and int(dut.o_req_addr.value) == BUF + LINE
    dut.i_stop.value = 1
    for _ in range(4):
        await FallingEdge(dut.i_clk)
        assert not int(dut.o_req_valid.value)
        assert not int(dut.o_idle.value)
    env.model.hold = False
    for _ in range(200):
        await RisingEdge(dut.i_clk)
        assert not int(dut.o_idle.value)
        if int(dut.i_resp_valid.value):
            assert int(dut.i_resp_kind.value) == KIND_DATA
            break
    else:
        raise AssertionError("missing data write response")
    # The drain sees the cleared count on the edge after the response.
    # There is no descriptor status step on the way back to idle.
    await env.wait_idle(limit=2)
    assert not env.model.pending and not env.completions
    assert desc_status(env.mem, RING, 0) == 0
    assert [r["addr"] for r in env.model.log if r["write"]] == [BUF]
    assert env.mem.read_bytes(BUF, LINE) == frame[:LINE]
    assert not env.model.violations, env.model.violations
    env.stop()


@cocotb.test()
async def test_receive_length_saturates(dut: Any) -> None:
    """An oversized stream at the engine input must not wrap into a short frame."""
    env = await _setup(dut, 17)
    env.post(0, BUF, 8)
    await env.doorbell(1)
    # Drive the engine directly, beyond the integrated MAC's frame limit.
    frame = env.frame(0x10001)
    assert await env.push_frame(frame, gap=0.0)
    await env.wait_completions(1)
    await env.wait_idle()
    assert desc_status(env.mem, RING, 0) == DONE | TRUNC | 0xFFFF
    assert env.completions == [(1, 0xFFFF)]
    assert env.mem.read_bytes(BUF, 8) == frame[:8]
    env.check_written([(BUF, 8)])
    assert not env.model.violations, env.model.violations
    env.stop()


@cocotb.test()
async def test_abort_mid_frame(dut: Any) -> None:
    """A frame cut by a MAC-domain reset completes with DONE|ERR|ABORT; the next is clean."""
    env = await _setup(dut, 7)
    env.post(0, BUF + 7, 4096)
    env.post(1, BUF + 0x1000 + 7, 4096)
    await env.doorbell(2)
    f0 = env.frame(3000)
    push = cocotb.start_soon(env.push_frame(f0, gap=0.3))
    while env.beats_taken < 100:
        await FallingEdge(dut.i_clk)
    env.abort_source = True
    dut.i_abort.value = 1
    taken_at_abort = env.beats_taken
    assert await push is False
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    assert env.beats_taken <= taken_at_abort + 1
    await env.wait_completions(1)
    assert env.completions[0][0] & 0b110 == 0b110, f"flags {env.completions[0][0]:#b}"
    assert desc_status(env.mem, RING, 0) & (DONE | ERR | ABORT) == DONE | ERR | ABORT
    for _ in range(60):
        await FallingEdge(dut.i_clk)
    env.abort_source = False
    dut.i_abort.value = 0
    await FallingEdge(dut.i_clk)
    f1 = env.frame(120)
    assert await env.push_frame(f1)
    await env.wait_completions(2)
    assert desc_status(env.mem, RING, 1) == DONE | 120
    assert env.mem.read_bytes(BUF + 0x1000 + 7, 120) == f1
    assert env.completions[1] == (0, 120)
    assert int(dut.o_head.value) == 2
    assert not env.model.violations, env.model.violations
    env.stop()


@cocotb.test()
async def test_abort_after_last_beat_completes_cleanly(dut: Any) -> None:
    """A MAC-domain reset after the last beat is accepted preserves the frame.

    The frame completes clean and whole, since its writes need only the DMA port.
    """
    env = await _setup(dut, 10)
    env.post(0, BUF + 3, 4096)
    await env.doorbell(1)
    # 96 bytes from offset 3 span four lines: three writes are accepted (the
    # front-end's cap) and the fourth, the frame's last line, waits in the
    # packer's output register while the engine sits in its flush state; the
    # model withholds the responses until the abort has been applied.
    f = env.frame(96)
    await env.wait_descriptor_fetched()
    env.model.hold = True
    assert await env.push_frame(f, gap=0.0)
    for _ in range(6):
        await FallingEdge(dut.i_clk)
    dut.i_abort.value = 1
    for _ in range(30):
        await FallingEdge(dut.i_clk)
    env.model.hold = False
    await env.wait_completions(1)
    assert env.completions == [(0, 96)], env.completions
    assert desc_status(env.mem, RING, 0) == DONE | 96
    assert env.mem.read_bytes(BUF + 3, 96) == f, "the frame was cut by the abort"
    dut.i_abort.value = 0
    assert not env.model.violations, env.model.violations
    env.stop()


@cocotb.test()
async def test_abort_cycle_accepts_no_write(dut: Any) -> None:
    """A line the packer holds when the abort arrives is dropped, never written.

    Nothing of an abandoned frame reaches the front-end after the abort, even
    when the front-end becomes ready in the abort cycle.
    """
    env = await _setup(dut, 11)
    env.post(0, BUF, 4096)
    await env.doorbell(1)
    await env.wait_descriptor_fetched()
    env.model.gap = 1.0  # the front-end accepts nothing: the packer's output fills
    push = cocotb.start_soon(env.push_frame(env.frame(3000), gap=0.0))
    # The first line's write waits in the packer's output register; the
    # packer stalls the eighth beat, which would complete the second line.
    while env.beats_taken < 7:
        await FallingEdge(dut.i_clk)
    for _ in range(4):
        await FallingEdge(dut.i_clk)
    assert int(dut.o_req_valid.value) == 1, "a data write should be waiting"
    writes_before = len([r for r in env.model.log if r["kind"] == 0])
    # The abort and the front-end's readiness arrive in the same cycle.
    env.abort_source = True
    dut.i_abort.value = 1
    env.model.gap = 0.0
    assert await push is False
    for _ in range(40):
        await FallingEdge(dut.i_clk)
    assert len([r for r in env.model.log if r["kind"] == 0]) == writes_before, (
        "a write was accepted in the abort cycle"
    )
    await env.wait_completions(1)
    assert env.completions[0][0] & 0b110 == 0b110
    dut.i_abort.value = 0
    env.stop()


@cocotb.test()
async def test_withdrawn_status_write_completes_nothing(dut: Any) -> None:
    """The RESET drain cancels a withdrawn status without retry or error.

    It still frees the status-write slot, so the next frame's completion is
    reported.
    """
    env = await _setup(dut, 13, latency=(1, 4))
    env.post(0, BUF + 1, 2048)
    env.post(1, BUF + 0x1000 + 1, 2048)
    await env.doorbell(2)
    env.model.withdraw_status = True
    f0 = env.frame(64)
    assert await env.push_frame(f0, gap=0.0)
    for _ in range(2000):
        await FallingEdge(dut.i_clk)
        if any(r.get("withdrawn") for r in env.model.log):
            break
    else:
        raise AssertionError("no status write to withdraw")
    # The front end answers withdrawn requests while the drain is active.
    dut.i_stop.value = 1
    for _ in range(40):
        await FallingEdge(dut.i_clk)
        assert not int(dut.o_desc_err.value)
    assert int(dut.o_idle.value)
    assert desc_status(env.mem, RING, 0) == 0
    assert env.completions == [], (
        f"a withdrawn status write completed: {env.completions}"
    )
    env.model.withdraw_status = False
    dut.i_stop.value = 0
    f1 = env.frame(65)
    assert await env.push_frame(f1, gap=0.0)
    await env.wait_completions(1)
    assert env.completions == [(0, 65)]
    assert desc_status(env.mem, RING, 1) == DONE | 65
    assert not env.model.violations, env.model.violations
    env.stop()


@cocotb.test()
async def test_stop_drains_without_completion(dut: Any) -> None:
    """The RESET drain mid-frame reaches idle with every response in and no DONE written."""
    env = await _setup(dut, 8)
    env.post(0, BUF + 3, 4096)
    env.post(1, BUF + 0x1000, 4096)
    await env.doorbell(2)
    push = cocotb.start_soon(env.push_frame(env.frame(3000), gap=0.2))
    while env.beats_taken < 80:
        await FallingEdge(dut.i_clk)
    env.abort_source = True
    dut.i_stop.value = 1
    assert await push is False
    await env.wait_idle(limit=400)
    assert not env.model.pending
    assert env.completions == []
    assert desc_status(env.mem, RING, 0) == 0
    assert not env.model.violations, env.model.violations
    env.stop()


@cocotb.test()
async def test_disable_finishes_frame(dut: Any) -> None:
    """Clearing the enable mid-frame lets that frame complete and admits no other."""
    env = await _setup(dut, 9)
    env.post(0, BUF + 1, 4096)
    env.post(1, BUF + 0x1000 + 1, 4096)
    await env.doorbell(2)
    f0 = env.frame(1000)
    push = cocotb.start_soon(env.push_frame(f0, gap=0.2))
    while env.beats_taken < 40:
        await FallingEdge(dut.i_clk)
    dut.i_enable.value = 0
    assert await push
    await env.wait_completions(1)
    assert desc_status(env.mem, RING, 0) == DONE | 1000
    assert env.mem.read_bytes(BUF + 1, 1000) == f0
    await env.wait_idle()
    f1 = env.frame(100)
    push = cocotb.start_soon(env.push_frame(f1))
    for _ in range(200):
        await FallingEdge(dut.i_clk)
    assert env.beats_taken == 125, "a frame was admitted while disabled"
    dut.i_enable.value = 1
    assert await push
    await env.wait_completions(2)
    assert desc_status(env.mem, RING, 1) == DONE | 100
    assert not env.model.violations, env.model.violations
    env.stop()


@cocotb.test()
async def test_disable_in_the_admit_cycle_admits_nothing(dut: Any) -> None:
    """A disable in the cycle the engine moves to S_ADMIT cancels the admission.

    The frame stays in the FIFO and HEAD stays put. After re-enable that frame
    and the next land in descriptors 0 and 1, and HEAD counts both.
    """
    env = await _setup(dut, 14)
    env.post(0, BUF + 1, 2048)
    env.post(1, BUF + 0x1000 + 1, 2048)
    await env.doorbell(2)
    await env.wait_descriptor_fetched()
    f0, f1 = env.frame(100), env.frame(120)
    push = cocotb.start_soon(env.push_frame(f0, gap=0.0))
    # state_q becomes S_ADMIT (1) on a rising edge; clearing the enable at the
    # next falling edge makes the S_ADMIT cycle see it disabled.
    for _ in range(200):
        await FallingEdge(dut.i_clk)
        if int(dut.state_q.value) == 1:
            dut.i_enable.value = 0
            break
    else:
        raise AssertionError("the engine never reached S_ADMIT")
    for _ in range(100):
        await FallingEdge(dut.i_clk)
    assert env.beats_taken == 0, "a frame was admitted in the disable cycle"
    assert env.completions == [] and int(dut.o_head.value) == 0
    dut.i_enable.value = 1
    assert await push
    assert await env.push_frame(f1)
    await env.wait_completions(2)
    await env.wait_idle()
    assert desc_status(env.mem, RING, 0) == DONE | 100
    assert desc_status(env.mem, RING, 1) == DONE | 120
    assert env.mem.read_bytes(BUF + 1, 100) == f0
    assert env.mem.read_bytes(BUF + 0x1000 + 1, 120) == f1
    assert env.completions == [(0, 100), (0, 120)]
    assert int(dut.o_head.value) == 2
    env.check_written([(BUF + 1, 100), (BUF + 0x1000 + 1, 120)])
    assert not env.model.violations, env.model.violations
    env.stop()


CSUM_VALID = 1 << 20


def internet_sum(data: bytes) -> int:
    """Return the ones-complement sum of 16-bit big-endian words, an odd last byte high."""
    if len(data) % 2:
        data += bytes(1)
    total = sum(int.from_bytes(data[i : i + 2], "big") for i in range(0, len(data), 2))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return total


def memory_order(value: int) -> int:
    """Return the sum as a little-endian CPU reads the bytes the NIC wrote."""
    return int.from_bytes(value.to_bytes(2, "big"), "little")


async def _rx_csum_case(
    dut: Any,
    wide: bool,
    lengths: list[int],
    trunc_at: int | None = None,
    retry: bool = False,
) -> None:
    env = await _setup(dut, 7 + int(wide))
    dut.i_wide_mode.value = int(wide)
    dut.i_rx_csum_en.value = 1
    await FallingEdge(dut.i_clk)
    frames = []
    for i, length in enumerate(lengths):
        addr = BUF + i * 0x3000 + env.rng.randrange(64)
        buf_len = 40 if i == trunc_at else 9216
        env.post(i, addr, buf_len)
        frames.append((addr, env.frame(length) if length >= 6 else STATION[:length]))
    await env.doorbell(len(lengths))
    env.model.withdraw_status = retry
    for i, (_, f) in enumerate(frames):
        assert await env.push_frame(f)
        if retry and i == 0:
            # Outside the drain the same error response requires a retry.
            for _ in range(500):
                await FallingEdge(dut.i_clk)
                if int(dut.o_desc_err.value):
                    break
            else:
                raise AssertionError("status error never reported")
            assert not env.completions and not int(dut.o_idle.value)
            env.model.withdraw_status = False
    await env.wait_completions(len(lengths))
    await env.wait_idle()
    env.check_written(
        [(addr, 40 if i == trunc_at else len(f)) for i, (addr, f) in enumerate(frames)]
    )
    for i, (addr, f) in enumerate(frames):
        base = desc_addr(RING, i)
        if wide:
            status = env.mem.read_word32(base + 12)
            csum = env.mem.read_word32(base + 8) >> 16
            low = env.mem.read_word32(base + 8) & 0xFFFF
            assert low == (40 if i == trunc_at else 9216), (
                f"desc {i} buffer length lost"
            )
        else:
            status = env.mem.read_word32(base + 8)
            csum = env.mem.read_word32(base + 12) & 0xFFFF
        want_valid = len(f) >= 14 and i != trunc_at
        assert bool(status & CSUM_VALID) == want_valid, (
            f"desc {i} len {len(f)} status {status:#x}"
        )
        assert status & 0xFFFF == len(f)
        assert status & DONE
        if want_valid:
            assert csum == memory_order(internet_sum(f[14:])), (
                f"desc {i} len {len(f)}: csum {csum:#06x} want "
                f"{memory_order(internet_sum(f[14:])):#06x}"
            )
    assert not env.model.violations, env.model.violations
    env.stop()


@cocotb.test()
@cocotb.parametrize(wide=[False, True])
async def test_rx_checksum_status_retry(dut: Any, wide: bool) -> None:
    """Retry both words together and preserve the checksum in either layout."""
    await _rx_csum_case(dut, wide, [61, 100], retry=True)


@cocotb.test()
async def test_rx_checksum_legacy_layout(dut: Any) -> None:
    """The frame sum from byte 14 lands in word 3 with the status in one write."""
    await _rx_csum_case(dut, False, [60, 14, 15, 17, 22, 23, 61])


@cocotb.test()
async def test_rx_checksum_extended_layout(dut: Any) -> None:
    """In the extended layout the sum rides in word 2 [31:16] beside the buffer length."""
    await _rx_csum_case(dut, True, [60, 14, 15, 22, 61, 64])


@cocotb.test()
async def test_rx_checksum_sizes_and_short_frames(dut: Any) -> None:
    """Short frames carry no valid sum; long odd and even frames match the reference."""
    await _rx_csum_case(dut, False, [6, 13, 14, 1500, 1518, 9000, 8999])


@cocotb.test()
async def test_rx_checksum_truncated_frame_has_no_sum(dut: Any) -> None:
    """A truncated frame reports TRUNC and no checksum."""
    await _rx_csum_case(dut, False, [100, 100, 100], trunc_at=1)


@cocotb.test()
async def test_rx_rate_against_memory_latency(dut: Any) -> None:
    """Measure verified payload bytes per cycle against a fixed write latency.

    Beats arrive every cycle and an unconstrained memory model answers each write after
    the same latency, so the rate shown is the engine's own. The 64-bit datapath tops out
    at 8 bytes per cycle (6.4 Gb/s at 100 MHz).
    """
    rates = {}
    frames = 6
    for latency in (8, 24, 48, 96):
        env = await _setup(dut, 60 + latency, latency=(latency, latency))
        env.model.gap = 0.0
        env.model.cap = 6  # the DMA front-end admits at most SIDE_CAP (6) per engine
        payloads = [env.frame(1514) for _ in range(frames)]
        for i in range(frames):
            env.post(i, BUF + i * 0x3000, 9216)
        await env.doorbell(frames)
        start = cocotb.utils.get_sim_time("ns")
        for p in payloads:
            assert await env.push_frame(p, gap=0.0)
        await env.wait_completions(frames, limit=200000)
        elapsed = (cocotb.utils.get_sim_time("ns") - start) / 10.0
        await env.wait_idle(limit=20000)
        assert env.completions == [(0, len(p)) for p in payloads]
        assert not env.model.violations, env.model.violations
        ranges = [(BUF + i * 0x3000, len(p)) for i, p in enumerate(payloads)]
        env.check_written(ranges)
        for i, (addr, length) in enumerate(ranges):
            assert desc_status(env.mem, RING, i) == DONE | length
            assert env.mem.read_bytes(addr, length) == payloads[i], (latency, i)
        rates[latency] = sum(n for _, n in env.completions) / elapsed
        env.stop()
        dut.i_rst.value = 1
        for _ in range(4):
            await RisingEdge(dut.i_clk)
    dut._log.info(
        "RX engine bytes/cycle by write latency: "
        + ", ".join(
            f"{lat} cycles -> {r:.2f} B/cycle ({r * 0.8:.2f} Gb/s at 100 MHz)"
            for lat, r in rates.items()
        )
    )


@cocotb.test()
@cocotb.parametrize(wide=[False, True])
async def rx_page_boundaries(dut: Any, wide: bool) -> None:
    """Check short buffers at the end of a page and repost slots on DONE."""
    bins = page_bins("rx", wide)
    env = await _setup(dut, bins.seed, latency=(3, 9), status_latency=(24, 24))
    await page_edges(dut, env, RING, BUF + 4096, True, wide, bins)
