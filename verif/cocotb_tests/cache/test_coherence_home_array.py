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

"""Check independent tag decisions, row pipeline timing and data hazards."""

import random
from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.pipeline_timing import check_valid, pulse_train
from config import RVY


class Array:
    """Track accepted operations and their token-addressed responses."""

    def __init__(self, dut: Any) -> None:
        """Create the row-value and response scoreboards."""
        self.dut = dut
        self.line = len(dut.i_update_mask)
        self.rows: dict[tuple[int, int], int] = {}
        self.reads: dict[int, int] = {}
        # One capability tag for each 16-byte granule of a row (RVY builds).
        self.ctags: dict[tuple[int, int], int] = {}
        self.read_ctags: dict[int, int] = {}
        self.tagged_reads = 0
        self.read_done: list[int] = []
        self.updated: list[int] = []
        self.edge = 0
        self.read_due: dict[int, int] = {}
        self.update_due: dict[int, int] = {}
        # Edges are sampled before the flop. Stage zero captures on fire.
        self.read_delay = self.get("DATA_READ_LATENCY") + 1
        self.update_delay = self.get("DATA_WRITE_LATENCY") + 1
        self.tags: list[tuple[int, ...]] = []
        self.overlap = 0

    def get(self, name: str) -> int:
        """Sample a signal."""
        return int(getattr(self.dut, name).value)

    async def set(self, **values: int) -> None:
        """Drive the falling phase.

        The read offer follows the read request and the update data bit
        follows the mask, as the home drives them.
        """
        if "i_read_valid" in values:
            values["i_read_offer"] = values["i_read_valid"]
        if "i_update_mask" in values:
            values["i_update_has_data"] = int(values["i_update_mask"] != 0)
        for name, value in values.items():
            getattr(self.dut, name).value = value
        await Timer(1, unit="ns")

    async def tick(self, count: int = 1) -> None:
        """Reconcile both response pipelines and check all returned bytes."""
        for _ in range(count):
            await self.set(i_clk=0)
            read = self.read_due.pop(self.edge, None)
            assert self.get("o_read_valid") == (read is not None), (self.edge, read)
            assert self.get("o_read_valid_onehot") == (0 if read is None else 1 << read)
            if read is not None:
                assert self.get("o_read_token") == read
                assert read in self.reads
                assert self.get("o_read_data") == self.reads.pop(read)
                ctag = self.read_ctags.pop(read)
                assert self.get("o_read_ctag") == ctag
                self.tagged_reads += bool(ctag)
                self.read_done.append(read)
            update = self.update_due.pop(self.edge, None)
            assert self.get("o_updated") == (update is not None), (self.edge, update)
            if update is not None:
                assert self.get("o_updated_token") == update, (self.edge, update)
                self.updated.append(update)
            if self.get("o_resp_valid") and self.get("i_resp_ready"):
                self.tags.append(
                    tuple(
                        self.get(name)
                        for name in (
                            "o_resp_token",
                            "o_resp_hit",
                            "o_resp_available",
                            "o_resp_way",
                            "o_resp_addr",
                            "o_resp_state",
                        )
                    )
                )
            rf = self.get("i_read_valid") and self.get("o_read_ready")
            wf = self.get("i_update_valid") and self.get("o_update_ready")
            if rf:
                row = self.get("i_read_addr") & -self.line, self.get("i_read_way")
                token = self.get("i_read_token")
                assert token not in self.reads
                self.reads[token] = self.rows[row]
                self.read_due[self.edge + self.read_delay] = token
                self.read_ctags[token] = self.ctags.get(row, 0)
            if wf:
                self.update_due[self.edge + self.update_delay] = self.get(
                    "i_update_token"
                )
                row = self.get("i_update_addr") & -self.line, self.get("i_update_way")
                value = self.rows.get(row, 0)
                for byte in range(self.line):
                    if self.get("i_update_mask") & (1 << byte):
                        value = (value & ~(255 << (8 * byte))) | (
                            self.get("i_update_data") & (255 << (8 * byte))
                        )
                self.rows[row] = value
                # A granule with any byte written takes the presented tag.
                ctag = self.ctags.get(row, 0)
                for granule in range(self.line // 16):
                    if (self.get("i_update_mask") >> (16 * granule)) & 0xFFFF:
                        ctag &= ~(1 << granule)
                        if RVY:
                            ctag |= self.get("i_update_ctag") & (1 << granule)
                self.ctags[row] = ctag
            self.overlap += bool(rf and wf)
            self.edge += 1
            await self.set(i_clk=1)
            await self.set(i_clk=0)

    async def reset(self) -> None:
        """Reset ownership and wait for the tag sweep."""
        for signal in self.dut:
            if signal._name.startswith("i_"):
                signal.value = 0
        await self.set(i_rst=1)
        await self.set(i_clk=1)
        await self.set(i_clk=0, i_rst=0, i_resp_ready=1, i_resp_claim=1)
        self.read_due.clear()
        self.update_due.clear()
        self.reads.clear()
        self.read_ctags.clear()
        self.read_done.clear()
        self.updated.clear()
        self.tags.clear()
        for _ in range(64):
            if self.get("o_init_done"):
                return
            await self.tick()
        raise AssertionError("tag initialization did not finish")

    async def wait(self, signal: str) -> None:
        """Bound every service wait."""
        for _ in range(80):
            if self.get(signal):
                return
            await self.tick()
        raise AssertionError(signal)

    async def update(
        self,
        address: int,
        way: int,
        data: int,
        mask: int,
        token: int,
        tag: int = 1,
        state: int = 3,
    ) -> None:
        """Present one update through its acceptance edge."""
        await self.set(
            i_update_valid=1,
            i_update_addr=address,
            i_update_way=way,
            i_update_tag=tag,
            i_update_state=state,
            i_update_data=data,
            i_update_mask=mask,
            i_update_token=token,
        )
        await self.wait("o_update_ready")
        await self.tick()
        await self.set(i_update_valid=0)

    async def lookup(self, address: int, token: int) -> tuple[int, ...]:
        """Present a lookup and collect its selected way."""
        count = len(self.tags)
        await self.set(i_req_valid=1, i_req_addr=address, i_req_token=token)
        await self.wait("o_req_ready")
        await self.tick()
        await self.set(i_req_valid=0)
        for _ in range(80):
            if len(self.tags) > count:
                return self.tags[-1]
            await self.tick()
        raise AssertionError("tag response missing")


@cocotb.test()
async def row_pipeline_timing(dut: Any) -> None:
    """Track each accepted update and explicit read from stage zero to its row."""
    b = Array(dut)
    await b.reset()
    set_bits = len(dut.tag_raddr)
    # Input indices double as sets. These addresses have no high bits to fold.
    ways = [way % len(dut.i_exclude) for way in (2, 0, 3, 1)]
    data = [int.from_bytes(bytes([i]) * b.line, "little") for i in range(1, 5)]

    # Stage zero captures the request, so the output is at index LATENCY.
    for cycle, slots in enumerate(pulse_train(b.get("DATA_WRITE_LATENCY") + 1)):
        launch = slots[0]
        if launch is None:
            await b.set(i_update_valid=0, i_update_mask=0)
        else:
            await b.set(
                i_update_valid=1,
                i_update_addr=launch * b.line,
                i_update_way=ways[launch],
                i_update_data=data[launch],
                i_update_mask=(1 << b.line) - 1,
                i_update_token=launch + 1,
            )
            assert b.get("o_update_ready"), cycle
        await b.tick()
        check_valid("write_valid_q", cycle, b.get("write_valid_q"), slots)
        assert not b.get("read_valid_q") and not b.get("o_read_valid"), cycle
        for stage, item in enumerate(slots):
            if item is not None:
                row = (ways[item] << set_bits) | item
                assert int(dut.write_token_q[stage].value) == item + 1, (cycle, stage)
                assert int(dut.write_row_q[stage].value) == row, (cycle, stage)
                assert b.get("write_data_q") & (1 << stage), (cycle, stage)
        due = slots[-1]
        assert b.get("o_updated") == (due is not None), cycle
        if due is not None:
            assert b.get("o_updated_token") == due + 1, cycle

    for cycle, slots in enumerate(pulse_train(b.get("DATA_READ_LATENCY") + 1)):
        launch = slots[0]
        if launch is None:
            await b.set(i_read_valid=0)
        else:
            await b.set(
                i_read_valid=1,
                i_read_addr=launch * b.line,
                i_read_way=ways[launch],
                i_read_token=launch + 9,
            )
            assert b.get("o_read_ready"), cycle
        await b.tick()
        check_valid("read_valid_q", cycle, b.get("read_valid_q"), slots)
        assert not b.get("write_valid_q") and not b.get("o_updated"), cycle
        for stage, item in enumerate(slots):
            if item is not None:
                assert int(dut.read_token_q[stage].value) == item + 9, (cycle, stage)
                assert int(dut.read_set_q[stage].value) == item, (cycle, stage)
                assert int(dut.read_way_q[stage].value) == ways[item], (cycle, stage)
        due = slots[-1]
        assert b.get("o_read_valid") == (due is not None), cycle
        onehot = 0 if due is None else 1 << (due + 9)
        assert b.get("o_read_valid_onehot") == onehot, cycle
        if due is not None:
            assert b.get("o_read_token") == due + 9, cycle
            assert b.get("o_read_data") == data[due], cycle


@cocotb.test()
async def overlapping_ports_preserve_masked_bytes(dut: Any) -> None:
    """Read and update different rows concurrently, including partial writes."""
    b = Array(dut)
    await b.reset()
    full = (1 << b.line) - 1
    a, z = 0, b.line
    await b.update(a, 0, int.from_bytes(bytes(range(b.line)), "little"), full, 0)
    await b.update(
        z, 0, int.from_bytes(bytes(range(128, 128 + b.line)), "little"), full, 1
    )
    await b.tick(12)
    assert (await b.lookup(a, 2))[1:4] == (1, 1, 0)
    assert (await b.lookup(z, 3))[1:4] == (1, 1, 0)
    rng = random.Random(0xC041)
    for turn in range(32):
        read_addr, write_addr = (a, z) if turn % 2 else (z, a)
        token = turn % 16
        await b.set(
            i_read_valid=1,
            i_read_addr=read_addr,
            i_read_way=0,
            i_read_token=token,
            i_update_valid=1,
            i_update_addr=write_addr,
            i_update_way=0,
            i_update_tag=0,
            i_update_data=rng.getrandbits(8 * b.line),
            i_update_mask=rng.getrandbits(b.line),
            i_update_token=token ^ 8,
        )
        reading, writing = True, True
        for _ in range(40):
            rf = reading and bool(b.get("o_read_ready"))
            wf = writing and bool(b.get("o_update_ready"))
            await b.tick()
            if rf:
                reading = False
                await b.set(i_read_valid=0)
            if wf:
                writing = False
                await b.set(i_update_valid=0)
            if not reading and not writing:
                break
        assert not reading and not writing
    await b.tick(16)
    assert not b.reads and len(b.read_done) == 32 and b.overlap > 0
    assert not b.update_due and b.updated == [0, 1] + [n % 16 ^ 8 for n in range(32)]
    for address in (a, z):
        await b.set(i_read_valid=1, i_read_addr=address, i_read_token=15)
        await b.wait("o_read_ready")
        await b.tick()
        await b.set(i_read_valid=0)
        await b.tick(12)


@cocotb.test()
async def masked_write_beside_a_sampled_row(dut: Any) -> None:
    """Check the full old row when a masked write follows the RAM sample."""
    b = Array(dut)
    await b.reset()
    full = (1 << b.line) - 1
    mask = (1 << 32) - 1
    old = int.from_bytes(bytes(range(b.line)), "little")
    await b.update(0, 0, old, full, 0)
    await b.tick(12)
    for sector in range(b.line // 32):
        await b.set(
            i_read_valid=1, i_read_addr=32 * sector, i_read_way=0, i_read_token=1
        )
        await b.wait("o_read_ready")
        await b.tick()
        await b.set(i_read_valid=0)
        sibling = b.line - 32 - sector * 32
        await b.update(sibling, 0, old ^ ((1 << (8 * b.line)) - 1), mask << sibling, 2)
        assert 1 in b.reads, "write waited for the read response"
        await b.tick(12)
        assert not b.reads
        await b.set(i_read_valid=1, i_read_addr=sibling, i_read_token=3)
        await b.wait("o_read_ready")
        await b.tick()
        await b.set(i_read_valid=0)
        await b.tick(12)
        assert not b.reads


@cocotb.test()
async def held_tag_blocks_colliding_updates_and_reset_cancels_reads(dut: Any) -> None:
    """Keep the packed tag row stable and suppress pre-reset response debt."""
    b = Array(dut)
    await b.reset()
    full = (1 << b.line) - 1
    await b.update(0, 0, 0x1234, full, 0)
    await b.tick(12)
    await b.set(i_resp_ready=0, i_req_valid=1, i_req_addr=0, i_req_token=4)
    await b.wait("o_req_ready")
    await b.tick()
    await b.set(i_req_valid=0)
    await b.wait("o_resp_valid")
    signature = tuple(
        b.get(name)
        for name in (
            "o_resp_token",
            "o_resp_hit",
            "o_resp_available",
            "o_resp_way",
            "o_resp_addr",
            "o_resp_state",
        )
    )
    await b.set(
        i_update_valid=1,
        i_update_addr=0,
        i_update_way=0,
        i_update_tag=1,
        i_update_state=0,
        i_update_mask=0,
    )
    for _ in range(7):
        assert not b.get("o_update_ready")
        assert signature == tuple(
            b.get(name)
            for name in (
                "o_resp_token",
                "o_resp_hit",
                "o_resp_available",
                "o_resp_way",
                "o_resp_addr",
                "o_resp_state",
            )
        )
        await b.tick()
    await b.set(i_resp_ready=1)
    await b.tick()
    await b.wait("o_update_ready")
    await b.tick()
    await b.set(i_update_valid=0)
    assert (await b.lookup(0, 5))[1] == 0
    await b.set(i_read_valid=1, i_read_addr=0, i_read_way=0, i_read_token=7)
    await b.wait("o_read_ready")
    await b.tick()
    await b.reset()
    await b.tick(16)
    assert not b.read_done
    assert (await b.lookup(0, 8))[1] == 0


@cocotb.test()
async def one_reset_cycle_with_an_update_and_a_read_on_its_edge(dut: Any) -> None:
    """Leave no completion and no tag after an update and a read on a reset edge."""
    b = Array(dut)
    await b.reset()
    full = (1 << b.line) - 1
    await b.update(0, 0, 0x1234, full, 0)
    await b.tick(12)
    # Cancel a tag-only update already in flight as well as the offers on reset.
    await b.update(0, 0, 0, 0, 13)
    assert b.update_due
    b.updated.clear()
    await b.set(
        i_update_valid=1,
        i_update_addr=b.line,
        i_update_way=1,
        i_update_tag=1,
        i_update_state=3,
        i_update_data=0x5678,
        i_update_mask=full,
        i_update_token=1,
        i_read_valid=1,
        i_read_addr=0,
        i_read_way=0,
        i_read_token=2,
        i_rst=1,
    )
    await b.set(i_clk=1)
    await b.set(i_clk=0, i_rst=0, i_update_valid=0, i_read_valid=0)
    b.reads.clear()
    b.read_due.clear()
    b.update_due.clear()
    b.read_ctags.clear()
    for _ in range(64):
        if b.get("o_init_done"):
            break
        assert not b.get("o_read_valid") and not b.get("o_updated")
        await b.tick()
    await b.tick(16)
    assert not b.read_done and not b.updated
    assert (await b.lookup(0, 3))[1] == 0
    assert (await b.lookup(b.line, 4))[1] == 0


@cocotb.test()
async def tag_row_alias_and_live_exclusions(dut: Any) -> None:
    """Packed sibling sets share a tag guard; current exclusions select victims."""
    b = Array(dut)
    await b.reset()
    await b.set(
        i_req_valid=1, i_req_addr=0, i_req_token=5, i_resp_ready=0, i_resp_claim=0
    )
    await b.wait("o_req_ready")
    await b.tick()
    await b.set(i_req_valid=0, i_exclude=1)
    await b.wait("o_resp_valid")
    assert b.get("o_resp_hit") == 0
    if len(dut.i_exclude) == 1:
        assert not b.get("o_resp_available")
        await b.set(
            i_update_valid=1,
            i_update_addr=b.line,
            i_update_way=0,
            i_update_tag=1,
            i_update_state=2,
            i_update_mask=0,
        )
        for _ in range(5):
            assert not b.get("o_update_ready")
            await b.tick()
        await b.set(i_resp_ready=1)
        await b.tick()
        await b.wait("o_update_ready")
        await b.tick()
        await b.set(i_update_valid=0, i_exclude=0)
        assert (await b.lookup(b.line, 6))[1] == 1
    else:
        assert b.get("o_resp_available") and b.get("o_resp_way") != 0
        await b.set(i_resp_ready=1)
        await b.tick()


@cocotb.test()
async def continuous_row_contention_services_both_ports(dut: Any) -> None:
    """Check bounded service for continuous read and write contenders."""
    b = Array(dut)
    await b.reset()
    await b.update(0, 0, 0, (1 << b.line) - 1, 0)
    await b.tick(12)
    reads = writes = read_wait = write_wait = 0
    await b.set(
        i_read_valid=1,
        i_read_addr=0,
        i_read_way=0,
        i_read_token=0,
        i_update_valid=1,
        i_update_addr=0,
        i_update_way=0,
        i_update_tag=0,
        i_update_mask=1,
        i_update_data=1,
        i_update_token=8,
    )
    for _ in range(200):
        rf, wf = b.get("o_read_ready"), b.get("o_update_ready")
        await b.tick()
        reads += rf
        writes += wf
        read_wait = 0 if rf else read_wait + 1
        write_wait = 0 if wf else write_wait + 1
        assert read_wait < 24 and write_wait < 24
        if rf:
            await b.set(i_read_token=reads % 8)
        if wf:
            await b.set(i_update_token=8 + writes % 8, i_update_data=(writes + 1) % 256)
    await b.set(i_read_valid=0, i_update_valid=0)
    await b.tick(16)
    assert reads >= 8 and writes >= 8 and not b.reads
    assert not b.update_due and len(b.updated) == writes + 1


@cocotb.test()
async def pending_tag_update_interrupts_repeated_lookups(dut: Any) -> None:
    """Give a pending packed-row update a bounded opportunity to commit."""
    b = Array(dut)
    await b.reset()
    await b.set(
        i_req_valid=1, i_req_addr=0, i_req_token=1, i_resp_ready=1, i_resp_claim=0
    )
    for _ in range(30):
        if b.get("o_resp_valid"):
            break
        await b.tick()
    else:
        raise AssertionError("lookup did not reach its response")
    await b.set(
        i_update_valid=1,
        i_update_addr=0,
        i_update_way=0,
        i_update_tag=1,
        i_update_state=2,
        i_update_mask=0,
        i_update_data=0,
        i_update_token=2,
    )
    for _ in range(12):
        fired = b.get("o_update_ready")
        await b.tick()
        if fired:
            break
    else:
        raise AssertionError("continuous lookups starved the tag update")
    await b.set(i_update_valid=0, i_req_valid=0)
    await b.tick(12)
    tag = await b.lookup(0, 3)
    assert tag[1]


@cocotb.test()
async def resp_spec_excludes_final_data_read_stage(dut: Any) -> None:
    """Keep an open parallel read at DATA_READ_LATENCY - 1 and drop o_resp_spec at DATA_READ_LATENCY."""
    ultra = bool(int(dut.ULTRA.value))
    tag_lat = int(dut.TAG_READ_LATENCY.value)
    data_lat = int(dut.DATA_READ_LATENCY.value)
    if not (ultra and tag_lat + 2 <= data_lat):
        return
    b = Array(dut)
    await b.reset()
    full = (1 << b.line) - 1
    payload = int.from_bytes(bytes((i * 17 + 3) & 255 for i in range(b.line)), "little")
    await b.update(0, 0, payload, full, 0)
    await b.tick(12)

    # Stall Reply until the open parallel read reaches stage DATA_READ_LATENCY - 1:
    # o_resp_spec remains set and keeping it delivers the row on the next cycle.
    await b.set(
        i_req_valid=1,
        i_req_addr=0,
        i_req_token=5,
        i_req_spec=1,
        i_resp_ready=0,
        i_resp_keep=0,
        i_resp_claim=0,
    )
    await b.wait("o_req_ready")
    await b.tick()
    await b.set(i_req_valid=0, i_req_spec=0)
    await b.wait("o_resp_valid")
    for _ in range(data_lat + 2):
        if (b.get("read_open_q") >> (data_lat - 1)) & 1:
            break
        assert b.get("o_resp_spec") == 1
        await b.tick()
    assert (b.get("read_open_q") >> (data_lat - 1)) & 1
    assert b.get("o_resp_spec") == 1
    assert b.get("o_read_valid") == 0
    b.reads[5] = payload
    b.read_due[b.edge + 1] = 5
    b.read_ctags[5] = b.ctags.get((0, 0), 0)
    await b.set(i_resp_ready=1, i_resp_keep=1)
    await b.tick()
    await b.set(i_resp_keep=0)
    await b.tick()
    assert 5 not in b.reads and 5 in b.read_done

    # Stall Reply one cycle further until the open stage reaches DATA_READ_LATENCY:
    # o_resp_spec clears because that output stage has no successor and drops.
    await b.set(
        i_req_valid=1,
        i_req_addr=0,
        i_req_token=6,
        i_req_spec=1,
        i_resp_ready=0,
        i_resp_keep=0,
        i_resp_claim=0,
    )
    await b.wait("o_req_ready")
    await b.tick()
    await b.set(i_req_valid=0, i_req_spec=0)
    await b.wait("o_resp_valid")
    for _ in range(data_lat + 2):
        if (b.get("read_open_q") >> data_lat) & 1:
            break
        assert b.get("o_resp_spec") == 1
        await b.tick()
    assert (b.get("read_open_q") >> data_lat) & 1
    assert b.get("o_resp_spec") == 0
    assert b.get("o_read_valid") == 0
    await b.set(i_resp_ready=1, i_resp_keep=0)
    await b.tick(8)
    assert 6 not in b.read_done


@cocotb.test()
async def hashed_rows_preserve_tags_data_and_victim_addresses(dut: Any) -> None:
    """Spread old aliases and reconstruct dirty victims from true hash collisions."""
    b = Array(dut)
    await b.reset()
    set_bits = len(dut.tag_raddr)
    ways = len(dut.i_exclude)
    sets = 1 << set_bits
    full = (1 << b.line) - 1

    def address(tag: int, hashed_set: int) -> int:
        # Independently reverse the bits above the whole cache capacity.
        high = tag // ways
        mask = int(f"{high & (sets - 1):0{set_bits}b}"[::-1], 2)
        return (tag * sets + (hashed_set ^ mask)) * b.line

    # Same old index, distinct hashed rows: all lines fit in way zero.
    aliases = [tag * ways * sets * b.line for tag in range(min(4, sets))]
    for token, addr in enumerate(aliases):
        await b.update(addr, 0, token + 17, full, token)
        await b.tick(12)
    for token, addr in enumerate(aliases):
        response = await b.lookup(addr, token)
        assert response[1:4] == (1, 1, 0)
        assert response[4] == addr

    await b.reset()
    colliders = [address((tag + 1) * ways + 1, 0) for tag in range(ways)]
    for way, addr in enumerate(colliders):
        await b.update(addr, way, 0x123400 + way, full, way)
        await b.tick(12)
    for way, addr in enumerate(colliders):
        response = await b.lookup(addr + b.line // 2, way)
        assert response[1:4] == (1, 1, way)
        assert response[4] == addr

    replacement = address((ways + 1) * ways + 1, 0)
    for way, victim in enumerate(colliders):
        await b.set(i_exclude=((1 << ways) - 1) ^ (1 << way))
        response = await b.lookup(replacement, 8)
        assert response[1:4] == (0, 1, way)
        assert response[4:] == (victim, 3)
        # A writeback reads the selected physical victim, not the new tag.
        await b.set(i_read_valid=1, i_read_addr=victim, i_read_way=way, i_read_token=9)
        await b.wait("o_read_ready")
        await b.tick()
        await b.set(i_read_valid=0)
        await b.tick(12)
        assert 9 in b.read_done
        b.read_done.clear()
    await b.set(i_exclude=0)
    await b.update(replacement, 0, 0xFEDCBA, full, 10)
    await b.tick(12)
    assert (await b.lookup(replacement, 11))[1:4] == (1, 1, 0)
    assert not (await b.lookup(colliders[0], 12))[1]


if RVY:

    @cocotb.test()
    async def masked_updates_apply_the_tag_clearing_rule(dut: Any) -> None:
        """Write tags by byte enable beside reads, and leave untouched granules.

        The scoreboard keeps a tag for each granule of a row: an update gives
        its tag to every granule it writes a byte of and leaves the others.
        Updates with single-byte, single-sector and empty masks, with and
        without the tag set, interleave with reads of both rows.
        """
        b = Array(dut)
        await b.reset()
        full = (1 << b.line) - 1
        granules = b.line // 16
        rows = (0, b.line)
        for token, address in enumerate(rows):
            await b.set(i_update_ctag=(1 << granules) - 1)
            await b.update(address, 0, 0, full, token)
        await b.tick(12)
        rng = random.Random(0xC7A6)
        for turn in range(96):
            address = rows[turn % 2]
            kind = turn % 6
            if kind == 0:
                mask = 1 << rng.randrange(b.line)
            elif kind == 1:
                mask = 0xFFFF_FFFF << (32 * rng.randrange(b.line // 32))
            elif kind == 2:
                mask = 0
            elif kind == 3:
                mask = 0xFFFF << (16 * rng.randrange(granules))
            else:
                mask = rng.getrandbits(b.line)
            await b.set(i_update_ctag=rng.getrandbits(granules))
            await b.update(
                address, 0, rng.getrandbits(8 * b.line), mask, turn % 16, tag=0
            )
            await b.set(
                i_read_valid=1,
                i_read_addr=rows[(turn + rng.randrange(2)) % 2],
                i_read_way=0,
                i_read_token=turn % 16,
            )
            await b.wait("o_read_ready")
            await b.tick()
            await b.set(i_read_valid=0)
            await b.tick(10)
        assert not b.reads and len(b.read_done) == 96
        # Tagged rows were read back, and both rows ended with known tags.
        assert b.tagged_reads > 16
        assert all((address, 0) in b.ctags for address in rows)
