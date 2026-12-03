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

"""Check the stream requester against the production coherent home."""

from typing import Any

import cocotb

from cocotb_tests.cache.test_coherence_endpoints import pack
from cocotb_tests.cache.test_coherence_home import FILL_TID_BASE, Home, unpack

from config import RVY

# RVY capability tags at the end of the D, R, W and G payloads.
CTAG_BITS = 2 if RVY else 0

# The harness's data identities (PREFETCH_INFLIGHT) and the instruction
# table's identity after them.
DATA_IDS = 3
IF_ID = 3
READ_ONCE_IF = 5
DMA_READ = 7
DMA_WRITE = 8


class HomeSignals:
    """Present the harness interface and the home's observation signals."""

    def __init__(self, dut: Any) -> None:
        """Bind both scopes without copying signal values."""
        self.top = dut

    def __getattr__(self, name: str) -> Any:
        """Resolve interface names before home internals."""
        signal = getattr(self.top, name, None)
        return signal if signal is not None else getattr(self.top.home, name)

    def __iter__(self) -> Any:
        """Iterate the top inputs for reset."""
        return iter(self.top)


class PrefetchHome(Home):
    """Observe identities while the home services independent transport peers."""

    def __init__(self, dut: Any) -> None:
        """Track prefetch protocol lifetimes and the fills they start."""
        super().__init__(HomeSignals(dut))
        self.fills = len(dut.home.fill_live_q)
        self.pf: list[tuple[int, str, tuple[int, ...]]] = []
        self.live: dict[int, tuple[int, str]] = {}
        self.tids: dict[int, int] = {}
        self.returned: dict[int, int] = {}
        self.installed: dict[int, int] = {}
        self.max_live = 0
        self.max_fills = 0
        self.drops = 0
        self.dirty_prefetch_recalls: list[int] = []
        # The home's registered refill events: cache_instance_perf_events_t
        # leads with fill, then fill_prefetch.
        self.perf_width = len(dut.o_perf_events)
        self.refills = {"fill": 0, "fill_prefetch": 0}

    def get(self, name: str) -> int:
        """Expose home internals used by the shared memory responder."""
        signal = getattr(self.dut, name, None)
        if signal is None:
            signal = getattr(self.dut.home, name)
        return int(signal.value)

    def fill_address(self, slot: int) -> int:
        """Read a fill slot's line address."""
        return (self.get("fill_addr_q") >> (slot * self.p)) & ((1 << self.p) - 1)

    def lines(self, kind: str) -> list[int]:
        """Prefetched line addresses in the order of one protocol step."""
        return [f[2] if kind in "DCU" else f[3] for _, k, f in self.pf if k == kind]

    async def set(self, **values: int) -> None:
        """Sample protocol transfers immediately before each rising edge."""
        if values.get("i_clk") == 1 and not self.get("i_rst"):
            perf = self.get("o_perf_events")
            self.refills["fill"] += (perf >> (self.perf_width - 1)) & 1
            self.refills["fill_prefetch"] += (perf >> (self.perf_width - 2)) & 1
            engines = len(self.dut.engine_idle)
            if self.get("array_updated"):
                slot = self.get("array_updated_token") - engines
                if (
                    0 <= slot < self.fills
                    and int(self.dut.home.fill_phase_q[slot].value) == 7
                ):
                    self.installed[self.fill_address(slot)] = self.cycle
            if self.get("i_r_valid") and self.get("o_r_ready"):
                reply = unpack(
                    self.get("i_r"),
                    (2, 6, 1, 1, self.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS),
                )
                slot = reply[1] - FILL_TID_BASE
                if (
                    0 <= slot < self.fills
                    and reply[7]
                    and (self.get("fill_prefetch_q") >> slot) & 1
                ):
                    self.dirty_prefetch_recalls.append(reply[4])
            if self.get("i_mem_resp_valid"):
                rid = self.get("i_mem_resp_id")
                if rid < self.fills:
                    self.returned[self.fill_address(rid)] = self.cycle
            generate = getattr(self.dut.top, "gen_prefetch", None)
            if generate is not None:
                self.drops += int(generate.agent.data_drop.value) + int(
                    generate.agent.if_drop.value
                )
            if self.get("pf_d_valid") and self.get("d_ready") & 2:
                fields = unpack(
                    self.get("pf_d"), (4, 9, self.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS)
                )
                op, q, address = fields[:3]
                assert op == 9 and q >> 5 == 15
                assert address % self.line == 0 and fields[7] == 0
                assert q not in self.live, "identity reused before U"
                assert all(a != address for a, _ in self.live.values()), (
                    "two live identities hold one line"
                )
                self.live[q] = (address, "D")
                self.pf.append((self.cycle, "D", (q, 0, address)))
            if self.get("home_g_valid"):
                fields = unpack(
                    self.get("home_g"), (3, 9, 6, self.p, 256, 1, CTAG_BITS)
                )
                if fields[1] >> 5 == 15:
                    q, address = fields[1], fields[3]
                    assert self.live[q] == (address, "D")
                    assert fields[0] == 4 and fields[4] == 0
                    # The home takes a source-3 G when it presents it.
                    assert self.get("home_g_ready")
                    assert (
                        fields[2] in range(20, 24)
                        and fields[2] not in self.tids.values()
                    )
                    self.tids[q] = fields[2]
                    self.live[q] = (address, "G")
                    self.pf.append((self.cycle, "G", fields))
            if self.get("pf_c_valid") and self.get("c_ready") & 2:
                fields = unpack(self.get("pf_c"), (9, 6, self.p, 2, 1))
                q, _, address, status, write = fields
                assert self.live[q] == (address, "G") and fields[1] == self.tids[q]
                assert status in (0, 2) and write == 0
                grant = next(
                    f for _, k, f in reversed(self.pf) if k == "G" and f[1] == q
                )
                assert status == (2 if grant[5] else 0)
                self.live[q] = (address, "C")
                self.pf.append((self.cycle, "C", fields))
            if self.get("home_u_valid") and self.get("home_u_ready"):
                fields = unpack(self.get("home_u"), (9, 6, self.p))
                if fields[0] >> 5 == 15:
                    assert self.live.pop(fields[0]) == (fields[2], "C")
                    assert self.tids.pop(fields[0]) == fields[1]
                    self.pf.append((self.cycle, "U", fields))
            self.max_live = max(self.max_live, len(self.live))
            self.max_fills = max(self.max_fills, self.get("fill_live_q").bit_count())
        await super().set(**values)

    async def prime(self, base: int, delay: int = 200) -> None:
        """Make two lines resident, then train on them as a stream."""
        for address in (base, base + self.line):
            assert await self.read(address) == self.expected(address)
        self.read_delay = delay
        await self.set(i_train_enable=1)
        for address in (base, base + self.line):
            assert await self.read(address) == self.expected(address)
        await self.set(i_train_enable=0)

    async def vector_read(self, address: int, slot: int) -> None:
        """Check the hart line client's data, including dirty private bytes."""
        grant = await self.start(DMA_READ, address, slot=slot, source=0)
        assert grant[3:6] == (address, self.value(address), 0)
        await self.finish(grant)

    async def until(self, condition: Any, limit: int = 4000) -> None:
        """Bound waits on tracked transactions and resource occupancy."""
        for _ in range(limit):
            if condition():
                return
            await self.tick()
        raise AssertionError(f"condition timed out at {self.cycle}: {self.live}")

    async def drain(self, count: int = 8) -> None:
        """Finish the prediction window's releases and every fill."""
        await self.until(lambda: len(self.lines("U")) >= count)
        await self.until(lambda: not self.live)
        await self.until(lambda: self.get("fill_live_q") == 0)
        assert not self.get("o_fatal")


@cocotb.test()
async def vector_read_stream(dut: Any) -> None:
    """Train from each VMU identity, count sectors once and stop at the page end."""
    for slot in range(2, 8):
        b = PrefetchHome(dut)
        await b.reset()
        end = 0x80001000
        base = end - 5 * b.line
        await b.set(i_train_enable=1)
        await b.vector_read(base, slot)
        # The upper sector (a repeat at 32 B) cannot confirm a stream.
        await b.vector_read(base + b.line - 32, slot)
        await b.tick(20)
        assert not b.pf
        await b.vector_read(base + 2 * b.line - 32, slot)
        await b.drain(3)
        await b.tick(20)
        predicted = list(range(base + 2 * b.line, end, b.line))
        assert b.lines("D") == predicted
        assert all(((f[0] >> 1) & 15) < DATA_IDS for _, k, f in b.pf if k == "D")
        for address in predicted:
            await b.vector_read(address, slot)
            assert b.reads_of(address) == 1
        await b.tick(20)
        assert b.lines("D") == predicted


@cocotb.test()
async def vector_sampling_restarts_on_refill(dut: Any) -> None:
    """Confirm a stream on the eighth hit and require a refill for the ninth."""
    for repeats in (7, 8):
        b = PrefetchHome(dut)
        await b.reset()
        base = 0x80001000 - 11 * b.line
        for address in (base, base + b.line):
            assert await b.read(address) == b.expected(address)
        await b.set(i_train_enable=1)
        for _ in range(repeats):
            await b.vector_read(base, 2)
        await b.vector_read(base + b.line, 3)
        if repeats == 8:
            await b.tick(40)
            assert not b.pf
            # A cold demand reopens sampling without losing the first line.
            cold = base + 4096
            assert await b.read(cold) == b.expected(cold)
            await b.vector_read(base + b.line, 3)
        await b.drain(8)
        assert b.lines("D") == [base + i * b.line for i in range(2, 10)]
        # Prefetch refills alone reopen sampling after the eighth hit.
        # Consuming a prefetched line should advance the window by one.
        demands = b.refills["fill"]
        await b.vector_read(base + 2 * b.line, 4)
        await b.drain(9)
        assert b.refills["fill"] == demands
        assert b.lines("D")[-1] == base + 10 * b.line


@cocotb.test()
async def vector_fill_window(dut: Any) -> None:
    """Use six fills behind three identities, then fill both demand slots."""
    b = PrefetchHome(dut)
    await b.reset()
    base = 0x80020000
    for address in (base, base + b.line):
        assert await b.read(address) == b.expected(address)
    b.read_delay = 400
    await b.set(i_train_enable=1)
    for slot in (2, 3):
        await b.vector_read(base + (slot - 2) * b.line, slot)
    await b.set(i_train_enable=0)
    await b.until(lambda: b.refills["fill_prefetch"] == 6)
    await b.tick(40)
    assert b.max_live <= DATA_IDS
    assert b.lines("D") == [base + i * b.line for i in range(2, 8)]
    assert b.get("fill_live_q").bit_count() == 6
    # Two different sets, neither in the prediction window.
    demands = {base + i * b.line for i in (10, 11)}
    for i, address in enumerate(sorted(demands)):
        await b.submit(0, address, slot=i)
    await b.until(lambda: b.get("fill_live_q").bit_count() == 8)
    live = b.get("fill_prefetch_q")
    assert live.bit_count() == 6
    assert {b.fill_address(i) for i in range(8) if not (live >> i) & 1} == demands
    for _ in range(2):
        grant = await b.take_grant()
        demands.remove(grant[3])
        assert grant[4:6] == (b.expected(grant[3]), 0)
        await b.complete(grant)
    await b.drain()
    assert b.lines("D") == [base + i * b.line for i in range(2, 10)]


@cocotb.test()
async def vector_page_run(dut: Any) -> None:
    """Require two demand hand-offs, bound a bad guess and stop at DDR end."""
    b = PrefetchHome(dut)
    await b.reset()
    await b.set(i_train_enable=1)
    limit = 0xC0000000
    # The first page contributes only its last two lines. Continue through
    # three complete pages, including the final page of cached memory.
    start = limit - 3 * 4096 - 2 * b.line
    for index, address in enumerate(range(start, limit, b.line)):
        await b.vector_read(address, 2 + index % 6)
        if (address + b.line) % 4096 == 0:
            await b.tick(150)
            boundary = address + b.line
            past = [a for a in b.lines("D") if a >= boundary]
            expected = 8 if boundary == limit - 4096 else 0
            assert past == [boundary + n * b.line for n in range(expected)], (
                hex(boundary),
                [hex(a) for a in past],
            )
    assert all(start <= a < limit for a in b.lines("D"))
    assert all(start <= a < limit for _, write, a, *_ in b.transactions if not write)


@cocotb.test()
async def vector_outside_cached_range(dut: Any) -> None:
    """Even a synthetic line-client request outside cached DDR cannot train."""
    b = PrefetchHome(dut)
    await b.reset()
    await b.set(i_train_enable=1)
    for base in (0x7FFFF000, 0xC0000000, 0xFFFFF000):
        for i in range(3):
            await b.vector_read(base + i * b.line, 2 + i)
    await b.tick(40)
    assert not b.pf


@cocotb.test()
async def vector_training_exclusions(dut: Any) -> None:
    """Exclude misaligned reads, vector writes and external DMA with VMU-like IDs."""
    b = PrefetchHome(dut)
    await b.reset()
    await b.set(i_train_enable=1)
    # The external DMA driver maps slots 9 and 14 to IDs 2 and 7.
    for page, (source, opcode, slots) in enumerate(
        (
            (0, DMA_READ, (0, 0)),
            (0, DMA_READ, (1, 1)),
            (0, DMA_WRITE, (2, 7)),
            (2, DMA_READ, (9, 14)),
        )
    ):
        for i, slot in enumerate(slots):
            address = 0x80000000 + page * 4096 + i * b.line
            write = opcode == DMA_WRITE
            grant = await b.start(
                opcode, address, 0xA5, int(write), slot=slot, source=source
            )
            assert not grant[5]
            await b.finish(grant, written=write)
    await b.until(lambda: not b.get("dma_pause"))
    await b.tick(40)
    assert not b.pf


@cocotb.test()
async def vector_and_scalar_streams_during_dma(dut: Any) -> None:
    """Preserve dirty bytes and scalar predictions while a DMA write holds admission."""
    b = PrefetchHome(dut)
    await b.reset()
    vector = 0x80001000 - 4 * b.line
    scalar = vector + 4096
    target = vector + 2 * b.line
    # A vector read must still snapshot the dirty L1D sector on an L2 hit.
    grant = await b.start(1, vector)
    await b.finish(grant, written=True)
    b.set_modified(vector, 0xCAFEBABE)
    await b.submit(DMA_WRITE, target, 0x1234, 0x3)
    write = await b.take_grant()
    assert write[3] == target and not write[5]
    await b.set(i_train_enable=1)
    for i in range(2):
        await b.vector_read(vector + i * b.line, 2 + i)
        address = scalar + i * b.line
        assert await b.read(address) == b.expected(address)
    # The write is visible at G. A younger vector read can observe its
    # masked bytes while DMA still holds back new prefetches until after U.
    await b.submit(DMA_READ, target, slot=7, source=0)
    read = await b.take_grant()
    assert read[3:6] == (target, b.value(target), 0)
    assert read[4] & 0xFFFF == 0x1234
    await b.tick(20)
    assert b.get("dma_pause") and not b.pf
    await b.complete(write, written=True)
    await b.complete(read)
    await b.drain(4)
    assert sorted(b.lines("D")) == [
        base + i * b.line for base in (vector, scalar) for i in (2, 3)
    ]
    assert b.reads_of(target) == 1


@cocotb.test()
async def identities_and_held_completion(dut: Any) -> None:
    """Hold data identities at C and U without reuse, then check their fills."""
    b = PrefetchHome(dut)
    await b.reset()
    base = 0x80000000
    await b.set(i_hold_pf_c=1, i_hold_pf_u=1)
    await b.prime(base)
    await b.until(
        lambda: (
            len(b.live) == DATA_IDS
            and all(phase == "G" for _, phase in b.live.values())
        )
    )
    assert {(q >> 1) & 15 for q in b.live} == set(range(DATA_IDS))
    await b.tick(250)
    assert len(b.live) == DATA_IDS
    assert all(phase == "G" for _, phase in b.live.values())
    await b.set(i_hold_pf_c=0)
    await b.until(lambda: all(phase == "C" for _, phase in b.live.values()))
    await b.tick(20)
    assert len(b.live) == DATA_IDS
    await b.set(i_hold_pf_u=0)
    await b.drain()
    predicted = [base + index * b.line for index in range(2, 10)]
    assert b.lines("D") == predicted
    assert b.max_live == DATA_IDS
    # The home grants each Prefetch at its lookup, before the fill's memory
    # response, so the fill goes on whether or not its identity is live.
    # Every fill installs after that response, and later demands read the
    # line without memory traffic.
    grants = {f[3]: cycle for cycle, k, f in b.pf if k == "G"}
    for address in predicted:
        assert grants[address] < b.returned[address]
        assert b.installed[address] >= b.returned[address]
        assert b.reads_of(address) == 1
        assert await b.read(address) == b.expected(address)
        assert b.reads_of(address) == 1


@cocotb.test()
async def errors_reset_and_fatal_stop(dut: Any) -> None:
    """Install nothing for a failed fill; reset and stop with prefetches held."""
    b = PrefetchHome(dut)
    await b.reset()
    base = 0x80002000
    failed = base + 2 * b.line
    b.errors.add(failed)
    await b.prime(base, 70)
    await b.drain()
    # The home answers the prefetch at its lookup; the fill's error frees the
    # fill without an install, and the identity completes with Consumed.
    assert all(f[3] == 0 for _, k, f in b.pf if k == "C")
    prefetched = set(b.lines("D"))
    assert failed in prefetched and failed in b.returned
    assert failed not in b.installed and set(b.installed) & prefetched
    for hold in ("i_hold_pf_c", "i_hold_pf_u"):
        b = PrefetchHome(dut)
        await b.reset()
        await b.set(**{hold: 1})
        await b.prime(base, 50)
        await b.until(lambda: len(b.live) == DATA_IDS)
        await b.tick(100)
        await b.set(i_fatal_stop=1)
        accepted = len(b.lines("D"))
        await b.set(i_train_enable=1)
        await b.tick(20)
        assert len(b.lines("D")) == accepted
        b = PrefetchHome(dut)
        await b.reset()
        await b.tick(100)
        assert not b.live and not b.pf and b.get("fill_live_q") == 0
        assert await b.read(base) == b.expected(base)


@cocotb.test()
async def demands_join_prefetch_fills(dut: Any) -> None:
    """Join a demand to a pending prefetch fill beside an unrelated demand."""
    b = PrefetchHome(dut)
    await b.reset()
    base = 0x80004000
    await b.prime(base, 150)
    await b.until(lambda: b.get("fill_live_q").bit_count() >= DATA_IDS)
    joined = base + 2 * b.line
    addresses = (joined, base + 0x1000)
    start = b.cycle
    for slot, address in enumerate(addresses):
        await b.submit(0, address, slot=slot)
    expected = {slot << 1: addr for slot, addr in enumerate(addresses)}
    for _ in addresses:
        grant = await b.take_grant()
        requested = expected.pop(grant[1])
        assert grant[3] == requested and not grant[5]
        assert grant[4] == b.expected(requested)
        await b.complete(grant)
    assert not expected
    await b.drain()
    assert b.reads_of(joined) == 1
    dut._log.info(
        "PREFETCH demand_pair_cycles=%d max_fills=%d", b.cycle - start, b.max_fills
    )


@cocotb.test()
async def dirty_victim_put_and_streaming_dma(dut: Any) -> None:
    """Prefetch recalls keep PutM bytes and marked DMA uses only way zero."""
    b = PrefetchHome(dut)
    await b.reset()
    base = 0x80008000
    # Four sets contain dirty private sectors before the stream replaces ways.
    for index in range(16):
        address = base + index * b.line
        grant = await b.start(1, address)
        assert not grant[5]
        await b.finish(grant, written=True)
        b.set_modified(address, (index + 1) * 0x0101010101010101)
    await b.prime(base + 0x1000, 80)
    await b.until(lambda: len(b.live) == DATA_IDS)
    put_address = base + 15 * b.line
    put_data = b.private.pop(put_address)[1]
    b.frozen[0] = (put_address, put_data)
    await b.set(
        i_w_valid=1,
        i_w=pack(
            (1, 0),
            (1, 0),
            (1, 0),
            (b.p, put_address),
            (256, put_data),
            (1, 0),
            (CTAG_BITS, 0),
        ),
    )
    for index in range(4):
        address = base + 0x2000 + index * 4 * b.line
        before = len(b.allocations)
        assert await b.read(address, 7, non_alloc=1) == b.expected(address)
        assert (address, 0) in b.allocations[before:]
        value = (index + 9) * 0x0101010101010101
        grant = await b.start(8, address, value, 0xFF, non_alloc=1)
        assert not grant[5]
        await b.finish(grant, written=True)
        assert (await b.read(address, 7)) & ((1 << 64) - 1) == value
    await b.drain()
    await b.until(lambda: not b.frozen and not b.responses)
    assert any(w for _, w, _ in b.transactions)
    assert b.dirty_prefetch_recalls and b.acks
    assert await b.read(put_address, 7) == put_data
    for index in range(15):
        address = base + index * b.line
        assert (await b.read(address, 7)) & ((1 << 64) - 1) == (
            index + 1
        ) * 0x0101010101010101


@cocotb.test()
async def put_passes_live_prefetches_of_its_line(dut: Any) -> None:
    """Accept a waiting PutM while prefetches of its line stay live."""
    b = PrefetchHome(dut)
    await b.reset()
    base = 0x80018000
    for address in (base, base + b.line):
        assert await b.read(address) == b.expected(address)
    # The hart holds the next three lines Modified.
    targets = [base + index * b.line for index in range(2, 2 + DATA_IDS)]
    for index, address in enumerate(targets):
        grant = await b.start(1, address, slot=index)
        await b.finish(grant, written=True)
        b.set_modified(address, (index + 1) * 0x1111)
    # Each prefetch of them hits and waits at C, keeping its identity live.
    await b.set(i_hold_pf_c=1, i_train_enable=1)
    for address in (base, base + b.line):
        assert await b.read(address) == b.expected(address)
    await b.set(i_train_enable=0)
    await b.until(
        lambda: (
            sorted(a for a, _ in b.live.values()) == targets
            and all(phase == "G" for _, phase in b.live.values())
        )
    )
    for slot, address in enumerate(targets[:2]):
        data = b.private.pop(address)[1]
        b.frozen[slot] = (address, data)
        await b.set(
            i_w_valid=1,
            i_w=pack(
                (1, 0),
                (1, slot),
                (1, 0),
                (b.p, address),
                (256, data),
                (1, 0),
                (CTAG_BITS, 0),
            ),
        )
        await b.until(lambda: slot in b.accepted_puts or slot not in b.frozen, 200)
        await b.until(lambda: slot not in b.frozen, 200)
    assert sorted(a for a, _ in b.live.values()) == targets
    await b.set(i_hold_pf_c=0)
    await b.until(lambda: not b.live)
    for index, address in enumerate(targets[:2]):
        assert (await b.read(address, 7)) & 0xFFFF == (index + 1) * 0x1111


@cocotb.test()
async def dma_response_before_delayed_completion(dut: Any) -> None:
    """Read responses allow admission during held DMA C/U; writes wait for U."""
    for write in (False, True):
        for hold in ("C", "U"):
            b = PrefetchHome(dut)
            await b.reset()
            base = 0x80010000
            address = base + 0x1000
            for resident in (address, base, base + b.line):
                assert await b.read(resident) == b.expected(resident)
            b.read_delay = 100
            await b.submit(8 if write else 7, address, 0x1234, 0xFF, non_alloc=1)
            grant = await b.take_grant()
            assert grant[3] == address and not grant[5]
            assert not b.get("dma_response_q")
            await b.tick()
            assert b.get("dma_response_q") == int(not write)
            await b.tick()
            assert not b.get("dma_response_q")
            assert b.get("dma_pause")
            if hold == "U":
                await b.set(
                    i_c_valid=1,
                    i_c=pack(
                        (9, grant[1]),
                        (6, grant[2]),
                        (b.p, address),
                        (2, 0),
                        (1, int(write)),
                    ),
                )
                await b.wait("o_c_ready")
                await b.tick()
                await b.set(i_c_valid=0)
                await b.wait("o_u_valid")
            training_grants = []
            await b.set(i_train_enable=1)
            for slot in range(2):
                await b.submit(0, base + slot * b.line, slot=slot)
                training_grants.append(await b.take_grant())
            await b.set(i_train_enable=0)
            await b.tick(20)
            accepted = len(b.lines("D"))
            if write:
                assert b.get("dma_pause")
                assert accepted == 0
                await b.tick(150)
                assert b.get("dma_pause")
                assert len(b.lines("D")) == accepted
            else:
                assert not b.get("dma_pause")
                await b.until(lambda: bool(b.lines("D")))
                assert not b.get("dma_pause")
            if hold == "C":
                assert not b.get("o_u_valid")
                await b.complete(grant, written=write)
            else:
                assert b.get("o_u_valid")
                assert unpack(b.get("o_u"), (9, 6, b.p)) == (
                    grant[1],
                    grant[2],
                    address,
                )
                await b.set(i_u_ready=1)
                await b.tick()
                await b.set(i_u_ready=0)
            assert b.get("dma_response_q") == int(write)
            for training_grant in training_grants:
                await b.complete(training_grant)
            await b.until(lambda: not b.get("dma_pause"))
            await b.drain()


@cocotb.test()
async def held_prediction_survives_writeback_pressure(dut: Any) -> None:
    """Keep a loaded request through throttling and defer the next until B."""
    for opcode, table in ((0, "pf"), (READ_ONCE_IF, "if")):
        b = PrefetchHome(dut)
        await b.reset()
        b.write_delay = 50000
        dirty = [0x80000000 + i * b.conflict_stride for i in range(7)]
        for address in dirty[:6]:
            await b.finish(await b.start(DMA_WRITE, address, 0x1234, 0xF))
        assert set(b.mem.live) == {16, 17} and b.get("home_room")

        # The last four lines of a page map to sets 3, 2, 1, 0. Keep DMA
        # paused at C so the first prediction loads but cannot enter D.
        start = 0x80011000 - 4 * b.line
        stream = [start + i * b.line for i in range(4)]
        assert [b.set_index(addr) for addr in stream] == [3, 2, 1, 0]
        await b.submit(DMA_WRITE, 0x80020000 + b.line, 0x5678, 0xF)
        grant = await b.take_grant()
        await b.set(i_train_enable=1)
        for address in stream[:2]:
            assert await b.read(address, opcode) == b.expected(address)
        await b.set(i_train_enable=0)
        agent = dut.gen_prefetch.agent
        valid = getattr(agent, f"{table}_req_valid")
        addr = getattr(agent, f"{table}_req_addr")
        await b.until(lambda: int(valid.value))
        assert int(addr.value) == stream[2] and b.get("dma_pause")

        # Another demand takes the third WB while the offer is held.
        assert await b.read(dirty[6]) == b.expected(dirty[6])
        assert b.get("wb_sent_q") == 7 and not b.get("home_room")
        assert int(valid.value) and int(addr.value) == stream[2] and not b.pf
        await b.complete(grant, written=True)
        await b.drain(1)
        await b.tick(30)
        assert b.lines("D") == [stream[2]] and b.reads_of(stream[2]) == 1
        assert not int(valid.value) and not b.get("home_room")

        # Free one slot. The previously suppressed line must still issue.
        assert [r[1] for r in b.responses] == [16, 17, 18]
        b.responses[-1] = (b.cycle, *b.responses[-1][1:])
        await b.tick(2)
        assert b.get("home_room")
        await b.drain(2)
        assert b.lines("D") == stream[2:] and b.reads_of(stream[3]) == 1
        assert b.lines("U") == b.lines("D")
        b.responses = [(b.cycle, *r[1:]) for r in reversed(b.responses)]
        await b.until(lambda: not b.mem.live)


@cocotb.test()
async def full_completion_queue_progress(dut: Any) -> None:
    """Drain full hart and DMA slots, results and PutM with prefetches held."""
    b = PrefetchHome(dut)
    await b.reset()
    base = 0x8000C000
    for index in range(16):
        address = base + index * b.line
        dirty = index % 4 < 2
        grant = await b.start(int(dirty), address)
        await b.finish(grant, written=dirty)
        if dirty:
            b.set_modified(address, (index + 1) * 0x0101010101010101)
    stream = base + 0x1000
    for address in (stream, stream + b.line):
        assert await b.read(address) == b.expected(address)
    await b.until(lambda: not b.responses and b.get("wb_valid_q") == 0)
    b.read_delay = 10000
    b.write_delay = 10000
    # Prefetch identities wait at C, so their completion slots stay live.
    await b.set(i_hold_pf_c=1, i_train_enable=1)
    for address in (stream, stream + b.line):
        assert await b.read(address) == b.expected(address)
    await b.set(i_train_enable=0)
    # D only admits the prefetch. Wait for all three lookup decisions at G
    # so none can evict a line we are about to count on for a hit.
    await b.until(lambda: len(b.lines("G")) == DATA_IDS)
    requests = (
        [(0, s) for s in range(8)]
        + [(5, 0), (5, 1), (6, 0), (6, 1)]
        + [(7, s) for s in range(8)]
    )
    # Keep the last allocation in each hashed set and way.
    ways = {(b.set_index(address), way): address for address, way in b.allocations}
    resident = sorted(
        address
        for address in ways.values()
        if address in b.returned and b.private.get(address, (0, 0))[0] != 3
    )[:8]
    assert len(resident) == 8
    addresses = resident + [
        base + 0x4000 + index * b.line for index in range(len(requests) - len(resident))
    ]
    expected = {}
    for (op, slot), address in zip(requests, addresses, strict=True):
        q, _ = b.demand(op, address, slot=slot)
        expected[q] = address
        await b.submit(op, address, slot=slot)
    await b.until(
        lambda: int(dut.home.completions.result_valid_q.value).bit_count() == 8
    )
    await b.set(i_wa_ready=0)
    puts = []
    private_addresses = [a for a, (state, _) in b.private.items() if state == 3]
    assert len(private_addresses) >= 2
    for slot, address in enumerate(private_addresses[:2]):
        data = b.private.pop(address)[1]
        puts.append((address, data))
        b.frozen[slot] = (address, data)
        await b.set(
            i_w_valid=1,
            i_w=pack(
                (1, 0),
                (1, slot),
                (1, 0),
                (b.p, address),
                (256, data),
                (1, 0),
                (CTAG_BITS, 0),
            ),
        )
        await b.wait("o_w_ready")
        await b.tick()
    await b.until(lambda: b.get("put_busy_q").bit_count() == 2)
    live = int(dut.home.completions.live.value).bit_count()
    assert live == len(requests) + DATA_IDS
    assert int(dut.home.completions.result_valid_q.value).bit_count() == 8
    assert b.get("put_busy_q").bit_count() == 2
    dut._log.info(
        "PREFETCH full queues: completions=%d results=8 fills=%d writebacks=%d puts=2",
        live,
        b.get("fill_live_q").bit_count(),
        b.get("wb_valid_q").bit_count(),
    )
    b.responses = [(b.cycle + 20, *response[1:]) for response in b.responses]
    b.read_delay = 20
    b.write_delay = 40
    await b.set(i_hold_pf_c=0, i_wa_ready=1)
    for _ in requests:
        grant = await b.take_grant()
        address = expected.pop(grant[1])
        assert grant[3] == address and not grant[5]
        assert grant[4] == b.expected(address)
        await b.complete(grant)
    await b.drain()
    await b.until(lambda: not b.frozen and not b.responses)
    assert not expected and b.acks
    for address, data in puts:
        assert await b.read(address, 7) == data


@cocotb.test()
async def instruction_and_data_streams_share_no_line(dut: Any) -> None:
    """Train instruction refills on their own table and identity.

    No line is requested twice while an identity holds it.
    """
    b = PrefetchHome(dut)
    await b.reset()
    base = 0x80014000
    for address in (base, base + b.line):
        assert await b.read(address) == b.expected(address)
    # Both tables train on the same two lines while prefetches wait at C.
    await b.set(i_hold_pf_c=1, i_train_enable=1)
    for address in (base, base + b.line):
        assert await b.read(address) == b.expected(address)
    await b.until(lambda: len(b.live) == DATA_IDS)
    for address in (base, base + b.line):
        assert await b.read(address, READ_ONCE_IF) == b.expected(address)
    await b.set(i_train_enable=0)
    # The instruction table drops the lines the data identities hold and
    # takes its own identity for the next line.
    await b.until(lambda: len(b.live) == DATA_IDS + 1)
    held = {q: address for q, (address, _) in b.live.items()}
    instruction_q = pack((2, 3), (2, 3), (4, IF_ID), (1, 0))
    assert held[instruction_q] == base + (2 + DATA_IDS) * b.line
    assert b.drops >= DATA_IDS
    assert len(set(held.values())) == len(held)
    await b.set(i_hold_pf_c=0)
    await b.drain()


@cocotb.test()
async def refill_events_split_demand_and_prefetch_reads(dut: Any) -> None:
    """Count each memory line read once, as a demand or a prefetch refill.

    A trained stream's prefetches read their lines, a demand joins one of
    those fills without a read of its own, and the misses outside the
    stream read on demand.
    """
    b = PrefetchHome(dut)
    await b.reset()
    base = 0x80018000
    await b.prime(base, 150)
    await b.until(lambda: b.get("fill_live_q").bit_count() >= DATA_IDS)
    joined = base + 2 * b.line
    addresses = (joined, base + 0x1000)
    for slot, address in enumerate(addresses):
        await b.submit(0, address, slot=slot)
    for _ in addresses:
        await b.complete(await b.take_grant())
    await b.drain()
    await b.tick(4)
    reads = [t[2] for t in b.transactions if not t[1]]
    prefetched = set(b.lines("D"))
    demand = [address for address in reads if address not in prefetched]
    # The two primed lines and the unrelated line miss on demand.
    assert sorted(demand) == sorted([base, base + b.line, base + 0x1000])
    assert b.reads_of(joined) == 1 and joined in prefetched
    assert b.refills["fill"] == len(demand)
    assert b.refills["fill_prefetch"] == len(reads) - len(demand) > 0
