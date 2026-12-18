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

"""Instruction ownership under independent writes, flags and completion."""

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge, Timer


@cocotb.test()
async def ordered_ownership(dut: Any) -> None:
    """Compare the real controller with a queue model, including simultaneous events."""
    Clock(dut.i_clk, 10, unit="ns").start()
    pins = (
        "allocate",
        "overlap",
        "rw_mask",
        "wr_mask",
        "query_overlap",
        "query_rw_mask",
        "query_wr_mask",
        "forward",
        "forward_addr",
        "reserve",
        "reserve_id",
        "write",
        "write_id",
        "finish",
        "finish_id",
        "flags_valid",
        "flags_id",
        "flags",
    )
    for pin in pins:
        getattr(dut, "i_" + pin).value = 0
    dut.i_rst.value = 1
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    rng = random.Random(156921)
    addr_rng = random.Random(156922)
    owners: list[dict[str, int] | None] = [None, None]
    head = tail = 0
    completes = blocked = full = simultaneous = 0
    for cycle in range(12000):
        reset = 6000 <= cycle < 6003
        dut.i_rst.value = reset
        overlap = int(rng.randrange(8) != 0)
        wr = 1 << rng.randrange(8)
        rw = wr | (1 << rng.randrange(8))
        events = {pin: 0 for pin in pins}
        events.update(
            overlap=overlap,
            wr_mask=wr,
            rw_mask=rw,
            query_overlap=overlap,
            query_wr_mask=wr,
            query_rw_mask=rw,
        )
        events["forward"] = rng.randrange(4)
        events["forward_addr"] = addr_rng.randrange(32)
        live = [i for i, owner in enumerate(owners) if owner is not None]
        for event in ("reserve", "write", "finish", "flags"):
            candidates = [
                i
                for i, candidate in enumerate(owners)
                if candidate is not None
                and (event != "reserve" or not candidate["finished"])
                and (event != "finish" or not candidate["finished"])
                and (event != "write" or candidate["pending"] > 0)
            ]
            if candidates and rng.randrange(3) != 0:
                owner_id = rng.choice(candidates)
                events["flags_valid" if event == "flags" else event] = 1
                events[event + "_id"] = owner_id
                if event == "flags":
                    events["flags"] = 1 << rng.randrange(5)
        owner = owners[head]
        done = bool(
            owner is not None
            and (owner["finished"] or events["finish"] and events["finish_id"] == head)
            and (
                owner["pending"] == 0
                or owner["pending"] == 1
                and events["write"]
                and events["write_id"] == head
            )
            and not (events["reserve"] and events["reserve_id"] == head)
        )
        retiring = bool(done and owner is not None and owner["finished"])
        ready = (owners[tail] is None or retiring and tail == head) and all(
            (
                not ((rw & owner["wr"]) | (wr & owner["rw"]))
                or events["forward"] >> k & 1
                and owner["finished"]
            )
            and overlap
            and owner["overlap"]
            for k, owner in enumerate(owners)
            if owner is not None and not (retiring and k == head)
        )
        events["allocate"] = int(ready and rng.randrange(3) != 0 and cycle < 11950)
        if reset:
            events = {pin: 0 for pin in pins}
        for pin, value in events.items():
            getattr(dut, "i_" + pin).value = value
        await Timer(1, unit="ns")
        if not reset:
            assert int(dut.o_ready.value) == int(ready)
            assert int(dut.o_allocate_id.value) == tail
            assert int(dut.o_busy.value) == bool(live)
            mask = 0
            rw_mask = 0
            for owner in owners:
                if owner is not None:
                    mask |= owner["wr"]
                    rw_mask |= owner["rw"]
            assert int(dut.o_wr_mask.value) == mask
            assert int(dut.o_rw_mask.value) == rw_mask
            forward_mask = 0
            for k, candidate in enumerate(owners):
                if (
                    candidate is not None
                    and not (retiring and k == head)
                    and candidate["finished"]
                    and candidate["overlap"]
                    and events["forward"] >> k & 1
                ):
                    forward_mask |= candidate["wr"]
            assert int(dut.o_forward_mask.value) == forward_mask
            assert int(dut.o_forward_hit.value) == (
                (forward_mask >> events["forward_addr"]) & 1
            )
            blocked += int(not ready)
            full += int(len(live) == 2)
        owner = owners[head]
        done_id = head
        flags = 0
        if done:
            assert owner is not None
            flags = owner["flags"] | (
                events["flags"]
                if events["flags_valid"] and events["flags_id"] == head
                else 0
            )
        if reset:
            owners = [None, None]
            head = tail = 0
            done = False
        else:
            for event, field, value in (
                ("reserve", "pending", 1),
                ("write", "pending", -1),
                ("finish", "finished", 1),
                ("flags", "flags", events["flags"]),
            ):
                if events["flags_valid" if event == "flags" else event]:
                    target = owners[events[event + "_id"]]
                    assert target is not None
                    if field == "pending":
                        target[field] += value
                    else:
                        target[field] |= value
            if done:
                owners[head] = None
                head ^= 1
                completes += 1
            if events["allocate"]:
                assert owners[tail] is None
                owners[tail] = dict(
                    rw=rw, wr=wr, overlap=overlap, pending=0, flags=0, finished=0
                )
                tail ^= 1
                simultaneous += int(done)
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert int(dut.o_done.value) == int(done), f"{cycle=} {events=} {owners=}"
        assert int(dut.o_flags_valid.value) == int(done and flags != 0)
        if done:
            assert int(dut.o_done_id.value) == done_id
            assert int(dut.o_flags.value) == flags
        await FallingEdge(dut.i_clk)
    assert completes > 1000 and blocked > 1000 and full > 1000 and simultaneous > 20
    dut._log.info(
        "Context queue: %d ordered completions, %d blocked admissions, %d full cycles, %d concurrent allocate/complete",
        completes,
        blocked,
        full,
        simultaneous,
    )
