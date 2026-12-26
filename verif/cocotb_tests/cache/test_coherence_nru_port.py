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

"""Check NRU insertions and hit-port touches before and beside controller writes."""

from typing import Any

import cocotb
from cocotb.triggers import Timer


class NruPortArray:
    """Drive coherence_array with BIMODAL_INSERT=1 and HIT_PORT=1."""

    def __init__(self, dut: Any) -> None:
        """Bind a 4-set, 4-way bimodal hit-port array under test."""
        self.dut = dut
        self.line = len(dut.i_update_mask)
        self.sets = 4
        self.ways = 4

    def get(self, name: str) -> int:
        """Sample an output port as an integer."""
        return int(getattr(self.dut, name).value)

    async def drive(self, **values: int) -> None:
        """Drive input ports between clock edges."""
        for name, value in values.items():
            getattr(self.dut, name).value = value
        await Timer(1, unit="ns")

    async def tick(self) -> None:
        """Advance the clock by one full cycle."""
        await self.drive(i_clk=1)
        await self.drive(i_clk=0)

    def addr(self, set_idx: int, tag: int) -> int:
        """Build a line-aligned byte address for the given set and tag."""
        return ((tag * self.sets) + set_idx) * self.line

    async def reset(self) -> None:
        """Reset the array and wait until initialization completes."""
        for signal in self.dut:
            if signal._name.startswith("i_"):
                signal.value = 0
        await self.drive(i_rst=1)
        await self.tick()
        await self.drive(i_rst=0, i_resp_ready=1)
        for _ in range(32):
            if self.get("o_req_ready") and self.get("o_update_ready"):
                return
            await self.tick()
        raise AssertionError("array did not leave Init")

    async def write_line(
        self,
        address: int,
        way: int,
        state: int = 3,
        data: int = 0x55,
        insert: int = 0,
        touch: int = 0,
        mask: int | None = None,
    ) -> None:
        """Issue one controller update and wait until ready."""
        if mask is None:
            mask = (1 << self.line) - 1
        while not self.get("o_update_ready"):
            await self.tick()
        await self.drive(
            i_update_valid=1,
            i_update_addr=address,
            i_update_way=way,
            i_update_state=state,
            i_update_insert=insert,
            i_update_touch=touch,
            i_update_mask=mask,
            i_update_data=data,
        )
        await self.tick()
        await self.drive(i_update_valid=0, i_update_insert=0, i_update_touch=0)
        while not self.get("o_update_ready"):
            await self.tick()

    async def lookup(
        self,
        address: int,
        exclude: int = 0,
        skip: bool = True,
        no_bank: bool = True,
    ) -> tuple[int, int, int]:
        """Issue one controller lookup and return (hit, way, state)."""
        while not self.get("o_req_ready"):
            await self.tick()
        await self.drive(
            i_req_valid=1,
            i_req_addr=address,
            i_req_exclude=exclude,
            i_req_skip_data_on_hit=int(skip),
            i_req_no_bank=int(no_bank),
            i_resp_ready=1,
        )
        await self.tick()
        await self.drive(i_req_valid=0)
        for _ in range(16):
            if self.get("o_resp_valid"):
                res = (
                    self.get("o_resp_hit"),
                    self.get("o_resp_way"),
                    self.get("o_resp_state"),
                )
                await self.tick()
                return res
            await self.tick()
        raise AssertionError("lookup response timed out")

    async def populate_two_sets(self, set0_state: int = 3) -> None:
        """Install four resident lines in set 0 and four in set 1 with NRU=0."""
        for way in range(self.ways):
            await self.write_line(
                self.addr(0, way + 1), way, state=set0_state, data=0x10 + way
            )
            await self.write_line(self.addr(1, way + 1), way, state=1, data=0x20 + way)

    async def set_history(self, hot: int) -> None:
        """Fill set 0 with old lines and hit only the ways in hot."""
        await self.reset()
        await self.populate_two_sets()
        for way in range(self.ways):
            if hot >> way & 1:
                assert await self.lookup(self.addr(0, way + 1)) == (1, way, 3)

    async def install(self, tag: int, touch: int) -> int:
        """Miss on a tag of set 0, fill the selected way and return it."""
        address = self.addr(0, tag)
        hit, way, _ = await self.lookup(address, skip=False, no_bank=False)
        assert hit == 0
        await self.write_line(address, way, insert=1, touch=touch)
        return way

    async def history(self) -> int:
        """Return set 0's NRU bits as a missing lookup reads them."""
        hit, _, _ = await self.lookup(self.addr(0, 99))
        assert hit == 0
        return self.get("nru_q")

    async def check_way_nru_is_one(self, set_idx: int, way: int) -> None:
        """Verify way's NRU bit in set_idx is 1 via external victim selection."""
        if way < self.ways - 1:
            other = way + 1
            exclude = 0xF ^ ((1 << way) | (1 << other))
            expected_victim = other
        else:
            # Way 0 was pre-touched to 1; when way 3 is also 1, fallback is 0.
            exclude = 0xF ^ ((1 << 0) | (1 << way))
            expected_victim = 0
        hit, victim, _ = await self.lookup(self.addr(set_idx, 9), exclude=exclude)
        assert hit == 0, f"expected miss in set {set_idx}"
        assert victim == expected_victim, (
            f"set {set_idx} way {way} load touch was dropped: "
            f"miss picked victim way {victim}, expected {expected_victim}"
        )


@cocotb.test()
async def insertion_order_ignores_idle_cycles(dut: Any) -> None:
    """Keep replacement choices and data identical when only idle gaps change."""
    traces: list[list[tuple[int, int, int]]] = []
    for padded in (False, True):
        arr = NruPortArray(dut)
        await arr.reset()
        await arr.drive(i_req_no_touch=1, i_req_data_if_hit=1)
        trace = []
        for index in range(1024):
            for _ in range((index * 5 + 3) % 19 if padded else 0):
                await arr.tick()
            address = arr.addr(index % arr.sets, 1 + index // arr.sets)
            hit, way, state = await arr.lookup(address)
            trace.append((hit, way, state))
            value = 0x13579BDF00000000 | index
            await arr.write_line(address, way, data=value, insert=1)
            assert await arr.lookup(address, skip=False, no_bank=False) == (
                1,
                way,
                3,
            )
            assert arr.get("o_resp_data") == value
        traces.append(trace)
    assert traces[0] == traces[1], "replacement choices depend on idle cycles"


@cocotb.test()
async def redundant_store_hit_does_not_drop_load_touch(dut: Any) -> None:
    """Keep concurrent load touch when a store hits an already-hot way."""
    arr = NruPortArray(dut)
    for way in range(arr.ways):
        await arr.reset()
        await arr.populate_two_sets(set0_state=3)
        # Touch set 0 way so its NRU bit is already 1 before the store hit.
        hit, hit_way, _ = await arr.lookup(arr.addr(0, way + 1))
        assert (hit, hit_way) == (1, way)
        # For way 3, pre-touch set 1 way 0 so way 3's NRU=1 forces fallback to 0.
        if way == arr.ways - 1:
            hit, hit_way, _ = await arr.lookup(arr.addr(1, 1))
            assert (hit, hit_way) == (1, 0)

        # Launch a Modified store hit to set 0 way and a hit-port load to set 1
        # way on the same cycle: the store reaches Reply (where plru_hit_q would
        # fire) on the exact cycle the load reaches stage 3 (o_hp_hit=1).
        assert arr.get("o_req_ready") == 1 and arr.get("o_hp_ready") == 1
        await arr.drive(
            i_req_valid=1,
            i_req_addr=arr.addr(0, way + 1),
            i_req_skip_data_on_hit=1,
            i_req_no_bank=1,
            i_resp_ready=1,
            i_hp_valid=1,
            i_hp_addr=arr.addr(1, way + 1),
        )
        await arr.tick()
        await arr.drive(i_req_valid=0, i_hp_valid=0)
        await arr.tick()
        # Cycle t+2: store hit is in Reply AND hit-port load is in stage 3.
        assert arr.get("o_resp_valid") == 1 and arr.get("o_resp_hit") == 1
        assert arr.get("o_resp_way") == way
        assert arr.get("o_hp_hit") == 1
        await arr.tick()

        await arr.check_way_nru_is_one(1, way)


@cocotb.test()
async def redundant_upgrade_insert_does_not_drop_load_touch(dut: Any) -> None:
    """Keep concurrent load touch when an S->M upgrade writes an already-hot way."""
    arr = NruPortArray(dut)
    for way in range(arr.ways):
        await arr.reset()
        await arr.populate_two_sets(set0_state=1)
        if way == arr.ways - 1:
            hit, hit_way, _ = await arr.lookup(arr.addr(1, 1))
            assert (hit, hit_way) == (1, 0)
        # Upgrade lookup hits set 0 way in Shared state, leaving o_resp_hit=1
        # and set 0 way's NRU bit set to 1.
        hit, hit_way, state = await arr.lookup(arr.addr(0, way + 1))
        assert (hit, hit_way, state) == (1, way, 1)

        # Launch hit-port load to set 1 way; two cycles later (stage 3) drive
        # the S->M upgrade update (i_update_insert=1, o_resp_hit=1 => promote).
        assert arr.get("o_hp_ready") == 1
        await arr.drive(i_hp_valid=1, i_hp_addr=arr.addr(1, way + 1))
        await arr.tick()
        await arr.drive(i_hp_valid=0)
        await arr.tick()
        assert arr.get("o_hp_hit") == 1 and arr.get("o_update_ready") == 1
        await arr.drive(
            i_update_valid=1,
            i_update_addr=arr.addr(0, way + 1),
            i_update_way=way,
            i_update_state=3,
            i_update_insert=1,
            i_update_touch=0,
            i_update_mask=0,
        )
        await arr.tick()
        await arr.drive(i_update_valid=0, i_update_insert=0)

        await arr.check_way_nru_is_one(1, way)


@cocotb.test()
async def promoted_full_set_clear_preserves_target_way_load_touch(dut: Any) -> None:
    """Keep target-way load touch free during a promoted full-set NRU clear."""
    arr = NruPortArray(dut)
    await arr.reset()
    await arr.populate_two_sets(set0_state=3)
    # Set all four NRU bits in set 0 so a miss arms nru_clear_q on victim way 0.
    for way in range(arr.ways):
        hit, hit_way, _ = await arr.lookup(arr.addr(0, way + 1))
        assert (hit, hit_way) == (1, way)
    hit, victim, _ = await arr.lookup(arr.addr(0, 9), skip=False, no_bank=False)
    assert (hit, victim) == (0, 0)

    # Launch hit-port load to set 1 way 0; two cycles later install set 0 way 0
    # with i_update_touch=1 (promoted). Ways 1..3 clear 1->0, while way 0 is a
    # no-op 1->1 and must leave way 0's NRU port free for set 1's load touch.
    assert arr.get("o_hp_ready") == 1
    await arr.drive(i_hp_valid=1, i_hp_addr=arr.addr(1, 1))
    await arr.tick()
    await arr.drive(i_hp_valid=0)
    await arr.tick()
    assert arr.get("o_hp_hit") == 1 and arr.get("o_update_ready") == 1
    await arr.drive(
        i_update_valid=1,
        i_update_addr=arr.addr(0, 9),
        i_update_way=0,
        i_update_state=1,
        i_update_insert=1,
        i_update_touch=1,
        i_update_mask=(1 << arr.line) - 1,
        i_update_data=0x99,
    )
    await arr.tick()
    await arr.drive(i_update_valid=0, i_update_insert=0, i_update_touch=0)
    while not arr.get("o_req_ready"):
        await arr.tick()

    # Set 1 way 0's load touch succeeded (victim is way 1, not way 0).
    await arr.check_way_nru_is_one(1, 0)
    # Set 0 ways 1..3 were still cleared to 0 while way 0 stayed 1 (victim is 1).
    hit, set0_victim, _ = await arr.lookup(arr.addr(0, 10))
    assert (hit, set0_victim) == (0, 1)


@cocotb.test()
async def promotion_after_hit_port_touch(dut: Any) -> None:
    """Count an intervening same-set hit when promoting the selected victim."""
    for hit_set in (0, 1):
        arr = NruPortArray(dut)
        await arr.reset()
        await arr.populate_two_sets()
        for way in (2, 3):
            assert await arr.lookup(arr.addr(0, way + 1)) == (1, way, 3)
        new = arr.addr(0, 9)
        assert await arr.lookup(new, skip=False, no_bank=False) == (0, 0, 3)
        assert arr.get("o_hp_ready")
        await arr.drive(i_hp_valid=1, i_hp_addr=arr.addr(hit_set, 2))
        await arr.tick()
        await arr.drive(i_hp_valid=0)
        await arr.tick()
        assert arr.get("o_hp_hit")
        await arr.tick()
        await arr.write_line(new, 0, insert=1, touch=1)
        # The new line must survive. Only a same-set hit clears ways 2 and 3.
        assert await arr.lookup(arr.addr(0, 10)) == (0, 1, 3)
        _, victim, _ = await arr.lookup(arr.addr(0, 10), exclude=0b1010)
        assert victim == (2 if hit_set == 0 else 0)


@cocotb.test()
async def last_cold_promotion_keeps_history(dut: Any) -> None:
    """Clear the other ways only when way 0 is the promoted last cold way."""
    arr = NruPortArray(dut)
    for way in range(arr.ways):
        others = 0xF ^ (1 << way)
        for touch, expected in ((1, 0xF if way else 0b0001), (0, others)):
            await arr.set_history(others)
            assert await arr.install(9, touch) == way
            assert await arr.history() == expected
            # With no hit-port traffic the next miss keeps the promoted line.
            if touch:
                assert await arr.install(10, touch=1) == (0 if way else 1)
                assert await arr.history() == (0b0001 if way else 0b0011)


@cocotb.test()
async def upgrade_promotion_keeps_history(dut: Any) -> None:
    """Keep the other ways when an upgrade promotes a resident line above way 0."""
    arr = NruPortArray(dut)
    for hot in (0b1110, 0b1111):
        for way in range(1, arr.ways):
            await arr.set_history(hot)
            address = arr.addr(0, way + 1)
            hit = await arr.lookup(address, skip=False, no_bank=False)
            assert hit == (1, way, 3)
            await arr.write_line(address, way, insert=1, touch=1)
            assert await arr.history() == hot, f"history {hot:04b}, way {way}"


@cocotb.test()
async def hit_port_touch_outside_controller_history(dut: Any) -> None:
    """Check the next miss after a touch that the controller's copy omits.

    Set 0 holds tags 1 to 4 with history 1100, and a miss on tag 9 selects way 0.
    A hit-port read of tag 2 writes way 1's bit on the lookup's read edge, the
    tag-selection edge or the insertion edge. The controller's copy omits that
    bit, so the promoted insertion clears nothing, the RAM holds 1111 and the
    next miss replaces tag 9. The same read of set 1 leaves way 1 the victim.
    """
    arr = NruPortArray(dut)
    new, later = arr.addr(0, 9), arr.addr(0, 10)

    async def hit_port_read(set_idx: int) -> None:
        """Read tag 2 on the hit port; it writes its bit two cycles later."""
        assert arr.get("o_hp_ready")
        await arr.drive(i_hp_valid=1, i_hp_addr=arr.addr(set_idx, 2))
        await arr.tick()
        await arr.drive(i_hp_valid=0)

    for edge in ("lookup read", "tag selection", "insertion"):
        for hit_set in (0, 1):
            where = f"set {hit_set} touch on the {edge} edge"
            await arr.set_history(0b1100)

            # Miss on tag 9. The request is accepted on the lookup's read edge
            # and the way is selected on the following edge.
            if edge != "insertion":
                await hit_port_read(hit_set)
                if edge == "lookup read":
                    await arr.tick()
            assert arr.get("o_req_ready")
            await arr.drive(
                i_req_valid=1,
                i_req_addr=new,
                i_req_skip_data_on_hit=0,
                i_req_no_bank=0,
                i_resp_ready=1,
            )
            assert arr.get("o_hp_hit") == (edge == "lookup read"), where
            await arr.tick()
            await arr.drive(i_req_valid=0)
            assert arr.get("o_hp_hit") == (edge == "tag selection"), where
            for _ in range(16):
                if arr.get("o_resp_valid"):
                    break
                await arr.tick()
            assert arr.get("o_resp_valid"), where
            assert (arr.get("o_resp_hit"), arr.get("o_resp_way")) == (0, 0), where
            await arr.tick()
            assert arr.get("nru_q") == 0b1100, where

            if edge == "insertion":
                await hit_port_read(hit_set)
                await arr.tick()
            assert arr.get("o_hp_hit") == (edge == "insertion"), where
            assert arr.get("o_update_ready"), where
            await arr.write_line(new, 0, insert=1, touch=1)
            # The controller's copy predicts way 1 as the next victim.
            assert arr.get("nru_q") == 0b1101, where

            # The next miss reads the RAM.
            victim = (0, 0, 3) if hit_set == 0 else (0, 1, 3)
            assert await arr.lookup(later, skip=False, no_bank=False) == victim, where
            assert arr.get("o_resp_addr") == (new if hit_set == 0 else arr.addr(0, 2))
            assert arr.get("nru_q") == (0b1111 if hit_set == 0 else 0b1101), where


@cocotb.test()
async def aliased_streams_keep_their_lines(dut: Any) -> None:
    """Let four streams reuse one set without replacing a line of the same pass.

    This holds from the first pass for histories 0000, 1110 and 1111, and from
    the second pass for every history.
    """
    arr = NruPortArray(dut)
    for hot in range(1 << arr.ways):
        await arr.set_history(hot)
        for tag in range(9, 25, 4):
            ways = [await arr.install(tag + i, touch=1) for i in range(arr.ways)]
            where = f"history {hot:04b}, tag {tag}: ways {ways}"
            if hot in (0b0000, 0b1110, 0b1111):
                assert ways == [0, 1, 2, 3], where
            elif tag > 9:
                assert len(set(ways)) == arr.ways, where


@cocotb.test()
async def evicting_lines_replace_every_old_line(dut: Any) -> None:
    """Check CACHE_EVICTING_LINES (cache_evict.h) for every history and fill mix."""
    arr = NruPortArray(dut)
    # Measure each fill, followed by the hit that cache_touch_line guarantees.
    step: dict[tuple[int, int], tuple[int, int]] = {}
    for hot in range(1 << arr.ways):
        for touch in (0, 1):
            await arr.set_history(hot)
            way = await arr.install(9, touch)
            assert await arr.lookup(arr.addr(0, 9)) == (1, way, 3)
            step[hot, touch] = way, await arr.history()
    surviving = {(hot, old) for hot in range(1 << arr.ways) for old in range(arr.ways)}
    fills = 0
    while surviving:
        fills += 1
        assert fills < 2 * arr.ways, f"An old line survives {fills - 1} fills"
        surviving = {
            (after, old)
            for hot, old in surviving
            for way, after in (step[hot, 0], step[hot, 1])
            if way != old
        }
    assert fills == 2 * arr.ways - 1
