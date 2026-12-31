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

"""Check the tag controller against a per-granule tag array.

The bench plays the home above the controller and the memory path below it.
The memory keeps whole lines, answers in any order after a random delay and
abandons what is outstanding at a reset, as the CPU's AXI master does. Every
read response is compared with the reference tags at the read's acceptance,
and every request the controller sends below is checked against the rules of
its own traffic.
"""

import os
import random
from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.cache.frost_tag_model import TagModel

FETCH_ID = 24
EVICT_ID = 25
WRITE_ID_BASE = 16


class Bench:
    """Home driver, memory model and scoreboard."""

    def __init__(self, dut: Any, seed: int) -> None:
        """Read the configuration and create the models."""
        self.dut = dut
        self.rng = random.Random(seed)
        self.line_bytes = len(dut.i_home_req_mask)
        self.line_bits = 8 * self.line_bytes
        self.full_mask = (1 << self.line_bytes) - 1
        self.granules = len(dut.i_home_req_ctag)
        self.base = int(os.environ.get("FROST_TEST_TAG_DDR_BASE", "0x80000000"), 0)
        self.log2 = int(os.environ.get("FROST_TEST_TAG_DDR_LOG2", "30"))
        self.sets = int(os.environ.get("FROST_TEST_TAG_SETS", "512"))
        self.read_ids = int(os.environ.get("FROST_TEST_TAG_READ_IDS", "16"))
        self.write_ids = int(os.environ.get("FROST_TEST_TAG_WRITE_IDS", "2"))
        self.pos_bits = int(os.environ.get("FROST_TEST_TAG_POS_BITS", "7"))
        self.per_line = 1 << self.pos_bits
        self.tag_bits = self.per_line * self.granules
        self.model = TagModel(self.base, self.log2, self.line_bytes, self.pos_bits)
        self.memory: dict[int, int] = {}
        # Home requests accepted and not answered: id -> record.
        self.home: dict[int, dict[str, Any]] = {}
        # Memory requests accepted and not answered: id -> record.
        self.mem: dict[int, dict[str, Any]] = {}
        self.offer: dict[str, Any] | None = None
        self.mem_ready_rate = 0.8
        self.max_delay = 12
        self.error_ids: set[int] = set()
        self.cycle = 0
        # Tag lines written by the controller since reset.
        self.written: set[int] = set()
        self.stats = {
            "reads": 0,
            "writes": 0,
            "set_reads": 0,
            "fetches": 0,
            "evictions": 0,
            "folds": 0,
            "root_clear": 0,
            "resets": 0,
            "refused": 0,
            "max_wait": 0,
        }
        self.responses: list[dict[str, Any]] = []
        self.fatal_expected = False
        self.tag_error_expected = False

    def get(self, name: str) -> int:
        """Sample a signal."""
        return int(getattr(self.dut, name).value)

    def drive(self, **values: int) -> None:
        """Drive inputs."""
        for name, value in values.items():
            getattr(self.dut, name).value = value

    def data_for(self) -> int:
        """Random line data."""
        return self.rng.getrandbits(self.line_bits)

    def present(self, write: int, addr: int, ident: int, ctag: int = 0) -> None:
        """Offer one home request; it stays until accepted."""
        assert self.offer is None and ident not in self.home
        self.offer = {
            "write": write,
            "addr": addr,
            "id": ident,
            "ctag": ctag,
            "data": self.data_for() if write else 0,
        }

    def free_id(self, write: int) -> int | None:
        """Return a home id with nothing outstanding, or None."""
        if write:
            ids = [WRITE_ID_BASE + i for i in range(self.write_ids)]
        else:
            ids = list(range(self.read_ids))
        ids = [i for i in ids if i not in self.home]
        return self.rng.choice(ids) if ids else None

    async def tick(self, count: int = 1) -> None:
        """Advance cycles, serving the memory and checking every event."""
        for _ in range(count):
            await self.one_cycle()

    async def one_cycle(self) -> None:
        """One clock cycle."""
        dut = self.dut
        offer = self.offer
        if offer is not None:
            self.drive(
                i_home_req_valid=1,
                i_home_req_write=offer["write"],
                i_home_req_addr=offer["addr"],
                i_home_req_id=offer["id"],
                i_home_req_ctag=offer["ctag"],
                i_home_req_data=offer["data"],
                i_home_req_mask=self.full_mask if offer["write"] else 0,
            )
        else:
            self.drive(i_home_req_valid=0)
        # One memory response among those due.
        due = [r for r in self.mem.values() if r["due"] <= self.cycle]
        answer = self.rng.choice(due) if due else None
        if answer is not None:
            self.drive(
                i_mem_resp_valid=1,
                i_mem_resp_id=answer["id"],
                i_mem_resp_data=answer["rdata"],
                i_mem_resp_error=answer["error"],
            )
        else:
            self.drive(i_mem_resp_valid=0)
        self.drive(i_mem_req_ready=int(self.rng.random() < self.mem_ready_rate))
        await Timer(1, unit="ns")

        # The controller's response to the home.
        if self.get("o_home_resp_valid"):
            self.check_home_response()
        # The request the controller presents below.
        if self.get("o_mem_req_valid") and self.get("i_mem_req_ready"):
            self.accept_memory_request()
        if answer is not None:
            del self.mem[answer["id"]]
            record = self.home.get(answer["id"])
            if record is not None:
                record["mem_done"] = True
                record["mem_data"] = answer["rdata"]
                record["mem_error"] = answer["error"]
        # Acceptance of the home's request.
        if offer is not None and self.get("o_home_req_ready"):
            self.accept_home_request(offer)
            self.offer = None
        for bit, name in enumerate(
            ("root_clear", "hits", "fetches", "installs", "evictions", "folds")
        ):
            if (self.get("o_perf_events") >> bit) & 1:
                self.stats[name] = self.stats.get(name, 0) + 1
        if not self.fatal_expected:
            assert not self.get("o_fatal"), "unexpected fatal"

        dut.i_clk.value = 1
        await Timer(1, unit="ns")
        dut.i_clk.value = 0
        await Timer(1, unit="ns")
        self.cycle += 1

    def accept_home_request(self, offer: dict[str, Any]) -> None:
        """Record an accepted home request and its expected tags."""
        assert self.get("o_ready"), "request accepted before the tags were clear"
        addr = offer["addr"]
        record = dict(offer)
        record["accepted"] = self.cycle
        record["mem_done"] = False
        record["refused"] = not self.model.usable(addr)
        if record["refused"]:
            self.stats["refused"] += 1
        elif offer["write"]:
            self.model.write_line(addr, offer["ctag"])
            self.stats["writes"] += 1
        else:
            record["expect"] = self.model.read_line(addr)
            self.stats["reads"] += 1
        self.home[offer["id"]] = record

    def accept_memory_request(self) -> None:
        """Check and serve one request to the memory path."""
        ident = self.get("o_mem_req_id")
        addr = self.get("o_mem_req_addr")
        write = self.get("o_mem_req_write")
        assert ident not in self.mem, f"id {ident} issued while outstanding"
        assert addr % self.line_bytes == 0
        record: dict[str, Any] = {"id": ident, "addr": addr, "write": write}
        if ident in (FETCH_ID, EVICT_ID):
            assert self.model.in_table(addr), f"own request outside: {addr:#x}"
            index = (addr - self.model.usable_limit) // self.line_bytes
            record["index"] = index
            evict = self.mem.get(EVICT_ID)
            if ident == EVICT_ID:
                assert write and self.get("o_mem_req_mask") == self.full_mask
                data = self.get("o_mem_req_data")
                assert data != 0, "an all-clear tag line was written to memory"
                self.check_tag_line(index, data)
                self.written.add(index)
                self.memory[addr] = data
            else:
                assert not write
                assert index in self.written, "read of a tag line never written"
                assert evict is None or evict["index"] != index, (
                    "read of a tag line whose write is outstanding"
                )
        else:
            home = self.offer
            assert home is not None and home["id"] == ident
            assert self.model.usable(addr), f"home request passed outside: {addr:#x}"
            assert addr == home["addr"] and write == home["write"]
            if write:
                assert self.get("o_mem_req_data") == home["data"]
                assert self.get("o_mem_req_mask") == self.full_mask
                self.memory[addr] = home["data"]
        record["rdata"] = 0 if write else self.memory.get(addr, self.default_data(addr))
        record["error"] = int(ident in self.error_ids)
        record["due"] = self.cycle + 1 + self.rng.randrange(self.max_delay)
        self.mem[ident] = record

    def default_data(self, addr: int) -> int:
        """Contents of a line never written: a pattern, set bits everywhere."""
        return (addr * 0x9E3779B97F4A7C15 + 0x5555) % (1 << self.line_bits) | 1

    def check_tag_line(self, index: int, data: int) -> None:
        """Check that a tag line written to memory holds exactly the reference tags."""
        assert data >> self.tag_bits == 0
        first = index * self.per_line * self.granules
        for bit in range(self.tag_bits):
            want = self.model.tags.get(first + bit, 0)
            # Writes accepted by the home after this line left the cache are
            # not in it; only a line with no such write is compared.
            if not self.pending_write_in(index):
                assert (data >> bit) & 1 == want, f"tag line {index} bit {bit}"

    def pending_write_in(self, index: int) -> bool:
        """Whether an unanswered write-back falls in a tag line."""
        return any(
            r["write"]
            and not r["refused"]
            and self.model.tag_line_index(r["addr"]) == index
            for r in self.home.values()
        )

    def check_home_response(self) -> None:
        """Compare one response with the reference."""
        ident = self.get("o_home_resp_id")
        record = self.home.pop(ident, None)
        assert record is not None, f"response on id {ident} with nothing outstanding"
        error = self.get("o_home_resp_error")
        ctag = self.get("o_home_resp_ctag")
        waited = self.cycle - record["accepted"]
        self.stats["max_wait"] = max(self.stats["max_wait"], waited)
        record["response_cycle"] = self.cycle
        record["resp_error"] = error
        record["resp_ctag"] = ctag
        self.responses.append(record)
        if record["refused"]:
            assert error and ctag == 0
            assert self.get("o_fatal")
            return
        assert record["mem_done"], "answered before the memory path answered"
        if record["write"]:
            assert ctag == 0
            assert error == record["mem_error"] or self.fatal_expected
            return
        assert self.get("o_home_resp_data") == record["mem_data"]
        if record["mem_error"]:
            assert error and ctag == 0
            return
        if error:
            # The tag line could not be read, or the controller has stopped.
            assert ctag == 0
            assert self.fatal_expected or self.tag_error_expected
            return
        assert ctag == record["expect"], (
            f"line {record['addr']:#x}: tags {ctag:#x}, expected {record['expect']:#x}"
        )
        if ctag:
            self.stats["set_reads"] += 1

    async def reset(self, cycles: int = 2) -> None:
        """Reset the controller; everything outstanding is abandoned."""
        self.drive(
            i_rst=1,
            i_home_req_valid=0,
            i_mem_resp_valid=0,
            i_mem_req_ready=0,
            i_fatal_stop=0,
        )
        for _ in range(cycles):
            await Timer(1, unit="ns")
            self.dut.i_clk.value = 1
            await Timer(1, unit="ns")
            self.dut.i_clk.value = 0
            await Timer(1, unit="ns")
        self.drive(i_rst=0)
        self.offer = None
        self.home.clear()
        self.mem.clear()
        self.written.clear()
        self.model.reset()
        self.error_ids.clear()
        self.fatal_expected = False
        self.tag_error_expected = False
        self.stats["resets"] += 1
        await Timer(1, unit="ns")
        assert not self.get("o_ready"), "ready during the reset sweep"

    async def start(self) -> None:
        """Apply the initial reset and wait for the sweep."""
        for signal in self.dut:
            if signal._name.startswith("i_"):
                signal.value = 0
        await Timer(1, unit="ns")
        await self.reset()
        await self.wait_ready()

    async def wait_ready(self) -> None:
        """Wait for the reset sweep, during which nothing is accepted."""
        for _ in range(3 * 4096 + 64):
            if self.get("o_ready"):
                return
            assert not self.get("o_mem_req_valid")
            await self.tick()
        raise AssertionError("the reset sweep did not finish")

    async def op(self, write: int, addr: int, ctag: int = 0) -> dict[str, Any]:
        """One request through to its response."""
        ident = self.free_id(write)
        assert ident is not None
        self.present(write, addr, ident, ctag)
        count = len(self.responses)
        for _ in range(2000):
            await self.tick()
            for record in self.responses[count:]:
                if record["id"] == ident:
                    return record
        raise AssertionError(f"no response for id {ident}")

    async def drain(self) -> None:
        """Let everything outstanding complete."""
        for _ in range(4000):
            if self.offer is None and not self.home and not self.mem:
                await self.tick(4)
                if not self.home and not self.mem:
                    return
            await self.tick()
        raise AssertionError(f"outstanding: home {self.home} mem {self.mem}")

    def line(self, tag_line: int, pos: int) -> int:
        """Address of memory line pos of a tag line."""
        index = tag_line * self.per_line + pos % self.per_line
        return self.base + index * self.line_bytes

    @property
    def tag_lines(self) -> int:
        """Tag lines that cover usable memory."""
        return (self.model.usable_limit - self.base) // self.line_bytes // self.per_line

    @property
    def all_tags(self) -> int:
        """Every tag of a line set."""
        return (1 << self.granules) - 1


@cocotb.test()
async def reset_state_reads_clear_without_traffic(dut: Any) -> None:
    """After reset every line reads untagged and the table is never touched."""
    b = Bench(dut, 1)
    await b.start()
    last = b.model.usable_limit - b.line_bytes
    lines = (b.base, b.base + b.line_bytes, b.line(1, 127), b.line(b.tag_lines - 1, 5))
    for addr in (*lines, last):
        record = await b.op(0, addr)
        assert record["resp_ctag"] == 0 and not record["resp_error"]
    assert b.stats["fetches"] == b.stats["evictions"] == 0
    assert b.stats["root_clear"] == 5


@cocotb.test()
async def write_then_read_each_granule(dut: Any) -> None:
    """Every tag pattern of a line reads back; a data write-back clears it."""
    b = Bench(dut, 2)
    await b.start()
    addr = b.line(3, 77)
    for pattern in range(1 << b.granules):
        await b.op(1, addr, pattern)
        assert (await b.op(0, addr))["resp_ctag"] == pattern
        # A neighbouring line of the same tag line is not disturbed.
        assert (await b.op(0, addr + b.line_bytes))["resp_ctag"] == 0
    await b.op(1, addr, b.all_tags)
    # A write-back without a capability, as a DMA or device write arrives.
    await b.op(1, addr, 0)
    assert (await b.op(0, addr))["resp_ctag"] == 0
    # The first tagged write of a region needs no read of the table.
    assert b.stats["fetches"] == 0


@cocotb.test()
async def conflict_evicts_to_memory_and_fetches_back(dut: Any) -> None:
    """Tag lines of one cache set displace each other and keep their tags."""
    b = Bench(dut, 3)
    await b.start()
    first, second, third = 1, 1 + b.sets, 1 + 2 * b.sets
    assert third < b.tag_lines
    await b.op(1, b.line(first, 9), 0b0101 & b.all_tags)
    await b.op(1, b.line(second, 10), 0b0011 & b.all_tags)
    await b.op(1, b.line(third, 11), b.all_tags)
    await b.drain()
    assert b.stats["evictions"] == 2
    assert (await b.op(0, b.line(first, 9)))["resp_ctag"] == 0b0101 & b.all_tags
    assert (await b.op(0, b.line(second, 10)))["resp_ctag"] == 0b0011 & b.all_tags
    assert (await b.op(0, b.line(third, 11)))["resp_ctag"] == b.all_tags
    assert b.stats["fetches"] >= 3


@cocotb.test()
async def all_clear_line_folds_into_its_root_bit(dut: Any) -> None:
    """Check that a tag line whose tags were all cleared leaves without a write."""
    b = Bench(dut, 4)
    await b.start()
    first, second = 2, 2 + b.sets
    await b.op(1, b.line(first, 40), b.all_tags)
    await b.op(1, b.line(first, 40), 0)
    await b.op(1, b.line(second, 1), 1)
    await b.drain()
    assert b.stats["folds"] == 1 and b.stats["evictions"] == 0
    fetches = b.stats["fetches"]
    assert (await b.op(0, b.line(first, 40)))["resp_ctag"] == 0
    assert (await b.op(0, b.line(first, 41)))["resp_ctag"] == 0
    assert b.stats["fetches"] == fetches


@cocotb.test()
async def errors_carry_no_tag_and_table_errors_are_fatal(dut: Any) -> None:
    """Check that a failed fill has no tag; a failed tag-line read fails the fill."""
    b = Bench(dut, 5)
    await b.start()
    addr = b.line(1, 3)
    await b.op(1, addr, b.all_tags)
    b.error_ids = set(range(b.read_ids))
    record = await b.op(0, addr)
    assert record["resp_error"] and record["resp_ctag"] == 0
    b.error_ids = set()
    assert (await b.op(0, addr))["resp_ctag"] == b.all_tags
    # Displace the line, then fail its read from the table.
    await b.op(1, b.line(1 + b.sets, 0), 1)
    await b.drain()
    b.error_ids = {FETCH_ID}
    b.tag_error_expected = True
    record = await b.op(0, addr)
    assert record["resp_error"] and record["resp_ctag"] == 0
    assert not b.get("o_fatal")
    # A write-back that needs the failed tag line is fatal.
    b.fatal_expected = True
    await b.op(1, addr, 0)
    await b.tick(4)
    assert b.get("o_fatal")
    await b.reset()
    await b.wait_ready()
    # A failed write of a tag line is fatal.
    await b.op(1, b.line(1, 3), 1)
    b.error_ids = {EVICT_ID}
    b.fatal_expected = True
    await b.op(1, b.line(1 + b.sets, 0), 1)
    for _ in range(200):
        await b.tick()
        if b.get("o_fatal"):
            break
    assert b.get("o_fatal")
    assert b.get("o_fatal_addr") == b.model.tag_line_addr(1)


@cocotb.test()
async def table_region_is_refused(dut: Any) -> None:
    """Check that a request that names the tag table is not passed on and is fatal."""
    b = Bench(dut, 6)
    await b.start()
    table = b.model.usable_limit
    below = b.base - b.line_bytes
    for write, addr in ((0, table), (1, table + 5 * b.line_bytes), (0, below)):
        b.fatal_expected = True
        record = await b.op(write, addr)
        assert record["refused"] and record["resp_error"] and record["resp_ctag"] == 0
        assert b.get("o_fatal") and b.get("o_fatal_addr") == addr
        await b.reset()
        await b.wait_ready()
    # The last usable line is served.
    await b.op(1, table - b.line_bytes, b.all_tags)
    assert (await b.op(0, table - b.line_bytes))["resp_ctag"] == b.all_tags


@cocotb.test()
async def reset_in_mid_flight_clears_every_tag(dut: Any) -> None:
    """Check that a reset with a tag-line read and write outstanding leaves no tag."""
    b = Bench(dut, 7)
    await b.start()
    b.max_delay = 40
    first, second = 1, 1 + b.sets
    await b.op(1, b.line(first, 0), b.all_tags)
    await b.op(1, b.line(second, 0), b.all_tags)
    home = b.free_id(0)
    assert home is not None
    b.present(0, b.line(first, 0), home)
    for _ in range(600):
        await b.tick()
        if FETCH_ID in b.mem:
            break
    assert FETCH_ID in b.mem and EVICT_ID in b.mem
    count = len(b.responses)
    await b.reset(1)
    await b.wait_ready()
    await b.tick(60)
    assert len(b.responses) == count, "a response crossed the reset"
    b.max_delay = 12
    for tag_line in (first, second):
        assert (await b.op(0, b.line(tag_line, 0)))["resp_ctag"] == 0
    assert not b.mem


async def soak(dut: Any, seed: int, cycles: int) -> Bench:
    """Random traffic over a few contended regions, with resets."""
    b = Bench(dut, seed)
    await b.start()
    rng = b.rng
    # Tag lines that share cache sets, the first and the last usable ones.
    pool = [0, 1, 1 + b.sets, 1 + 2 * b.sets, 2, 2 + b.sets, b.tag_lines - 1]
    pool = [t for t in pool if t < b.tag_lines]
    positions = [0, 1, 2, 63, 64, 126, 127]
    next_reset = rng.randrange(cycles // 6, cycles // 3)
    for step in range(cycles):
        if step == next_reset:
            await b.reset(rng.randrange(1, 4))
            await b.wait_ready()
            next_reset = step + rng.randrange(cycles // 6, cycles // 3)
        if step % 2000 == 0:
            b.mem_ready_rate = rng.choice((0.3, 0.8, 1.0))
            b.max_delay = rng.choice((1, 4, 12, 30))
        if b.offer is None and rng.random() < 0.6:
            write = int(rng.random() < 0.5)
            ident = b.free_id(write)
            if ident is not None:
                addr = b.line(rng.choice(pool), rng.choice(positions))
                # Lines with a request outstanding are left alone, as the
                # home has one memory request per line.
                if addr < b.model.usable_limit and all(
                    r["addr"] != addr for r in b.home.values()
                ):
                    kind = rng.random()
                    # Capability write-backs, and data or DMA write-backs
                    # that carry no tag.
                    ctag = 0 if kind < 0.4 else rng.randrange(1, 1 << b.granules)
                    b.present(write, addr, ident, ctag if write else 0)
        await b.tick()
    await b.drain()
    # Every tag reads back at the end.
    for tag_line in pool:
        for pos in positions:
            addr = b.line(tag_line, pos)
            if addr < b.model.usable_limit:
                await b.op(0, addr)
    dut._log.info("tag controller soak: %s", b.stats)
    return b


@cocotb.test()
async def bypass_latency_and_priority(dut: Any) -> None:
    """Check one-cycle uncontended replies and buffered priority on collision."""
    b = Bench(dut, 14)
    await b.start()
    b.mem_ready_rate = 1.0
    b.max_delay = 1

    async def timed_op(
        write: int, addr: int, ctag: int, mem_delay: int, err: bool = False
    ) -> tuple[dict[str, Any], int]:
        ident = b.free_id(write)
        assert ident is not None
        if err:
            b.error_ids = {ident}
        else:
            b.error_ids = set()
        b.present(write, addr, ident, ctag)
        count = len(b.responses)
        resp_cycle: int | None = None
        for _ in range(100):
            if (
                ident in b.mem
                and b.mem[ident]["due"] <= b.cycle + 1
                and b.cycle - b.home[ident]["accepted"] < mem_delay
            ):
                b.mem[ident]["due"] = b.home[ident]["accepted"] + mem_delay
            had_mem = ident in b.mem
            await b.one_cycle()
            if had_mem and ident not in b.mem:
                resp_cycle = b.cycle - 1
            for record in b.responses[count:]:
                if record["id"] == ident:
                    assert resp_cycle is not None
                    return record, (b.cycle - 1) - resp_cycle
        raise AssertionError(f"no response for id {ident}")

    # 1. Root-clear read arriving after tag lookup settles -> 1-cycle response bypass.
    addr_clear = b.line(0, 5)
    rec, lat = await timed_op(0, addr_clear, 0, mem_delay=8)
    assert lat == 1 and rec["resp_ctag"] == 0 and not rec["resp_error"]

    # 2. Seed a tagged line, then tag-cache-hit read arriving after tag lookup settles -> 1-cycle bypass with exact tags.
    addr_tagged = b.line(2, 11)
    pat = 0b1010 & b.all_tags or 1
    rec_w, lat_w = await timed_op(1, addr_tagged, pat, mem_delay=8)
    assert lat_w == 1 and rec_w["resp_ctag"] == 0 and not rec_w["resp_error"]
    rec_r, lat_r = await timed_op(0, addr_tagged, 0, mem_delay=8)
    assert lat_r == 1 and rec_r["resp_ctag"] == pat and not rec_r["resp_error"]

    # 3. Errored read on bypass path must carry no tag.
    rec_e, lat_e = await timed_op(0, addr_tagged, 0, mem_delay=8, err=True)
    assert lat_e == 1 and rec_e["resp_error"] and rec_e["resp_ctag"] == 0
    b.error_ids = set()

    # 4. Priority collision: slot A arrives BEFORE done_q (buffered in seen_q/hold_ram) and
    #    releases on the exact cycle slot B (already done_q=1) arrives on i_mem_resp_valid.
    #    Slot A must release first (1 cycle after release_any), and slot B falls back cleanly
    #    to seen_q/hold_ram and releases on the following cycle with its right data and tags.
    addr_a = b.line(2, 12)
    addr_b = b.line(2, 13)
    pat_a = 0b0101 & b.all_tags or 1
    pat_b = b.all_tags
    await b.op(1, addr_a, pat_a)
    await b.op(1, addr_b, pat_b)
    await b.drain()

    id_b = 0
    id_a = 1
    b.present(0, addr_b, id_b)
    await b.one_cycle()
    b.mem[id_b]["due"] = (
        b.cycle + 20
    )  # hold B's mem reply until after both tag lookups settle
    # Let B's tag lookup finish completely before accepting A.
    for _ in range(6):
        await b.one_cycle()
    # Now accept A and return A's mem reply immediately (cycle +1, while A's tag lookup is still running!).
    b.present(0, addr_a, id_a)
    await b.one_cycle()
    b.mem[id_a]["due"] = (
        b.cycle
    )  # A returns to seen_q/hold_ram before A's done_q rises!
    await b.one_cycle()
    assert id_a not in b.mem
    # Wait until A's done_q rises (release_any == 1 for A), and release B's mem reply on that exact cycle.
    collision = b.cycle + 2
    b.mem[id_b]["due"] = collision
    count = len(b.responses)
    while b.cycle <= collision + 2:
        await b.one_cycle()
    assert len(b.responses) == count + 2
    first, second = b.responses[count], b.responses[count + 1]
    assert (
        first["id"] == id_a
        and first["response_cycle"] == collision + 1
        and first["resp_ctag"] == pat_a
        and not first["resp_error"]
    )
    assert (
        second["id"] == id_b
        and second["response_cycle"] == collision + 2
        and second["resp_ctag"] == pat_b
        and not second["resp_error"]
    )


@cocotb.test()
async def random_soak(dut: Any) -> None:
    """Seeded random traffic against the reference tags."""
    cycles = int(os.environ.get("FROST_TEST_TAG_SOAK_CYCLES", "30000"))
    for seed in (11, 12, 13):
        b = await soak(dut, seed, cycles)
        assert b.stats["set_reads"] > 50
        assert b.stats["fetches"] > 10 and b.stats["evictions"] > 10
        assert b.stats["resets"] >= 3
