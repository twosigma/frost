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

"""Replay the CPU's vector sectors with a sustained stream of congruent L1D loads."""

from typing import Any

import cocotb

from cocotb_tests.cache.test_coherence_line_client import LineCluster, Transfer
from cocotb_tests.cache.vector_store_retry import (
    A,
    COLD,
    SECTORS,
    X,
    StoreWatch,
    expected,
)

# First six VMU credits before L2 initialization finishes, then the next
# six and final three after responses free their IDs. Preserve the CPU's
# arrival spacing subject to the line client's actual backpressure.
ARRIVALS = (
    (
        6367,
        6368,
        6371,
        6372,
        6375,
        6376,
        8284,
        8285,
        8292,
        8293,
        8297,
        8298,
        8357,
        8358,
        8361,
    ),
    (
        6367,
        6368,
        6371,
        6372,
        6375,
        6376,
        8288,
        8289,
        8297,
        8298,
        8302,
        8303,
        8373,
        8374,
        8377,
    ),
)


async def exercise(dut: Any, phase: int | None) -> None:
    """Give one scalar refill back every eight clocks, then stop and drain."""
    b = LineCluster(dut)
    await b.reset()
    b.memory.update(
        {a: int.from_bytes(b"\xa5" * 64, "little") for a in range(A, X + 1, 64)}
    )
    b.ref.update(dict.fromkeys(range(A, X + 64), 0xA5))
    arrivals = ARRIVALS[int(dut.LINK_STAGES.value)]
    watch = StoreWatch(dut.home, dut.line_client, phase)
    tags = [b.home_alias(X, X + index * 0x80000) for index in range(1, 13)]
    assert tags[:4] == COLD and tags == sorted(tags)
    rotation = tags[4:]
    for addr in tags:
        b.memory[addr] = addr
    b.read_delay = 1
    issued = 0
    done = 0
    waiting: dict[int, int] = {}
    held: list[tuple[int, int, int, int]] = []
    next_release = 0
    first = 0
    stop = 0
    competing = 0
    cold_during_retry = 0
    for _ in range(32768):
        now = b.cycle
        if len(watch.accepted) == 15 and not first:
            first = now
        if first and not stop and (issued == 132 or now - first >= 8192):
            stop = now
        if stop and now - stop >= 4096:
            raise AssertionError(
                f"drain timeout {watch.attempts[:12]} {waiting} {watch.live}"
            )
        # Four L1D slots pin the set. Once X is offered, keep filling free
        # slots while the earlier responses arrive. Do not reuse a live ID.
        slot = next(
            (
                i
                for i in range(8)
                if i not in waiting and not (int(dut.hart.rd_valid_q.value) >> i & 1)
            ),
            None,
        )
        offer = slot is not None and not stop and (issued < 4 or bool(first))
        addr = COLD[issued] if issued < 4 else rotation[(issued - 4) % 8]
        n = len(watch.accepted)
        rid = 2 + n % 6
        send = n < 15 and now >= arrivals[n] and rid not in watch.live
        sector = A + 32 * n
        await b.set(
            i_read_valid=int(offer),
            i_read_ready=1,
            i_read_id=slot or 0,
            i_address=addr,
            i_read_size=3,
            i_read_tag=issued % 128,
            i_line_req_valid=int(send),
            i_line_req_write=1,
            i_line_req_addr=sector,
            i_line_req_data=expected(sector, 32),
            i_line_req_mask=0xFFFF_FFFF,
            i_line_req_id=rid,
        )
        watch.sample(now)
        if offer:
            assert slot is not None
            waiting[slot] = addr
            issued += 1
        if b.get("o_read_valid"):
            assert not b.get("o_read_error")
            assert waiting.pop(b.get("o_read_id")) == b.get("o_read_data")
            done += 1
            if watch.retry and X not in watch.updates:
                competing += 1
        if send and b.get("o_line_req_ready"):
            data = b.get("i_line_req_data")
            mask = b.get("i_line_req_mask")
            watch.accept(now, rid, sector, data, mask)
            # These manually interleaved requests also pass through the
            # line client's independent response and byte checks.
            assert rid not in b.live
            b.live[rid] = Transfer(
                rid, sector, data, mask, b.ref_bytes(sector, 32), now
            )
        if b.get("o_line_resp_valid"):
            watch.answer(b.get("o_line_resp_id"), b.get("o_line_resp_error"))
        # Only move unpublished memory replies. The cluster consumes one
        # entry per edge. A scalar release has priority on its scheduled edge.
        if phase is not None and watch.retry and not next_release:
            next_release = watch.retry + phase + 1
        if held:
            assert now - held[0][0] <= 1024, (
                f"undecided: X retry missing {watch.attempts[:8]}"
            )
            if next_release and now >= next_release:
                _, ident, data, address = held.pop(0)
                b.responses.insert(0, (now, ident, data, address))
                next_release = now + 8
        reads = len(b.memory_reads)
        await b.tick()
        if phase is not None and len(b.memory_reads) > reads:
            due, ident, data, address = b.responses[-1]
            assert due == now + 1
            if address in tags:
                if address in rotation and watch.retry and X not in watch.updates:
                    cold_during_retry += 1
                b.responses.pop()
                held.append((now, ident, data, address))
            elif A <= address < X:
                b.responses[-1] = (now + 9, ident, data, address)
        if stop and not waiting and not held and not b.responses and watch.drained():
            break
    else:
        raise AssertionError(f"timeout: {watch.attempts[:8]} {waiting} {watch.live}")
    await b.set(i_read_valid=0, i_line_req_valid=0, i_read_ready=0)
    watch.verify()
    assert not b.live and len(b.replies) == len(watch.answered)
    b.replies.clear()
    dut._log.info(
        "phase=%s loads=%d scalar completions=%d new cold reads before X=%d stop=%d drained=%d",
        phase,
        done - 4,
        competing,
        cold_during_retry,
        stop,
        b.cycle,
    )
    assert done == issued
    if phase is not None:
        assert competing and cold_during_retry, (
            "undecided: no concurrent scalar service"
        )
        assert watch.updates[X] < stop, "X serviced only after the burst stopped"
    assert await b.read(X) == 0xC7C6_C5C4_C3C2_C1C0
    for sector in [*SECTORS, X + 32]:
        assert await b.line_read(sector) == expected(sector, 32), hex(sector)
    assert b.cycle < 32768


@cocotb.test()
async def allocating_sector_under_load(dut: Any) -> None:
    """Run a control and sweep all scalar-return phases relative to a denied X."""
    for phase in (None, *range(8)):
        await exercise(dut, phase)
