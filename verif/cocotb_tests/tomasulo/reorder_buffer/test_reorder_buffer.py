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

"""Reorder buffer unit tests using ReorderBufferInterface and ReorderBufferModel.

Drive clocked requests while the clock is low; they take effect on the next
rising edge. Read settled registered outputs (count, empty, head_done) at
the following falling edge. Sample combinational handshakes and the
pre-update o_commit_comb bus immediately on RisingEdge, before state updates
settle. reset_dut returns at a falling edge, ready for the first request.

Run from the repository root with the pinned tools:
    ./scripts/frost.py cocotb reorder_buffer
"""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, FallingEdge, ClockCycles, Timer
from collections import deque
from collections.abc import Iterable
from typing import Any
import random

from config import MASK_VAL, MASK_XLEN, RVY

from .reorder_buffer_model import (
    ReorderBufferModel,
    AllocationRequest,
    FALLTHROUGH_LINK,
    CDBWrite,
    BranchUpdate,
    ExpectedCommit,
    REORDER_BUFFER_DEPTH,
    MASK64,
)
from .reorder_buffer_interface import (
    ReorderBufferInterface,
    read_commit_output,
    unpack_commit,
)
from .reorder_buffer_monitors import (
    CommitMonitor,
    StatusMonitor,
)


# =============================================================================
# Test Configuration
# =============================================================================

CLOCK_PERIOD_NS = 10
RESET_CYCLES = 5
RS_INT = 0
RS_MUL = 1
RS_MEM = 2
RS_FP = 3
PRIV_U = 0
PRIV_S = 1
PRIV_M = 3
EXC_INSTR_ACCESS_FAULT = 1
EXC_ILLEGAL_INSTR = 2
EXC_INSTR_PAGE_FAULT = 12
CSR_MSTATUS = 0x300
CSR_SSTATUS = 0x100
CSR_SATP = 0x180
CSR_SSCRATCH = 0x140
CSR_STIMECMP = 0x14D
CSR_MIE = 0x304
CSR_MENVCFG = 0x30A
CSR_SENVCFG = 0x10A


def log_random_seed() -> int:
    """Generate, log, and apply a random seed for reproducibility."""
    seed = random.getrandbits(32)
    random.seed(seed)
    cocotb.log.info(f"Random seed: {seed}")
    return seed


def sample_flush_phase(
    dut_if: ReorderBufferInterface,
) -> tuple[bool, bool, bool, bool]:
    """Snapshot the cycle-varying retirement and flush outputs."""
    return (
        dut_if.empty,
        dut_if.fence_class_flush_event,
        dut_if.translation_csr_commit_shadow,
        dut_if.fence_i_flush,
    )


# =============================================================================
# Test Setup Helpers
# =============================================================================


async def setup_test(dut: Any) -> tuple[ReorderBufferInterface, ReorderBufferModel]:
    """Start the clock, reset the DUT, and return (interface, model)."""
    dut_if = ReorderBufferInterface(dut)
    model = ReorderBufferModel()

    if RVY:
        dut.i_rvy_link_hi.value = 0
    Clock(dut_if.clock, CLOCK_PERIOD_NS, unit="ns").start()

    await dut_if.reset_dut(RESET_CYCLES)
    model.reset()

    return dut_if, model


def make_simple_alloc_request(
    pc: int,
    rd: int,
    is_fp: bool = False,
) -> AllocationRequest:
    """Create a simple allocation request for ALU instruction."""
    return AllocationRequest(
        pc=pc,
        dest_rf=1 if is_fp else 0,
        dest_reg=rd,
        dest_valid=rd != 0,  # x0 has no destination
    )


def make_branch_request(
    pc: int,
    predicted_taken: bool = False,
    predicted_target: int = 0,
    branch_target: int | None = None,
    is_jal: bool = False,
    is_jalr: bool = False,
    link_addr: int = FALLTHROUGH_LINK,
    is_call: bool = False,
    is_return: bool = False,
) -> AllocationRequest:
    """Create allocation request for branch/jump instruction."""
    actual_target = (
        predicted_target if (branch_target is None and is_jal) else (branch_target or 0)
    )
    return AllocationRequest(
        pc=pc,
        dest_rf=0,
        dest_reg=1 if (is_jal or is_jalr) else 0,  # rd=x1 for JAL/JALR
        dest_valid=is_jal or is_jalr,
        is_branch=True,
        predicted_taken=predicted_taken,
        predicted_target=predicted_target,
        branch_target=actual_target,
        is_call=is_call,
        is_return=is_return,
        is_jal=is_jal,
        is_jalr=is_jalr,
        link_addr=link_addr,
    )


def make_store_request(pc: int, is_fp: bool = False) -> AllocationRequest:
    """Create allocation request for store instruction."""
    return AllocationRequest(
        pc=pc,
        dest_rf=0,
        dest_reg=0,
        dest_valid=False,
        is_store=True,
        is_fp_store=is_fp,
    )


async def drive_dual_alloc(
    dut_if: ReorderBufferInterface,
    req_1: AllocationRequest,
    req_2: AllocationRequest,
) -> tuple[tuple[bool, int, bool], tuple[bool, int, bool]]:
    """Drive a slot-1/slot-2 allocation bundle and return both responses."""
    dut_if.drive_alloc_request(req_1)
    dut_if.drive_alloc_request_2(req_2)
    await RisingEdge(dut_if.clock)
    resp_1 = dut_if.read_alloc_response()
    resp_2 = dut_if.read_alloc_response_2()
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_requests()
    return resp_1, resp_2


async def drive_single_alloc(
    dut_if: ReorderBufferInterface,
    req: AllocationRequest,
) -> int:
    """Drive one accepted allocation and return its ROB tag."""
    dut_if.drive_alloc_request(req)
    await RisingEdge(dut_if.clock)
    ready, tag, full = dut_if.read_alloc_response()
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()
    assert ready and not full, "Directed allocation was unexpectedly rejected"
    return tag


# =============================================================================
# Directed Tests
# =============================================================================


@cocotb.test()
async def test_basic_allocation(dut: Any) -> None:
    """Allocate, complete over CDB, and check the commit."""
    cocotb.log.info("=== Test: Basic Allocation and Commit ===")

    dut_if, model = await setup_test(dut)

    commit_queue: deque[ExpectedCommit] = deque()
    commit_mon = CommitMonitor(dut, commit_queue)
    status_mon = StatusMonitor(dut)
    cocotb.start_soon(commit_mon.run())
    cocotb.start_soon(status_mon.run())

    # reset_dut returns at a falling edge, so the request can be driven now.
    req = make_simple_alloc_request(pc=0x1000, rd=5)
    dut_if.drive_alloc_request(req)
    model.allocate(req)

    await RisingEdge(dut_if.clock)
    # Combinational outputs are valid now.
    ready, tag, full = dut_if.read_alloc_response()
    assert ready, "alloc_ready should be True"
    assert tag == 0, "First allocation should get tag 0"

    # Registered outputs are read at the falling edge.
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()
    assert not dut_if.empty, "Should not be empty after allocation"
    assert dut_if.count == 1, "Count should be 1"
    assert dut_if.head_valid, "Head should be valid"
    assert not dut_if.head_done, "Head should not be done yet"

    cdb = CDBWrite(tag=0, value=0xDEADBEEF)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)

    # Queue the expected commit before the edge: the head CDB bypass lets the
    # entry commit on the same rising edge that registers done.
    expected = model.commit()
    commit_queue.append(expected)

    await RisingEdge(dut_if.clock)

    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)

    assert dut_if.empty, "Should be empty after commit"
    assert dut_if.count == 0, "Count should be 0"  # type: ignore[unreachable]
    await ClockCycles(dut_if.clock, 5)
    commit_mon.check_complete()
    status_mon.check_complete()

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_single_cycle_reset_during_traffic(dut: Any) -> None:
    """One reset cycle clears every entry's status bits and leaves the ROB usable.

    Reset lands with an allocation and a completion on the same edge. An
    exception bit and a done bit set before reset must not reach new entries.
    """
    dut_if, _ = await setup_test(dut)
    tags = [
        await drive_single_alloc(
            dut_if, make_simple_alloc_request(0x1000 + 4 * i, 5 + i)
        )
        for i in range(3)
    ]
    dut_if.drive_cdb_write(CDBWrite(tag=tags[1], value=1))
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.drive_cdb_write(CDBWrite(tag=tags[2], value=2, exception=True, exc_cause=2))
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    dut_if.drive_alloc_request(make_simple_alloc_request(0x2000, 9))
    dut_if.drive_cdb_write(CDBWrite(tag=tags[0], value=3))
    dut_if.reset_n.value = 0
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.reset_n.value = 1
    dut_if.clear_alloc_request()
    dut_if.clear_cdb_write()

    assert dut_if.empty and dut_if.count == 0
    assert int(dut.rob_valid.value) == 0
    assert int(dut.rob_done.value) == 0
    assert int(dut.rob_exception.value) == 0
    assert int(dut.rob_replay.value) == 0
    assert not dut_if.commit_valid

    tag = await drive_single_alloc(dut_if, make_simple_alloc_request(0x3000, 7))
    assert tag == 0
    assert not dut_if.head_done
    dut_if.drive_cdb_write(CDBWrite(tag=tag, value=4))
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()
    await ClockCycles(dut_if.clock, 3)
    await FallingEdge(dut_if.clock)
    assert dut_if.empty


@cocotb.test()
async def test_allocation_full(dut: Any) -> None:
    """Fill the buffer and check the full signal and alloc_ready."""
    cocotb.log.info("=== Test: Allocation Full ===")

    dut_if, model = await setup_test(dut)

    for i in range(REORDER_BUFFER_DEPTH):
        # Drive on falling edge
        await FallingEdge(dut_if.clock)
        req = make_simple_alloc_request(pc=0x1000 + i * 4, rd=(i % 31) + 1)
        dut_if.drive_alloc_request(req)
        tag = model.allocate(req)

        # Sample on rising edge
        await RisingEdge(dut_if.clock)
        assert tag == i, f"Expected tag {i}, got {tag}"

        # Clear on falling edge
        await FallingEdge(dut_if.clock)
        dut_if.clear_alloc_request()

    # Sample final state on rising edge
    await RisingEdge(dut_if.clock)

    assert dut_if.full, "Should be full after DEPTH allocations"
    assert dut_if.count == REORDER_BUFFER_DEPTH, (
        f"Count should be {REORDER_BUFFER_DEPTH}"
    )
    assert model.full, "Model should also be full"

    ready, _, full = dut_if.read_alloc_response()
    assert not ready, "alloc_ready should be false when full"
    assert full, "full signal should be true"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_slot2_dual_allocation_adjacent_tags(dut: Any) -> None:
    """Slot-1/slot-2 allocation writes adjacent entries and advances by 2."""
    cocotb.log.info("=== Test: Slot-2 Dual Allocation Adjacent Tags ===")

    dut_if, _ = await setup_test(dut)

    req_1 = make_simple_alloc_request(pc=0x1000, rd=5)
    req_2 = make_simple_alloc_request(pc=0x1004, rd=6)
    resp_1, resp_2 = await drive_dual_alloc(dut_if, req_1, req_2)

    ready_1, tag_1, full_1 = resp_1
    ready_2, tag_2, full_2 = resp_2
    assert ready_1 and not full_1, "Slot 1 should be ready"
    assert ready_2 and not full_2, "Slot 2 should be ready"
    assert tag_1 == 0, f"Slot 1 should allocate tag 0, got {tag_1}"
    assert tag_2 == 1, f"Slot 2 should allocate tag 1, got {tag_2}"
    assert dut_if.count == 2, (
        f"Dual allocation should leave count=2, got {dut_if.count}"
    )
    assert dut_if.head_tag == 0
    assert dut_if.tail_ptr & (REORDER_BUFFER_DEPTH - 1) == 2

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_six_bypass_reads_staged_alloc_wrap_and_stale_cdb(dut: Any) -> None:
    """The six done-repair reads keep allocation/CDB write priority across tag reuse.

    Values written by both allocation ports are read before and after the
    staged LVT update that follows allocation, rotating the six read addresses
    within one low clock phase. A bundle at tags 31 and 0 is then reallocated
    while a stale CDB write targets one of its tags in the same cycle, for
    every allocation-port and CDB-lane pairing: the allocation must win, and a
    later legal completion must land. No CDB write targets an entry in the
    cycle after its allocation, and no bundle holds more than one branch.
    """
    dut_if, _ = await setup_test(dut)
    dut.i_commit_hold.value = 1
    tag_mask = REORDER_BUFFER_DEPTH - 1

    async def check_queries(
        tags: tuple[int, ...], values: dict[int, int], context: str
    ) -> None:
        """Permute the complete query bundle without advancing the clock."""
        # Six 100ps settles fit inside the 5ns low phase. Every port reads
        # every supplied tag, without a clock edge or another LVT drain.
        assert len(tags) == 6
        for rotation in range(6):
            queries = tags[rotation:] + tags[:rotation]
            dut_if.set_bypass_tags(queries)
            await Timer(100, unit="ps")
            assert int(dut_if.clock.value) == 0, "Query sweep crossed a rising edge"
            expected = tuple(values[tag] for tag in queries)
            actual = dut_if.read_bypass_values()
            assert actual == expected, (
                f"{context}, rotation={rotation}, tags={queries}: "
                f"got {actual}, expected {expected}"
            )

    async def allocate_pair(
        requests: tuple[AllocationRequest, AllocationRequest],
    ) -> tuple[int, int]:
        """Allocate a legal adjacent pair and check both handshakes."""
        assert sum(req.is_branch for req in requests) <= 1
        responses = await drive_dual_alloc(dut_if, *requests)
        for ready, _, full in responses:
            assert ready and not full, "Bypass test allocation was rejected"
        tags = (responses[0][1], responses[1][1])
        assert tags[1] == ((tags[0] + 1) & tag_mask)
        return tags

    def link_pair(
        pc: int, jal_slot: int
    ) -> tuple[AllocationRequest, AllocationRequest]:
        """Pair one allocation-done JAL with one ordinary instruction."""
        requests = [
            make_simple_alloc_request(pc=pc, rd=5),
            make_simple_alloc_request(pc=pc + 4, rd=6),
        ]
        jal_pc = pc + 4 * jal_slot
        requests[jal_slot] = make_branch_request(
            pc=jal_pc,
            predicted_taken=True,
            predicted_target=jal_pc + 16,
            is_jal=True,
            link_addr=jal_pc + 4,
        )
        return requests[0], requests[1]

    async def flush_held_entries() -> None:
        """Free the held entries without resetting their value RAM contents."""
        dut_if.drive_full_flush()
        await dut_if.step()
        dut_if.clear_full_flush()
        assert dut_if.empty

    # Four older entries retain distinct values from both CDB banks while
    # the held commit port keeps the two fresh allocation entries observable.
    older_tags: list[int] = []
    for pair in range(2):
        older_tags.extend(
            await allocate_pair(
                (
                    make_simple_alloc_request(pc=0x4000 + 8 * pair, rd=7),
                    make_simple_alloc_request(pc=0x4004 + 8 * pair, rd=8),
                )
            )
        )
    await dut_if.step()  # Last allocation's drain edge: neither CDB is driven.
    values = {
        tag: 0xA123_4567_8900_0000 | (index + 1) * 0x1111
        for index, tag in enumerate(older_tags)
    }
    for first, second in (
        (older_tags[0], older_tags[1]),
        (older_tags[3], older_tags[2]),
    ):
        dut_if.drive_cdb_write(CDBWrite(tag=first, value=values[first]))
        dut_if.drive_cdb_write_2(CDBWrite(tag=second, value=values[second]))
        await dut_if.step()
        dut_if.clear_cdb_writes()

    for jal_slot in range(2):
        requests = link_pair(0x5000 + 0x100 * jal_slot, jal_slot)
        tags = await allocate_pair(requests)
        values.update(
            {
                tag: req.link_addr if req.is_jal else 0
                for tag, req in zip(tags, requests)
            }
        )
        queries = tags + tuple(older_tags)
        await check_queries(queries, values, f"fresh JAL slot {jal_slot + 1}")
        await dut_if.step()  # Drain with no completion to either allocated tag.
        await check_queries(queries, values, f"drained JAL slot {jal_slot + 1}")

    await flush_held_entries()

    # Retire two laps minus one entry, so tags 31 and 0 both hold old CDB
    # values and the next legal pair straddles 31 -> 0. Full flushes in the
    # subcases return the tail to this held head and leave the RAM contents.
    for sequence in range(2 * REORDER_BUFFER_DEPTH - 1):
        tag = await drive_single_alloc(
            dut_if, make_simple_alloc_request(pc=0x6000 + 4 * sequence, rd=9)
        )
        assert tag == (sequence & tag_mask)
        await dut_if.step()  # Allocation+1: deliberately no CDB completion.
        completion = CDBWrite(tag=tag, value=0xB000_0000_0000_0000 | sequence)
        if sequence & 1:
            dut_if.drive_cdb_write_2(completion)
        else:
            dut_if.drive_cdb_write(completion)
        await dut_if.step()  # Earliest completion is allocation+2.
        dut_if.clear_cdb_writes()
        dut.i_commit_hold.value = 0
        for _ in range(4):
            await dut_if.step()
            if dut_if.empty:
                break
        assert dut_if.empty, f"Failed to retire tag {tag} while advancing the ring"
        dut.i_commit_hold.value = 1

    assert dut_if.head_tag == tag_mask
    assert (dut_if.tail_ptr & tag_mask) == tag_mask

    for allocation_slot in range(2):
        for cdb_lane in range(2):
            case = 2 * allocation_slot + cdb_lane
            # Seed both reused tags with old, nonzero live-bank values.
            tags = await allocate_pair(
                (
                    make_simple_alloc_request(pc=0x7000 + 16 * case, rd=10),
                    make_simple_alloc_request(pc=0x7004 + 16 * case, rd=11),
                )
            )
            assert tags == (tag_mask, 0)
            await dut_if.step()
            old_values = {
                tags[0]: 0xC000_0000_0000_0000 | (case << 8) | 0x31,
                tags[1]: 0xD000_0000_0000_0000 | (case << 8) | 0x42,
            }
            dut_if.drive_cdb_write(CDBWrite(tag=tags[0], value=old_values[tags[0]]))
            dut_if.drive_cdb_write_2(CDBWrite(tag=tags[1], value=old_values[tags[1]]))
            await dut_if.step()
            dut_if.clear_cdb_writes()
            await check_queries(tags * 3, old_values, f"old values case {case}")
            await flush_held_entries()

            # Across four cases each allocation port collides with each CDB
            # lane; the collided entry is the JAL (nonzero value) in two cases
            # and the ordinary instruction (zero) in the other two.
            requests = link_pair(0x8000 + 0x100 * case, jal_slot=cdb_lane)
            stale = CDBWrite(
                tag=tags[allocation_slot], value=0xE000_0000_0000_0000 | case
            )
            if cdb_lane:
                dut_if.drive_cdb_write_2(stale)
            else:
                dut_if.drive_cdb_write(stale)
            reused_tags = await allocate_pair(requests)
            assert reused_tags == tags
            dut_if.clear_cdb_writes()  # Do not repeat the stale write on drain.
            new_values = {
                tag: req.link_addr if req.is_jal else 0
                for tag, req in zip(tags, requests)
            }
            await check_queries(tags * 3, new_values, f"collision case {case}")
            await dut_if.step()
            await check_queries(tags * 3, new_values, f"collision drain case {case}")

            # Only the ordinary instruction completes later (the JAL was done
            # at allocation), on the other CDB lane and after the staged LVT
            # update.
            plain_tag = tags[1 - cdb_lane]
            completion = CDBWrite(
                tag=plain_tag, value=0xF000_0000_0000_0000 | (case + 1)
            )
            if cdb_lane:
                dut_if.drive_cdb_write(completion)
            else:
                dut_if.drive_cdb_write_2(completion)
            await dut_if.step()
            dut_if.clear_cdb_writes()
            new_values[plain_tag] = completion.value
            await check_queries(tags * 3, new_values, f"later completion case {case}")
            await flush_held_entries()


@cocotb.test()
async def test_head_wait_fast_perf_classes_dual_lane(dut: Any) -> None:
    """Check that head-wait class events are cycle-exact for both allocation slots."""
    cocotb.log.info("=== Test: Head-Wait Fast Perf Classes Dual Lane ===")

    dut_if, _ = await setup_test(dut)
    wait_partitions = (
        "head_wait_int",
        "head_wait_branch",
        "head_wait_mul",
        "head_wait_mem_load",
        "head_wait_mem_store",
        "head_wait_mem_amo",
        "head_wait_fp",
    )

    # Positive classes: INT enters through slot 1 and MEM-load through slot 2.
    int_req = AllocationRequest(pc=0x1100, rs_type=RS_INT, dest_reg=3, dest_valid=True)
    load_req = AllocationRequest(pc=0x1104, rs_type=RS_MEM, dest_reg=4, dest_valid=True)
    (int_resp, load_resp) = await drive_dual_alloc(dut_if, int_req, load_req)
    int_ready, int_tag, _ = int_resp
    load_ready, _, _ = load_resp
    assert int_ready and load_ready

    events = dut_if.read_perf_events()
    assert events["head_wait_total"]
    assert events["head_wait_int"]
    assert sum(events[name] for name in wait_partitions) == 1

    # The same-cycle head CDB bypass suppresses the wait event before the
    # committing edge; the fast class must not add a register of latency.
    # Leave the staged-LVT drain window before injecting the synthetic result.
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.drive_cdb_write(CDBWrite(tag=int_tag, value=0x1234))
    await Timer(1, unit="ns")
    events = dut_if.read_perf_events()
    assert not events["head_wait_total"]
    assert not any(events[name] for name in wait_partitions)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    events = dut_if.read_perf_events()
    assert events["head_wait_total"]
    assert events["head_wait_mem_load"]
    assert sum(events[name] for name in wait_partitions) == 1

    # Full-flush suppression is combinational too, and creates an empty ROB
    # for the priority-exclusion half of the test.
    dut_if.drive_full_flush()
    await Timer(1, unit="ns")
    events = dut_if.read_perf_events()
    assert not events["head_wait_total"]
    assert not events["head_wait_mem_load"]
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_full_flush()
    assert dut_if.empty

    # The stored bits are final priority-resolved classes, not raw RS types:
    # a branch routed through RS_INT is Branch, and a store routed through
    # RS_MEM is MemStore. This also exercises both alloc lanes with exclusions.
    branch_req = AllocationRequest(pc=0x1200, rs_type=RS_INT, is_branch=True)
    store_req = AllocationRequest(pc=0x1204, rs_type=RS_MEM, is_store=True)
    (branch_resp, store_resp) = await drive_dual_alloc(dut_if, branch_req, store_req)
    branch_ready, branch_tag, _ = branch_resp
    store_ready, _, _ = store_resp
    assert branch_ready and store_ready

    events = dut_if.read_perf_events()
    assert events["head_wait_branch"]
    assert not events["head_wait_int"]
    assert sum(events[name] for name in wait_partitions) == 1

    dut_if.drive_branch_update(BranchUpdate(tag=branch_tag, taken=False, target=0))
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_branch_update()
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)

    events = dut_if.read_perf_events()
    assert events["head_wait_mem_store"]
    assert not events["head_wait_mem_load"]
    assert sum(events[name] for name in wait_partitions) == 1

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_slot2_allocation_blocked_by_full_for_2(dut: Any) -> None:
    """With one free ROB entry, slot 1 can allocate but slot 2 is blocked."""
    cocotb.log.info("=== Test: Slot-2 Allocation Blocked by full_for_2 ===")

    dut_if, _ = await setup_test(dut)

    for i in range(REORDER_BUFFER_DEPTH - 1):
        req = make_simple_alloc_request(pc=0x1000 + i * 4, rd=(i % 31) + 1)
        dut_if.drive_alloc_request(req)
        await RisingEdge(dut_if.clock)
        ready, tag, _ = dut_if.read_alloc_response()
        assert ready, f"Allocation {i} should be ready"
        assert tag == i, f"Allocation {i} expected tag {i}, got {tag}"
        await FallingEdge(dut_if.clock)
        dut_if.clear_alloc_request()

    assert dut_if.count == REORDER_BUFFER_DEPTH - 1
    assert dut_if.full_for_2, "ROB should report no room for a 2-wide bundle"
    assert not dut_if.full, "ROB should still have room for one slot"

    ready_2, _, full_2 = dut_if.read_alloc_response_2()
    assert not ready_2, "Slot 2 should report not-ready when full_for_2 is set"
    assert full_2, "Slot-2 full flag should be set"

    req_1 = make_simple_alloc_request(pc=0x2000, rd=3)
    dut_if.drive_alloc_request(req_1)
    await RisingEdge(dut_if.clock)
    ready_1, tag_1, full_1 = dut_if.read_alloc_response()
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    assert ready_1 and not full_1, "Slot 1 should still allocate the last entry"
    assert tag_1 == REORDER_BUFFER_DEPTH - 1
    assert dut_if.count == REORDER_BUFFER_DEPTH
    assert dut_if.full

    cocotb.log.info("=== Test Passed ===")  # type: ignore[unreachable]


@cocotb.test()
async def test_widen_commit_emits_slot2_commit(dut: Any) -> None:
    """Two completed ordinary head entries should retire together."""
    cocotb.log.info("=== Test: Widen Commit Emits Slot 2 Commit ===")

    dut_if, _ = await setup_test(dut)

    req_1 = make_simple_alloc_request(pc=0x1000, rd=5)
    req_2 = make_simple_alloc_request(pc=0x1004, rd=6)
    (_, tag_1, _), (_, tag_2, _) = await drive_dual_alloc(dut_if, req_1, req_2)

    dut_if.drive_cdb_write(CDBWrite(tag=tag_2, value=0x2222))
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()
    assert dut_if.count == 2, "Younger done entry should not commit before head"

    dut_if.drive_cdb_write(CDBWrite(tag=tag_1, value=0x1111))
    await RisingEdge(dut_if.clock)
    commit_1 = dut_if.read_commit()
    commit_2 = dut_if.read_commit_2()
    assert commit_1["valid"], "Slot 1 commit should fire"
    assert commit_2["valid"], "Slot 2 commit should fire"
    assert dut_if.commit_2_valid_raw, "Raw slot-2 commit valid should assert"
    assert commit_1["tag"] == tag_1
    assert commit_1["value"] == 0x1111
    assert commit_2["tag"] == tag_2
    assert commit_2["value"] == 0x2222
    assert commit_2["dest_valid"]
    assert commit_2["dest_reg"] == 6
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    assert dut_if.empty, "Both entries should retire in one cycle"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_widen_commit_ok_blocks_slot2_commit(dut: Any) -> None:
    """Back-pressure can retire slot 1 while holding slot 2 for the next cycle."""
    cocotb.log.info("=== Test: Widen Commit OK Blocks Slot 2 Commit ===")

    dut_if, _ = await setup_test(dut)

    req_1 = make_simple_alloc_request(pc=0x1000, rd=5)
    req_2 = make_simple_alloc_request(pc=0x1004, rd=6)
    (_, tag_1, _), (_, tag_2, _) = await drive_dual_alloc(dut_if, req_1, req_2)

    dut_if.drive_cdb_write(CDBWrite(tag=tag_2, value=0xBBBB))
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    dut_if.set_widen_commit_ok(False)
    dut_if.drive_cdb_write(CDBWrite(tag=tag_1, value=0xAAAA))
    await RisingEdge(dut_if.clock)
    commit_1 = dut_if.read_commit()
    commit_2 = dut_if.read_commit_2()
    assert commit_1["valid"], "Slot 1 should still commit"
    assert commit_1["tag"] == tag_1
    assert not commit_2["valid"], "Slot 2 should be held by widen back-pressure"
    assert not dut_if.commit_2_valid_raw
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()
    dut_if.set_widen_commit_ok(True)

    assert dut_if.count == 1
    assert dut_if.head_tag == tag_2

    await RisingEdge(dut_if.clock)
    commit = dut_if.read_commit()
    assert commit["valid"], "Held slot-2 entry should commit next"
    assert commit["tag"] == tag_2
    assert commit["value"] == 0xBBBB
    await FallingEdge(dut_if.clock)

    assert dut_if.empty

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
@cocotb.parametrize(head=[0, 1])
async def test_split_tag_misses_keep_the_next_checkpoint(dut: Any, head: int) -> None:
    """A late load must own both tag halves before its branch can retire with it."""
    port, _ = await setup_test(dut)
    pc = 0x8000_1000
    if head:
        assert await drive_single_alloc(port, make_simple_alloc_request(pc - 4, 7)) == 0
        await port.step()
        await port.cdb_write(CDBWrite(0, 42))
        assert port.empty

    # Exchange even and odd allocation banks. The load can bypass at the
    # head, while the following branch owns the checkpoint in either bank.
    load = make_simple_alloc_request(pc, 8)
    load.rs_type = RS_MEM
    branch = make_branch_request(pc + 4, branch_target=pc + 0x100)
    port.drive_checkpoint(6)
    first, second = await drive_dual_alloc(port, load, branch)
    port.clear_checkpoint()
    assert first == (True, head, False)
    assert second == (True, head + 1, False)
    for offset in range(2, 9):
        req = make_simple_alloc_request(pc + 4 * offset, 8 + offset)
        req.rs_type = RS_MUL if offset in (7, 8) else RS_INT
        assert await drive_single_alloc(port, req) == head + offset

    port.drive_branch_update(BranchUpdate(head + 1, False, pc + 0x100, False))
    await port.step()
    port.clear_branch_update()

    # A product and an integer result share a cycle. With five-bit tags
    # split after bit 2, only the product matches the low part and only
    # the integer result matches the high part. Both broadcasts are live.
    port.drive_cdb_write(CDBWrite(head + 8, 0x8765))
    port.drive_cdb_write_2(CDBWrite(head + 2, 0x2345))
    await RisingEdge(port.clock)
    assert not dut.o_commit_valid_raw.value
    slot2_on_miss = port.commit_2_valid_raw
    assert not slot2_on_miss
    assert not dut.o_commit_correct_branch_2_raw.value
    await FallingEdge(port.clock)
    port.clear_cdb_writes()
    assert not unpack_commit(int(dut.o_commit.value))["valid"]
    assert not unpack_commit(int(dut.o_commit_2.value))["valid"]
    assert port.head_tag == head and port.count == 9

    # A second product wins lane 0 and the real head returns on lane 1.
    port.drive_cdb_write(CDBWrite(head + 7, 0x7654))
    port.drive_cdb_write_2(CDBWrite(head, 0xFEDC_BA98_7654_3210))
    await RisingEdge(port.clock)
    assert dut.o_commit_valid_raw.value and port.commit_2_valid_raw
    assert dut.o_commit_correct_branch_2_raw.value
    await FallingEdge(port.clock)
    port.clear_cdb_writes()
    retired = unpack_commit(int(dut.o_commit.value))
    partner = unpack_commit(int(dut.o_commit_2.value))
    assert retired["valid"] and retired["tag"] == head
    assert retired["value"] == 0xFEDC_BA98_7654_3210
    assert partner["valid"] and partner["tag"] == head + 1
    assert partner["is_branch"] and not partner["misprediction"]
    assert partner["has_checkpoint"] and partner["checkpoint_id"] == 6
    assert port.head_tag == head + 2 and port.count == 7
    await port.step()
    younger = unpack_commit(int(dut.o_commit.value))
    assert younger["valid"] and younger["tag"] == head + 2
    assert younger["value"] == 0x2345
    assert not dut.o_commit_correct_branch_2_raw.value


@cocotb.test()
async def test_slot2_branch_checkpoint_metadata_and_no_widen_commit(dut: Any) -> None:
    """Slot-2 correct branch widen-commits; mispredicted still blocks.

    A correctly-predicted branch at head+1 retires as commit_2 with real
    branch/checkpoint metadata; a mispredicted branch at head+1 must still
    block widen commit and retire 1-wide at the head.
    """
    cocotb.log.info("=== Test: Slot-2 Branch Widen Commit / Metadata ===")

    dut_if, _ = await setup_test(dut)

    # --- Phase 1: correctly-predicted branch at head+1 dual-commits ---
    req_1 = make_simple_alloc_request(pc=0x1000, rd=5)
    req_2 = make_branch_request(
        pc=0x1004,
        predicted_taken=True,
        predicted_target=0x2400,
    )
    dut_if.drive_checkpoint(6)
    (_, tag_1, _), (_, tag_2, _) = await drive_dual_alloc(dut_if, req_1, req_2)
    dut_if.clear_checkpoint()

    update = BranchUpdate(tag=tag_2, taken=True, target=0x2400, mispredicted=False)
    dut_if.drive_branch_update(update)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_branch_update()

    dut_if.drive_cdb_write(CDBWrite(tag=tag_1, value=0x1234))
    await RisingEdge(dut_if.clock)
    commit_1 = dut_if.read_commit()
    commit_2 = dut_if.read_commit_2()
    assert commit_1["valid"] and commit_1["tag"] == tag_1
    assert commit_2["valid"], "Correct branch at head+1 should widen commit"
    assert commit_2["tag"] == tag_2
    assert commit_2["is_branch"]
    assert commit_2["has_checkpoint"]
    assert commit_2["checkpoint_id"] == 6
    assert commit_2["branch_taken"]
    assert commit_2["branch_target"] == 0x2400
    assert not commit_2["misprediction"]
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    assert dut_if.empty, "Both slots should have retired together"

    # --- Phase 2: mispredicted branch at head+1 still blocks widen commit ---
    req_3 = make_simple_alloc_request(pc=0x2000, rd=6)
    req_4 = make_branch_request(
        pc=0x2004,
        predicted_taken=True,
        predicted_target=0x3400,
    )
    dut_if.drive_checkpoint(3)
    (_, tag_3, _), (_, tag_4, _) = await drive_dual_alloc(dut_if, req_3, req_4)
    dut_if.clear_checkpoint()

    update = BranchUpdate(tag=tag_4, taken=False, target=0x3400, mispredicted=True)
    dut_if.drive_branch_update(update)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_branch_update()

    dut_if.drive_cdb_write(CDBWrite(tag=tag_3, value=0x5678))
    await RisingEdge(dut_if.clock)
    commit_1 = dut_if.read_commit()
    commit_2 = dut_if.read_commit_2()
    assert commit_1["valid"] and commit_1["tag"] == tag_3
    assert not commit_2["valid"], (
        "Mispredicted branch at head+1 must block widen commit"
    )
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    assert dut_if.count == 1
    assert dut_if.head_tag == tag_4

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_head_serial_instruction_blocks_widen_commit(dut: Any) -> None:
    """Serializing slot 1 can retire while a done slot 2 remains queued."""
    cocotb.log.info("=== Test: Head Serial Instruction Blocks Widen Commit ===")

    dut_if, _ = await setup_test(dut)

    req_1 = AllocationRequest(pc=0x1000, is_fence=True)
    req_2 = make_simple_alloc_request(pc=0x1004, rd=7)
    (_, tag_1, _), (_, tag_2, _) = await drive_dual_alloc(dut_if, req_1, req_2)

    dut_if.drive_cdb_write(CDBWrite(tag=tag_2, value=0x7777))
    await RisingEdge(dut_if.clock)
    commit_1 = dut_if.read_commit()
    commit_2 = dut_if.read_commit_2()
    assert commit_1["valid"], "FENCE should commit with SQ empty"
    assert commit_1["tag"] == tag_1
    assert commit_1["is_fence"]
    assert not commit_2["valid"], "Serial head should block widen commit"
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    assert dut_if.count == 1
    assert dut_if.head_tag == tag_2

    await RisingEdge(dut_if.clock)
    commit = dut_if.read_commit()
    assert commit["valid"]
    assert commit["tag"] == tag_2
    assert commit["value"] == 0x7777
    await FallingEdge(dut_if.clock)

    assert dut_if.empty

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_cdb_write(dut: Any) -> None:
    """Check that a CDB write marks the entry done with its value.

    Four entries are completed out of order and each is checked for done and
    value right after its CDB write, while it is still behind the head. The
    head entry commits as soon as it is marked done, so it is completed last.
    """
    cocotb.log.info("=== Test: CDB Write ===")

    dut_if, model = await setup_test(dut)

    tags = []
    for i in range(4):
        req = make_simple_alloc_request(pc=0x1000 + i * 4, rd=i + 1)
        dut_if.drive_alloc_request(req)
        tag = model.allocate(req)
        tags.append(tag)
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_alloc_request()

    # Entry 2 is not at the head: it becomes done but does not commit.
    cdb = CDBWrite(tag=2, value=0xAAAA)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)

    done = dut_if.entry_done(2)
    value = await dut_if.read_entry_value(2)
    assert done, "Entry 2 should be done after CDB write"
    assert value == 0xAAAA, f"Entry 2 value mismatch: {value:x}"

    dut_if.clear_cdb_write()

    cdb = CDBWrite(tag=3, value=0xBBBB)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)

    done = dut_if.entry_done(3)
    value = await dut_if.read_entry_value(3)
    assert done, "Entry 3 should be done after CDB write"
    assert value == 0xBBBB, f"Entry 3 value mismatch: {value:x}"

    dut_if.clear_cdb_write()

    cdb = CDBWrite(tag=1, value=0xCCCC)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)

    done = dut_if.entry_done(1)
    value = await dut_if.read_entry_value(1)
    assert done, "Entry 1 should be done after CDB write"
    assert value == 0xCCCC, f"Entry 1 value mismatch: {value:x}"

    dut_if.clear_cdb_write()

    assert dut_if.count == 4, "All 4 entries should still be in buffer"

    # Completing the head releases all four commits.
    cdb = CDBWrite(tag=0, value=0xDDDD)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await ClockCycles(dut_if.clock, 8)
    await FallingEdge(dut_if.clock)
    assert dut_if.empty, "Buffer should be empty after all commits"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_store_complete_marks_done(dut: Any) -> None:
    """Plain stores mark the ROB done directly without going through the CDB."""
    cocotb.log.info("=== Test: Direct Store Completion ===")

    dut_if, model = await setup_test(dut)

    req = make_store_request(pc=0x1800)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    assert dut_if.count == 1, "Should have 1 entry"
    assert int(dut.o_head_done.value) == 0, (
        "Store should not be done immediately after allocation"
    )

    dut_if.drive_store_complete(0)
    model.store_complete(0)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_store_complete()

    assert int(dut.o_head_done.value) == 1, (
        "Direct store completion should mark the head entry done"
    )

    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)

    assert int(dut.o_empty.value) == 1, "Store should commit once marked done"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_in_order_commit(dut: Any) -> None:
    """Complete three entries out of order and check that none commits early."""
    cocotb.log.info("=== Test: In-Order Commit ===")

    dut_if, model = await setup_test(dut)

    for i in range(3):
        req = make_simple_alloc_request(pc=0x1000 + i * 4, rd=i + 1)
        dut_if.drive_alloc_request(req)
        model.allocate(req)
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_alloc_request()

    assert dut_if.count == 3, "Should have 3 entries"

    cdb = CDBWrite(tag=2, value=0x3333)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    assert dut_if.count == 3, "No commit yet - entry 0 not done"

    cdb = CDBWrite(tag=1, value=0x2222)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    assert dut_if.count == 3, "Still no commit - entry 0 not done"

    cdb = CDBWrite(tag=0, value=0x1111)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await ClockCycles(dut_if.clock, 5)

    await FallingEdge(dut_if.clock)
    assert dut_if.empty, "Buffer should be empty after all commits"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_branch_resolution(dut: Any) -> None:
    """Check the next PC on both commit ports after a correct prediction."""
    from itertools import product

    dut_if, model = await setup_test(dut)
    monitor = CommitMonitor(dut, model.expected_commits)
    cocotb.start_soon(monitor.run(both_slots=True))

    # Both fall-through distances carry into the upper word.
    # The backward target keeps the original upper word.
    pc = 0x1_FFFF_FFFE
    target = pc - 34
    for second, taken, compressed in product((False, True), repeat=3):
        if second:
            # Keep the older result until the branch can retire beside it.
            dut.i_commit_hold.value = 1
            first = make_simple_alloc_request(pc=pc - 4, rd=5)
            tag = await drive_single_alloc(dut_if, first)
            assert model.allocate(first) == tag
            result = CDBWrite(tag=tag, value=0xABCD)
            dut_if.drive_cdb_write(result)
            model.cdb_write(result)

        req = AllocationRequest(
            pc=pc,
            is_branch=True,
            predicted_taken=taken,
            predicted_target=target,
            is_compressed=compressed,
        )
        branch = await drive_single_alloc(dut_if, req)
        assert model.allocate(req) == branch
        assert dut_if.count == model.count == (2 if second else 1)
        dut_if.clear_cdb_write()
        update = BranchUpdate(tag=branch, taken=taken, target=target)
        dut_if.drive_branch_update(update)
        model.branch_update(update)
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_branch_update()

        dut.i_commit_hold.value = 0
        if second:
            model.commit()
        expected = model.commit()
        next_pc = target if taken else pc + (2 if compressed else 4)
        assert expected.redirect_pc == next_pc
        await RisingEdge(dut_if.clock)
        assert dut_if.read_commit()["valid"]
        assert dut_if.read_commit_2()["valid"] == second
        resume = (
            dut.o_head_next_retired_next_pc if second else dut.o_head_retired_next_pc
        )
        assert int(resume.value) == next_pc
        await FallingEdge(dut_if.clock)
        assert dut_if.empty and model.empty
        monitor.check_complete()


@cocotb.test()
async def test_branch_misprediction(dut: Any) -> None:
    """Resolve a predicted-not-taken branch as taken and check the redirect."""
    cocotb.log.info("=== Test: Branch Misprediction ===")

    dut_if, model = await setup_test(dut)

    # Branch predicted not taken.
    req = make_branch_request(
        pc=0x1000,
        predicted_taken=False,
        predicted_target=0,
    )
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    assert dut_if.count == 1, "Should have 1 entry"

    # Resolve as taken to 0x2000: a misprediction.
    update = BranchUpdate(tag=0, taken=True, target=0x2000, mispredicted=True)
    dut_if.drive_branch_update(update)
    model.branch_update(update)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_branch_update()

    if model.can_commit():
        expected = model.commit()
        assert expected.misprediction, "Should be mispredicted"
        assert expected.redirect_pc == 0x2000, "Redirect should be to taken target"

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)

    assert dut_if.empty, "Buffer should be empty after branch commit"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_branch_misprediction_not_taken(dut: Any) -> None:
    """Resolve a predicted-taken branch as not taken.

    The redirect_pc must be the fall-through address pc+4.
    """
    cocotb.log.info("=== Test: Branch Misprediction Not-Taken ===")

    dut_if, model = await setup_test(dut)

    # Branch predicted taken to 0x2000.
    branch_pc = 0x1000
    req = make_branch_request(
        pc=branch_pc,
        predicted_taken=True,
        predicted_target=0x2000,
    )
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    # Resolve as not taken: a misprediction.
    update = BranchUpdate(tag=0, taken=False, target=0, mispredicted=True)
    dut_if.drive_branch_update(update)
    model.branch_update(update)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_branch_update()

    if model.can_commit():
        expected = model.commit()
        assert expected.misprediction, "Should be mispredicted"
        assert expected.redirect_pc == branch_pc + 4, (
            f"Redirect should be pc+4={branch_pc + 4:#x}, got {expected.redirect_pc:#x}"
        )

    # Poll for the DUT commit; it arrives within a few cycles.
    for _ in range(5):
        await RisingEdge(dut_if.clock)
        commit = dut_if.read_commit()
        if commit["valid"]:
            break
    assert commit["valid"], "Commit should have occurred"
    assert commit["misprediction"], "DUT should report misprediction"
    assert commit["redirect_pc"] == branch_pc + 4, (
        f"DUT redirect should be pc+4={branch_pc + 4:#x}, "
        f"got {commit['redirect_pc']:#x}"
    )

    await ClockCycles(dut_if.clock, 3)
    await FallingEdge(dut_if.clock)
    assert dut_if.empty, "Buffer should be empty after commit"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_xlen_wide_branch_metadata(dut: Any) -> None:
    """Preserve XLEN-wide PCs and branch targets through update and commit."""
    cocotb.log.info("=== Test: XLEN-Wide Branch Metadata ===")

    dut_if, model = await setup_test(dut)
    expected_commits: deque[ExpectedCommit] = deque()
    monitor = CommitMonitor(dut_if.dut, expected_commits)
    cocotb.start_soon(monitor.run())

    branch_pc = 0x1234_5678_8000_1000
    predicted_target = 0x2345_6789_8000_2000
    resolved_target = 0x3456_789A_8000_3000
    req = make_branch_request(
        pc=branch_pc,
        predicted_taken=False,
        predicted_target=predicted_target,
    )
    dut_if.drive_alloc_request(req)
    tag = model.allocate(req)
    assert tag is not None

    entry = model.entries[tag]
    assert entry.pc == (branch_pc & MASK_XLEN)
    assert entry.predicted_target == (predicted_target & MASK_XLEN)
    assert entry.pc >> 32, "RV64 model discarded the PC upper half"
    assert entry.predicted_target >> 32, (
        "RV64 model discarded the predicted-target upper half"
    )

    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    update = BranchUpdate(
        tag=tag,
        taken=True,
        target=resolved_target,
        mispredicted=True,
    )
    dut_if.drive_branch_update(update)
    model.branch_update(update)
    assert entry.branch_target == (resolved_target & MASK_XLEN)

    expected = model.commit()
    expected_commits.append(expected)
    assert expected.pc == (branch_pc & MASK_XLEN)
    assert expected.branch_target == (resolved_target & MASK_XLEN)
    assert expected.redirect_pc == (resolved_target & MASK_XLEN)
    assert expected.branch_target >> 32, (
        "RV64 model discarded the resolved-target upper half"
    )
    assert expected.redirect_pc >> 32, "RV64 model discarded the redirect-PC upper half"

    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_branch_update()

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)
    assert dut_if.empty, "Buffer should be empty after branch commit"
    monitor.check_complete()

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_commit_struct_with_monitor(dut: Any) -> None:
    """Check monitored fields when a taken prediction resolves not taken."""
    cocotb.log.info("=== Test: Commit Struct with Monitor ===")

    dut_if, model = await setup_test(dut)

    expected_commits: deque[ExpectedCommit] = deque()
    monitor = CommitMonitor(dut_if.dut, expected_commits)
    cocotb.start_soon(monitor.run())

    # Branch predicted taken to 0x2000.
    branch_pc = 0x1000
    req = make_branch_request(
        pc=branch_pc,
        predicted_taken=True,
        predicted_target=0x2000,
    )
    dut_if.drive_alloc_request(req)
    tag = model.allocate(req)
    assert tag is not None, "Allocation should succeed"
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    # Queue the expected commit before the branch update: the entry can
    # commit on the edge that resolves it.
    expected = ExpectedCommit(
        valid=True,
        tag=0,
        dest_rf=0,
        dest_reg=0,
        dest_valid=False,  # Branch has no destination
        value=0,
        is_store=False,
        is_fp_store=False,
        exception=False,
        pc=branch_pc,
        exc_cause=0,
        fp_flags=0,
        misprediction=True,
        has_checkpoint=False,
        checkpoint_id=0,
        redirect_pc=branch_pc + 4,  # Not-taken -> fall through to pc+4
        predicted_taken=True,
        branch_taken=False,
        branch_target=0,
        is_branch=True,
        is_csr=False,
        is_fence=False,
        is_fence_i=False,
        is_wfi=False,
        is_mret=False,
        is_amo=False,
        is_lr=False,
        is_sc=False,
    )
    expected_commits.append(expected)

    # Resolve as not taken: a misprediction.
    update = BranchUpdate(tag=tag, taken=False, target=0, mispredicted=True)
    dut_if.drive_branch_update(update)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_branch_update()

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)

    assert dut_if.empty, "Buffer should be empty after commit"
    monitor.check_complete()

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_mret_commit_struct_with_monitor(dut: Any) -> None:
    """Check MRET commit metadata and redirect_pc=mepc through the trap handshake."""
    cocotb.log.info("=== Test: MRET Commit Struct with Monitor ===")

    dut_if, model = await setup_test(dut)

    expected_commits: deque[ExpectedCommit] = deque()
    monitor = CommitMonitor(dut_if.dut, expected_commits)
    cocotb.start_soon(monitor.run())

    mret_pc = 0x80000100
    req = AllocationRequest(pc=mret_pc, is_mret=True)
    dut_if.drive_alloc_request(req)
    tag = model.allocate(req)
    assert tag is not None, "Allocation should succeed"
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    await RisingEdge(dut_if.clock)
    assert dut_if.mret_start, "mret_start should be asserted"

    mepc_value = 0x80001234
    dut_if.set_mepc(mepc_value)
    dut_if.set_mret_done(True)

    expected = ExpectedCommit(
        valid=True,
        tag=tag,
        dest_rf=0,
        dest_reg=0,
        dest_valid=False,  # MRET has no destination
        value=0,
        is_store=False,
        is_fp_store=False,
        exception=False,
        pc=mret_pc,
        exc_cause=0,
        fp_flags=0,
        misprediction=False,
        has_checkpoint=False,
        checkpoint_id=0,
        redirect_pc=mepc_value,  # MRET redirects to mepc
        is_csr=False,
        is_fence=False,
        is_fence_i=False,
        is_wfi=False,
        is_mret=True,
        is_amo=False,
        is_lr=False,
        is_sc=False,
    )
    expected_commits.append(expected)

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)

    dut_if.set_mret_done(False)

    assert dut_if.empty, "Buffer should be empty after commit"
    monitor.check_complete()

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fence_i_flush_pulse(dut: Any) -> None:
    """Check that FENCE.I commits and then pulses o_fence_i_flush for one cycle.

    FENCE.I waits for the SQ to drain and for the cache sync, then commits.
    """
    cocotb.log.info("=== Test: FENCE.I Flush Pulse ===")

    dut_if, model = await setup_test(dut)

    req = AllocationRequest(pc=0x1000, is_fence_i=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    # The SQ is empty by default, so nothing but the cache sync delays commit.
    assert not dut_if.fence_i_flush, "flush should not be asserted yet"

    # One cycle in SERIAL_FENCE_I_SYNC: the bench holds i_fence_i_sync_done
    # high, so the cache sync costs exactly one stall cycle.
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    assert not dut_if.fence_i_flush, "flush must wait for the cache sync"

    # Commit edge.
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)

    # fence_i_flush is registered and pulses the cycle after commit.
    await RisingEdge(dut_if.clock)
    assert dut_if.fence_i_flush, "fence_i_flush should be asserted after FENCE.I commit"

    await FallingEdge(dut_if.clock)  # type: ignore[unreachable]
    await RisingEdge(dut_if.clock)
    assert not dut_if.fence_i_flush, (
        "fence_i_flush should be deasserted after one cycle"
    )

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fence_i_sync_handshake(dut: Any) -> None:
    """FENCE.I holds commit in SERIAL_FENCE_I_SYNC until the cache sync.

    With i_fence_i_sync_done low, the serializer must raise
    o_fence_i_sync_req and stall commit indefinitely; raising done releases
    the commit and the flush pulse follows.
    """
    cocotb.log.info("=== Test: FENCE.I Sync Handshake ===")

    dut_if, model = await setup_test(dut)
    dut_if.set_fence_i_sync_done(False)

    req = AllocationRequest(pc=0x1000, is_fence_i=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    # The serializer enters the sync state and parks there: sync_req high,
    # no commit, no flush.
    seen_req = False
    for _ in range(5):
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        if dut_if.fence_i_sync_req:
            seen_req = True
            break
    assert seen_req, "o_fence_i_sync_req should rise for FENCE.I at head"

    for _ in range(8):
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        assert dut_if.fence_i_sync_req, "sync_req must hold while done is low"
        assert not dut_if.empty, "FENCE.I must not commit before the sync"
        assert not dut_if.fence_i_flush, "no flush before the sync completes"

    # Complete the sync: commit proceeds and the flush pulse follows.
    dut_if.set_fence_i_sync_done(True)
    for _ in range(5):
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        if dut_if.empty:
            break
    assert dut_if.empty, "FENCE.I should commit once the sync is done"
    assert not dut_if.fence_i_sync_req, "sync_req must drop after the sync"

    seen_flush = dut_if.fence_i_flush
    for _ in range(3):
        if seen_flush:
            break
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        seen_flush = dut_if.fence_i_flush
    assert seen_flush, "fence_i_flush should pulse after the synced commit"

    dut_if.set_fence_i_sync_done(True)  # restore the bench default

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_sfence_window_matches_sync_edges(dut: Any) -> None:
    """o_sfence_window rises and falls with SFENCE.VMA's sync request.

    A plain FENCE.I enters the same sync state but never opens the window.
    """
    dut_if, model = await setup_test(dut)
    dut_if.set_fence_i_sync_done(False)

    sfence = AllocationRequest(pc=0x1800, is_fence_i=True, is_sfence_vma=True)
    dut_if.drive_alloc_request(sfence)
    model.allocate(sfence)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    for _ in range(5):
        if dut_if.fence_i_sync_req:
            break
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
    sync_req = dut_if.fence_i_sync_req
    sfence_window = dut_if.sfence_window
    assert sync_req, "SFENCE.VMA did not enter the sync state"
    assert sfence_window, "SFENCE window must rise with the sync request"

    for _ in range(3):
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        sync_req = dut_if.fence_i_sync_req
        sfence_window = dut_if.sfence_window
        assert sync_req
        assert sfence_window

    dut_if.set_fence_i_sync_done(True)
    for _ in range(5):
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        sync_req = dut_if.fence_i_sync_req
        sfence_window = dut_if.sfence_window
        if not sync_req:
            break
    assert not sync_req, "sync request did not fall on completion"
    assert not sfence_window, "SFENCE window must fall on the same edge"

    # A plain FENCE.I uses the same serializer state but never invalidates TLBs.
    dut_if.set_fence_i_sync_done(False)
    fence_i = AllocationRequest(pc=0x1804, is_fence_i=True)
    dut_if.drive_alloc_request(fence_i)
    model.allocate(fence_i)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()
    for _ in range(5):
        if dut_if.fence_i_sync_req:
            break
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
    sync_req = dut_if.fence_i_sync_req
    sfence_window = dut_if.sfence_window
    assert sync_req, "plain FENCE.I did not enter the sync state"
    assert not sfence_window, "plain FENCE.I must not open the SFENCE window"

    dut_if.set_fence_i_sync_done(True)


@cocotb.test()
async def test_mret_handshake(dut: Any) -> None:
    """Check return type at start and the selected PC on an unflushed ack."""
    b, model = await setup_test(dut)
    model.mepc = 0x8000_1234
    model.sepc = 0x1_0000_1236
    model.dpc = 0xFFFF_FFFF_8000_1236
    b.set_mepc(model.mepc)
    dut.i_sepc.value = model.sepc
    dut.i_dpc.value = model.dpc

    for flush in (True, False):
        for kind, target in (
            ("MRET", model.mepc),
            ("SRET", model.sepc),
            ("DRET", model.dpc),
        ):
            req = AllocationRequest(
                pc=0x1000,
                is_mret=True,
                is_sret=kind == "SRET",
                is_dret=kind == "DRET",
            )
            dut.i_priv.value = 1 if req.is_sret else 3
            dut.i_debug_mode.value = req.is_dret
            model.sq_committed_empty = kind == "MRET"
            b.set_sq_committed_empty(model.sq_committed_empty)
            tag = await drive_single_alloc(b, req)
            assert tag == model.allocate(req)

            # SRET and DRET enter MRET_EXEC before the last store drains.
            # A request must still reach the trap unit after that edge.
            if not model.sq_committed_empty:
                await b.wait_rising()
                assert not b.mret_start and not b.commit_valid
                assert model.advance() is None
                await b.wait_falling()
                b.set_sq_committed_empty(True)
                model.sq_committed_empty = True
            await b.wait_rising()
            assert b.mret_start and not b.commit_valid
            assert bool(dut.o_mret_start_is_sret.value) == req.is_sret
            assert bool(dut.o_mret_start_is_dret.value) == req.is_dret
            assert model.advance() is None
            await b.wait_falling()

            # The CPU flushes with the ack. The isolated ROB can also
            # receive an ack alone, making the return packet observable.
            if flush:
                b.drive_full_flush()
            model.flush_all_active = flush
            b.set_mret_done(True)
            model.mret_done = True
            await b.wait_rising()
            packet = b.read_commit()
            expected = model.advance()
            assert not b.read_commit_2()["valid"]
            if flush:
                assert not packet["valid"] and expected is None
                assert model.flush_all() == 1
            else:
                assert packet["valid"] and packet["is_mret"] and packet["tag"] == tag
                assert packet["redirect_pc"] == target
                assert expected is not None and expected.is_mret
                assert expected.redirect_pc == target, (
                    kind,
                    expected.redirect_pc,
                    target,
                )
            await b.wait_falling()
            b.set_mret_done(False)
            b.clear_full_flush()
            model.mret_done = model.flush_all_active = False
            assert b.empty and model.empty


@cocotb.test()
async def test_flush_after_branch_retirement(dut: Any) -> None:
    """Recover one edge after a mispredicted JAL retires at every head tag."""
    b, model = await setup_test(dut)
    for tag in range(REORDER_BUFFER_DEPTH):
        pc = 0x1000 + 16 * tag
        branch = make_branch_request(pc, is_jal=True, branch_target=pc + 16)
        dut.i_commit_hold.value = 1
        assert await drive_single_alloc(b, branch) == model.allocate(branch) == tag
        # Include no wrong-path entries, one, and a wrap through tag zero.
        younger = min(tag, 2)
        for i in range(younger):
            req = make_simple_alloc_request(pc + 4 * (i + 1), rd=8 + i)
            assert await drive_single_alloc(b, req) == model.allocate(req)
        dut.i_commit_hold.value = 0
        await b.wait_rising()
        packet = b.read_commit()
        expected = model.commit()
        assert packet["valid"] and packet["tag"] == expected.tag == tag
        assert dut.o_commit_misprediction_raw.value and expected.misprediction
        assert packet["redirect_pc"] == expected.redirect_pc == pc + 16
        assert not b.read_commit_2()["valid"]
        await b.wait_falling()

        # The retiring branch's tag now names head - 1. Treating it as a
        # live branch at age 31 would leave a full window with no valid rows.
        next_tag = (tag + 1) % REORDER_BUFFER_DEPTH
        assert b.head_tag == model.head_idx == next_tag
        assert b.count == model.count == younger
        b.drive_partial_flush(tag)
        dut.i_flush_after_head_commit.value = 1
        model.flush_after_head_commit = True
        await b.wait_rising()
        assert not b.read_commit()["valid"] and not b.read_commit_2()["valid"]
        assert model.flush_partial(tag) == younger
        await b.wait_falling()
        b.clear_partial_flush()
        dut.i_flush_after_head_commit.value = 0
        model.flush_after_head_commit = False
        assert b.count == model.count == 0, (tag, b.count, model.count)
        assert b.empty and model.empty and not b.full and not model.full
        assert b.head_tag == model.tail_idx == next_tag
        assert b.head_ptr == b.tail_ptr == model.head_ptr == model.tail_ptr
        assert not any(e.valid for e in model.entries)

    # Same head and flush tag as the last cut, but this time tag 31
    # is a live branch at the tail of a full window. Keep every entry.
    last = REORDER_BUFFER_DEPTH - 1
    for i in range(last):
        req = make_simple_alloc_request(0x2000 + 4 * i, rd=8)
        assert await drive_single_alloc(b, req) == model.allocate(req) == i
    branch = make_branch_request(0x2000 + 4 * last)
    assert await drive_single_alloc(b, branch) == model.allocate(branch) == last
    assert b.head_tag == model.head_idx == 0 and b.full and model.full
    await b.partial_flush(last)
    assert model.flush_partial(last) == 0
    assert b.count == model.count == REORDER_BUFFER_DEPTH
    assert b.full and model.full and all(e.valid for e in model.entries)


@cocotb.test()
async def test_partial_flush(dut: Any) -> None:
    """Flush the entries younger than a branch and check the count."""
    cocotb.log.info("=== Test: Partial Flush ===")

    dut_if, model = await setup_test(dut)

    # Allocate 5 entries: A, B (branch), C, D, E
    for i in range(5):
        await FallingEdge(dut_if.clock)
        if i == 1:
            req = make_branch_request(pc=0x1000 + i * 4, predicted_taken=False)
        else:
            req = make_simple_alloc_request(pc=0x1000 + i * 4, rd=i + 1)
        dut_if.drive_alloc_request(req)
        model.allocate(req)
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_alloc_request()

    await RisingEdge(dut_if.clock)
    assert dut_if.count == 5, "Should have 5 entries"

    # Partial flush at tag 1 (the branch) invalidates entries 2, 3, 4.
    await dut_if.partial_flush(1)
    model.flush_partial(1)

    # The branch warning allows a late update on the edge after a flush.
    assert int(dut.dbg_flush_prev_cycle.value) == 1
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    assert int(dut.dbg_flush_prev_cycle.value) == 0, "branch warning still masked"

    assert dut_if.count == 2, f"Should have 2 entries after flush, got {dut_if.count}"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_partial_flush_wrapped(dut: Any) -> None:
    """Partial flush with wrapped pointers, where flush_tag < head_idx.

    The age computation has to use mod-depth arithmetic for this case.
    """
    cocotb.log.info("=== Test: Partial Flush Wrapped ===")

    dut_if, model = await setup_test(dut)

    # Step 1: allocate and commit 30 entries to advance head_ptr to 30.
    for i in range(30):
        req = make_simple_alloc_request(pc=0x1000 + i * 4, rd=(i % 31) + 1)
        dut_if.drive_alloc_request(req)
        model.allocate(req)
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_alloc_request()

    for i in range(30):
        cdb = CDBWrite(tag=i, value=0x1000 + i)
        dut_if.drive_cdb_write(cdb)
        model.cdb_write(cdb)
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_cdb_write()

    for _ in range(30):
        while model.can_commit():
            model.commit()
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)

    assert dut_if.empty, "Buffer should be empty after all commits"

    # Step 2: allocate 8 entries at indices 30, 31, 0, 1, 2, 3, 4, 5.
    allocated_tags = []
    for i in range(8):
        req = make_simple_alloc_request(pc=0x2000 + i * 4, rd=(i % 31) + 1)
        if i == 2:
            # Tag 0, the first entry past the wrap, is the branch.
            req = make_branch_request(pc=0x2000 + i * 4, predicted_taken=False)
        dut_if.drive_alloc_request(req)
        tag = model.allocate(req)
        allocated_tags.append(tag)
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_alloc_request()

    assert allocated_tags == [30, 31, 0, 1, 2, 3, 4, 5], f"Tags: {allocated_tags}"
    assert dut_if.count == 8, f"Should have 8 entries, got {dut_if.count}"

    # head_idx = 30, tail_idx = 6
    cocotb.log.info(
        f"Before flush: head_ptr={dut_if.head_ptr}, tail_ptr={dut_if.tail_ptr}"
    )

    # Step 3: partial flush at tag 0, the branch. This is the wrap case,
    # flush_tag (0) < head_idx (30). Entries 1..5 are flushed; 30, 31 and 0
    # remain.
    await dut_if.partial_flush(0)
    model.flush_partial(0)

    await RisingEdge(dut_if.clock)

    cocotb.log.info(
        f"After flush: head_ptr={dut_if.head_ptr}, tail_ptr={dut_if.tail_ptr}"
    )
    cocotb.log.info(f"Count: {dut_if.count}")

    assert dut_if.count == 3, f"Should have 3 entries after flush, got {dut_if.count}"

    assert dut_if.head_ptr == model.head_ptr, "Head pointer mismatch"
    assert dut_if.tail_ptr == model.tail_ptr, "Tail pointer mismatch"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_full_flush(dut: Any) -> None:
    """Full flush empties a buffer holding eight entries."""
    cocotb.log.info("=== Test: Full Flush ===")

    dut_if, model = await setup_test(dut)

    for i in range(8):
        await FallingEdge(dut_if.clock)
        req = make_simple_alloc_request(pc=0x1000 + i * 4, rd=(i % 31) + 1)
        dut_if.drive_alloc_request(req)
        model.allocate(req)
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_alloc_request()

    await RisingEdge(dut_if.clock)
    assert dut_if.count == 8, "Should have 8 entries"

    await dut_if.full_flush()
    model.flush_all()

    # The branch warning allows a late update on the edge after a flush.
    assert int(dut.dbg_flush_prev_cycle.value) == 1
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    assert int(dut.dbg_flush_prev_cycle.value) == 0, "branch warning still masked"

    assert dut_if.empty, "Should be empty after full flush"
    assert dut_if.count == 0, "Count should be 0"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_jal_done_at_allocation(dut: Any) -> None:
    """JAL is marked done at allocation; its value is the link address."""
    cocotb.log.info("=== Test: JAL Done at Allocation ===")

    dut_if, model = await setup_test(dut)

    req = make_branch_request(
        pc=0x1000,
        is_jal=True,
        link_addr=0x1004,  # PC + 4
        predicted_taken=True,
        predicted_target=0x2000,
    )
    dut_if.drive_alloc_request(req)
    model.allocate(req)

    await RisingEdge(dut_if.clock)

    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    # The JAL may already have committed, so head_done is only checked while
    # the entry is still present.
    if not dut_if.empty:
        assert dut_if.head_done, "JAL should be done after allocation"

    if model.can_commit():
        expected = model.commit()
        assert expected.value == 0x1004, "Value should be link address"

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)

    assert dut_if.empty, "Buffer should be empty after JAL commit"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_jal_call_commit_metadata(dut: Any) -> None:
    """JAL call metadata (is_call, is_jal, link value) reaches the commit bus."""
    cocotb.log.info("=== Test: JAL Call Commit Metadata ===")

    dut_if, model = await setup_test(dut)

    expected_commits: deque[ExpectedCommit] = deque()
    monitor = CommitMonitor(dut_if.dut, expected_commits)
    cocotb.start_soon(monitor.run())

    jal_pc = 0x1800
    target = 0x2400
    link_addr = jal_pc + 4
    req = make_branch_request(
        pc=jal_pc,
        predicted_taken=True,
        predicted_target=target,
        branch_target=target,
        is_jal=True,
        link_addr=link_addr,
        is_call=True,
    )
    dut_if.drive_alloc_request(req)
    tag = model.allocate(req)
    assert tag is not None
    expected_commits.append(
        ExpectedCommit(
            tag=tag,
            dest_reg=1,
            dest_valid=True,
            value=link_addr,
            pc=jal_pc,
            predicted_taken=True,
            branch_taken=True,
            redirect_pc=target,
            branch_target=target,
            is_branch=True,
            is_call=True,
            is_jal=True,
        )
    )

    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)

    assert dut_if.empty, "Buffer should be empty after JAL call commit"
    monitor.check_complete()

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_wfi_stall(dut: Any) -> None:
    """WFI stalls at the head until an interrupt is pending."""
    cocotb.log.info("=== Test: WFI Stall ===")

    dut_if, model = await setup_test(dut)

    await FallingEdge(dut_if.clock)
    req = AllocationRequest(pc=0x1000, is_wfi=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)

    await RisingEdge(dut_if.clock)

    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    # WFI is marked done at allocation; the stall is in the commit gate.
    await RisingEdge(dut_if.clock)
    assert dut_if.head_done, "WFI should be marked done"

    await FallingEdge(dut_if.clock)
    dut_if.set_interrupt_pending(False)
    model.interrupt_pending = False

    await ClockCycles(dut_if.clock, 5)
    await RisingEdge(dut_if.clock)
    assert not dut_if.empty, "Should still have WFI (stalled)"

    await FallingEdge(dut_if.clock)
    dut_if.set_interrupt_pending(True)
    model.interrupt_pending = True

    await RisingEdge(dut_if.clock)
    await RisingEdge(dut_if.clock)
    assert dut_if.empty, "WFI should have committed"

    cocotb.log.info("=== Test Passed ===")  # type: ignore[unreachable]


@cocotb.test()
async def test_wfi_wake_belongs_to_waiting_head(dut: Any) -> None:
    """A held wake survives until retirement, but cannot wake another WFI."""
    b, m = await setup_test(dut)

    async def edge(
        *, hold: bool = False, irq: bool = False, retire: bool = False
    ) -> None:
        m.commit_hold = hold
        m.interrupt_pending = irq
        dut.i_commit_hold.value = int(hold)
        b.set_interrupt_pending(irq)
        await b.wait_rising()
        packet = b.read_commit()
        assert packet["valid"] == retire, packet
        assert m.can_commit() == retire, (packet, m.serial_state)
        expected = m.advance()
        if retire:
            assert expected is not None and expected.is_wfi
            assert (packet["tag"], packet["pc"]) == (expected.tag, expected.pc)
        else:
            assert expected is None
        await b.wait_falling()

    for i, action in enumerate(("retire", "flush", "reuse")):
        req = AllocationRequest(pc=0x1100 + 4 * i, is_wfi=True)
        assert await drive_single_alloc(b, req) == m.allocate(req)
        # A pulse before IDLE can enter WAIT grants no credit.
        await edge(hold=True, irq=True)
        await edge()
        await edge()
        if action == "reuse":
            # The full flush recycled the tag. Only a fresh wake can retire it.
            await edge(irq=True, retire=True)
            break
        await edge(hold=True, irq=True)
        await edge(hold=True)
        if action == "retire":
            await edge(retire=True)
        else:
            b.drive_full_flush()
            await b.step()
            b.clear_full_flush()
            assert m.flush_all() == 1
            dut.i_commit_hold.value = 0
            m.commit_hold = False
    assert b.empty and m.empty


@cocotb.test()
async def test_fence_wait_sq(dut: Any) -> None:
    """FENCE stalls at the head until i_sq_committed_empty is high."""
    cocotb.log.info("=== Test: FENCE Wait SQ ===")

    dut_if, model = await setup_test(dut)

    await FallingEdge(dut_if.clock)
    req = AllocationRequest(pc=0x1000, is_fence=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    # Committed stores pending: the FENCE stalls.
    dut_if.set_sq_committed_empty(False)
    model.sq_committed_empty = False

    await ClockCycles(dut_if.clock, 3)
    await RisingEdge(dut_if.clock)
    assert not dut_if.empty, "FENCE should stall waiting for committed_empty"

    await FallingEdge(dut_if.clock)
    dut_if.set_sq_committed_empty(True)
    model.sq_committed_empty = True

    await RisingEdge(dut_if.clock)
    await RisingEdge(dut_if.clock)

    assert dut_if.empty, "FENCE should have committed"

    cocotb.log.info("=== Test Passed ===")  # type: ignore[unreachable]


@cocotb.test()
async def test_csr_serialization(dut: Any) -> None:
    """A held CSR retries once and retires with its original access and operand."""
    b, m = await setup_test(dut)
    monitor = CommitMonitor(dut, m.expected_commits)
    cocotb.start_soon(monitor.run(both_slots=True))

    # rd, address, dispatch op, operand from the INT shim. For CSRRS,
    # rs1 selects write intent even if its register holds zero.
    cases = (
        (5, 0x340, 0b001, 0x12345678),  # CSRRW
        (0, CSR_SSCRATCH, 0b011, 0x8000000000000042),  # CSRRC
        (0, 0x340, 0b101, 31),  # CSRRWI
        (0, CSR_SSCRATCH, 0b010, 0),  # CSRRS with rs1 != x0
        (0, CSR_SSCRATCH, 0b000, 0),  # CSRRS with rs1 = x0
    )
    for index, (rd, addr, op, operand) in enumerate(cases):
        req = AllocationRequest(
            pc=0x1000 + 4 * index,
            dest_reg=rd,
            dest_valid=rd != 0,
            is_csr=True,
            csr_addr=addr,
            csr_write_intent=bool(op & 3),
            csr_op=op,
            csr_write_data=operand if op & 4 else 0,
        )
        tag = await drive_single_alloc(b, req)
        assert tag == m.allocate(req)
        cdb = CDBWrite(tag=tag, value=operand)
        b.drive_cdb_write(cdb)
        await b.step()
        b.clear_cdb_write()
        m.cdb_write(cdb)

        # Block the first done pulse. Only the retry may retire.
        for cycle in range(8):
            m.commit_hold = cycle == 4
            m.csr_done = cycle in (4, 6)
            dut.i_commit_hold.value = int(m.commit_hold)
            b.set_csr_done(m.csr_done)
            expected = m.advance()
            if expected is not None:
                assert expected.is_csr and expected.tag == tag
                assert expected.csr_addr == addr and expected.csr_op == op
                assert expected.value == operand
            await b.wait_rising()
            assert b.csr_start == (cycle in (0, 5)), cycle
            assert b.read_commit()["valid"] == (expected is not None) == (cycle == 6)
            await b.wait_falling()
        monitor.check_complete()
        assert b.empty and m.empty and m.total_commits == index + 1


@cocotb.test()
async def test_translation_csr_done_is_held_until_sq_drain(dut: Any) -> None:
    """A translation CSR keeps its one-cycle done pulse until the SQ drains.

    o_fence_class_flush_event follows retirement by one cycle and
    o_fence_i_flush by two, so the registered commit bus writes csr_file
    before the refetch begins.
    """
    dut_if, model = await setup_test(dut)
    dut_if.set_sq_committed_empty(False)
    model.sq_committed_empty = False

    req = AllocationRequest(
        pc=0x1100,
        dest_reg=5,
        dest_valid=True,
        is_csr=True,
        # A read-only satp access still takes the translation drain: csr_file
        # writes its commit port for every CSR op, so the conservative flush
        # is kept for satp regardless of write intent.
        csr_write_intent=False,
        csr_addr=CSR_SATP,
        csr_op=0b000,  # csrr: dispatch clears [1:0] of a CSR with no write intent
    )
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    cdb = CDBWrite(tag=0, value=0)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    assert dut_if.csr_start, "translation CSR did not start at the ready head"

    # Enter CSR_EXEC, then pulse done for one cycle as cpu_ooo's csr_done_q
    # does. CSR_TRANSLATION_DRAIN must remember it until the SQ drains.
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.set_csr_done(True)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.set_csr_done(False)

    for _ in range(3):
        assert not dut_if.empty, "translation CSR retired before the SQ drained"
        assert not dut.o_commit_valid_raw.value
        assert not dut_if.fence_class_flush_event
        assert not dut_if.translation_csr_commit_shadow
        assert not dut_if.fence_i_flush
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)

    dut_if.set_sq_committed_empty(True)
    model.sq_committed_empty = True
    dut.i_commit_hold.value = 1
    for _ in range(2):
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        assert not dut_if.empty, "retire hold did not pin the translation CSR"
        assert not dut_if.fence_class_flush_event
        assert not dut_if.translation_csr_commit_shadow
        assert not dut_if.fence_i_flush

    dut.i_commit_hold.value = 0
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)

    empty, event, shadow, flush = sample_flush_phase(dut_if)
    assert empty, "translation CSR did not retire when the SQ drained"
    assert event
    assert shadow
    assert not flush

    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    empty, event, shadow, flush = sample_flush_phase(dut_if)
    assert empty
    assert not event
    assert not shadow
    assert flush

    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    assert not dut_if.fence_class_flush_event
    assert not dut_if.translation_csr_commit_shadow
    assert not dut_if.fence_i_flush


@cocotb.test()
async def test_writing_status_csrs_wait_for_sq(dut: Any) -> None:
    """Writing mstatus or sstatus uses the translation-CSR drain path."""
    dut_if, _model = await setup_test(dut)

    for case_index, csr_addr in enumerate((CSR_MSTATUS, CSR_SSTATUS)):
        dut_if.set_sq_committed_empty(False)
        tag = await drive_single_alloc(
            dut_if,
            AllocationRequest(
                pc=0x1200 + 4 * case_index,
                dest_reg=6,
                dest_valid=True,
                is_csr=True,
                csr_write_intent=True,
                csr_addr=csr_addr,
                csr_op=0b001,
            ),
        )

        dut_if.drive_cdb_write(CDBWrite(tag=tag, value=0))
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_cdb_write()
        assert dut_if.csr_start, f"CSR 0x{csr_addr:03x} did not start"

        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.set_csr_done(True)
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.set_csr_done(False)

        empty, event, _shadow, _flush = sample_flush_phase(dut_if)
        assert not empty, f"CSR 0x{csr_addr:03x} bypassed the SQ drain"
        assert not event
        dut_if.set_sq_committed_empty(True)
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        empty, event, shadow, _flush = sample_flush_phase(dut_if)
        assert empty
        assert event
        assert shadow

        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        assert dut_if.fence_i_flush
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        assert not dut_if.fence_i_flush


@cocotb.test()
async def test_nontranslation_csrs_do_not_wait_for_sq(dut: Any) -> None:
    """Ordinary CSRs, including envcfg in either slot, retire without SQ drain."""
    dut_if, _model = await setup_test(dut)
    dut_if.set_sq_committed_empty(False)

    cases = (
        (CSR_MSTATUS, False, 0b000, False),  # csrr
        (CSR_MIE, True, 0b001, False),
        (CSR_MENVCFG, True, 0b001, False),
        (CSR_SENVCFG, True, 0b001, False),
        (CSR_MENVCFG, True, 0b001, True),
        (CSR_SENVCFG, True, 0b001, True),
    )
    for case_index, (csr_addr, write_intent, csr_op, second_slot) in enumerate(cases):
        request = AllocationRequest(
            pc=0x1300 + 8 * case_index + 4,
            dest_reg=7,
            dest_valid=True,
            is_csr=True,
            csr_write_intent=write_intent,
            csr_addr=csr_addr,
            csr_op=csr_op,
        )
        if second_slot:
            older, younger = await drive_dual_alloc(
                dut_if,
                make_simple_alloc_request(pc=request.pc - 4, rd=6),
                request,
            )
            assert older[0] and younger[0] and not older[2] and not younger[2]
            tag = younger[1]
            dut_if.drive_cdb_write(CDBWrite(tag=older[1], value=0))
            await RisingEdge(dut_if.clock)
            await FallingEdge(dut_if.clock)
            dut_if.clear_cdb_write()
        else:
            tag = await drive_single_alloc(dut_if, request)

        dut_if.drive_cdb_write(CDBWrite(tag=tag, value=0))
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_cdb_write()
        assert dut_if.csr_start, f"CSR 0x{csr_addr:03x} did not start"

        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.set_csr_done(True)
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.set_csr_done(False)

        assert dut_if.empty, f"CSR 0x{csr_addr:03x} incorrectly waited for the SQ"
        for _ in range(2):
            assert not dut_if.fence_class_flush_event
            assert not dut_if.translation_csr_commit_shadow
            assert not dut_if.fence_i_flush
            await RisingEdge(dut_if.clock)
            await FallingEdge(dut_if.clock)

        assert not dut_if.fence_class_flush_event
        assert not dut_if.translation_csr_commit_shadow
        assert not dut_if.fence_i_flush


@cocotb.test()
@cocotb.parametrize(scenario=["fault_lane0", "fault_lane1", "redirect", "reset"])
async def test_two_lane_recovery_at_wrap(dut: Any, scenario: str) -> None:
    """A memory fault beside a result is precise only on the surviving path."""
    port, _ = await setup_test(dut)
    pc = 0xFFFF_FFFF_8000_0000
    fault_address = 0xFFFF_FFC0_0000_2000
    product = (0xF123_4567_89AB_CDEF * 13) & MASK64
    branch = scenario == "redirect"
    reset = scenario == "reset"

    async def edge(*expected: tuple[int, int, int]) -> None:
        """Check both the retiring edge and the following registered packets."""
        await RisingEdge(port.clock)
        packets = (port.read_commit(), port.read_commit_2())
        assert bool(dut.o_commit_valid_raw.value) == bool(expected)
        assert port.commit_2_valid_raw == (len(expected) == 2)
        for index, packet in enumerate(packets):
            assert packet["valid"] == (index < len(expected)), (scenario, packet)
            if packet["valid"]:
                tag, address, value = expected[index]
                assert (packet["tag"], packet["pc"]) == (tag, address)
                if branch and address == pc + 4:
                    assert packet["is_branch"] and packet["misprediction"]
                    assert packet["early_recovered"] and packet["redirect_pc"] == target
                    assert not dut.o_commit_misprediction_raw.value
                else:
                    assert packet["dest_valid"] and packet["dest_reg"] == 9
                    assert packet["value"] == value
        await FallingEdge(port.clock)
        for packet, bus in zip(packets, (dut.o_commit, dut.o_commit_2), strict=True):
            registered = unpack_commit(int(bus.value))
            assert registered["valid"] == packet["valid"]
            if packet["valid"]:
                assert registered == packet
        port.clear_cdb_writes()

    # Advance the head to 31 with a stream of same-register writes. Complete
    # pairs in reverse lane order, then leave one entry to retire alone.
    for tag in range(0, 30, 2):
        base = pc - 4 * (31 - tag)
        await drive_dual_alloc(
            port,
            make_simple_alloc_request(base, 9),
            make_simple_alloc_request(base + 4, 9),
        )
        await port.step()
        port.drive_cdb_write(CDBWrite(tag + 1, tag + 101))
        port.drive_cdb_write_2(CDBWrite(tag, tag + 100))
        await edge((tag, base, tag + 100), (tag + 1, base + 4, tag + 101))
    assert await drive_single_alloc(port, make_simple_alloc_request(pc - 4, 9)) == 30
    await port.step()
    port.drive_cdb_write(CDBWrite(30, 130))
    await edge((30, pc - 4, 130))
    assert port.empty and port.head_tag == 31

    # MUL beats MEM and MEM beats ALU. Select the peer so a real arbiter
    # can put the fault in each of the two lane positions.
    fault_first = scenario == "fault_lane0"
    first = make_simple_alloc_request(pc, 9)
    first.rs_type = RS_INT if fault_first else RS_MUL
    result = 0x8000_0000_0000_0001 if fault_first else product
    target = pc + 0x100
    fault_tag = 1 if branch else 0
    fault = make_simple_alloc_request(pc + 4 * (fault_tag + 1), 9)
    fault.rs_type = RS_MEM
    if branch:
        port.drive_checkpoint(0)
    _, second = await drive_dual_alloc(
        port,
        first,
        make_branch_request(pc + 4, branch_target=target) if branch else fault,
    )
    port.clear_checkpoint()
    assert second == (True, 0, False)
    await drive_dual_alloc(
        port,
        fault if branch else make_simple_alloc_request(pc + 8, 9),
        make_simple_alloc_request(pc + 12, 9),
    )
    await edge()
    if branch:
        port.drive_branch_update(BranchUpdate(0, True, target, mispredicted=True))
    else:
        port.drive_cdb_write(CDBWrite(1, 0xBAD1))
        port.drive_cdb_write_2(CDBWrite(2, 0xBAD2))
    await edge()
    port.clear_branch_update()
    success = CDBWrite(31, result)
    failure = CDBWrite(fault_tag, fault_address, exception=True, exc_cause=13)
    port.drive_cdb_write(failure if fault_first else success)
    port.drive_cdb_write_2(success if fault_first else failure)
    if branch:
        # Restore first, then cut the ROB while a wrong-path ALU completes.
        dut.i_early_recovery_en.value = 1
        dut.i_early_recovery_tag.value = 0
        await edge()
        dut.i_early_recovery_en.value = 0
        port.drive_partial_flush(0)
        port.drive_cdb_write(CDBWrite(2, 0xBAD2))
        await edge()
        port.clear_partial_flush()
        assert port.count == 2 and not port.trap_pending
        await edge((31, pc, result))
        await edge((0, pc + 4, 0))
        assert port.empty
    else:
        await edge((31, pc, result))
        assert port.count == 3 and port.head_tag == 0
        for _ in range(3):
            assert port.trap_pending and (port.trap_pc, port.trap_cause) == (pc + 4, 13)
            assert int(dut.o_trap_value.value) == fault_address
            await edge()
        if reset:
            dut.i_rst_n.value = 0
            await edge()
            dut.i_rst_n.value = 1
        else:
            port.set_trap_taken(True)
            port.drive_full_flush()
            await edge()
            port.clear_full_flush()
            port.set_trap_taken(False)
    assert port.empty and not port.trap_pending

    # Reallocate both discarded destinations. No stale exception or ready
    # bit may escape while waiting for their replacements.
    start = 1 if branch else 0
    await drive_dual_alloc(
        port,
        make_simple_alloc_request(target, 9),
        make_simple_alloc_request(target + 4, 9),
    )
    await edge()
    assert not port.entry_done(start) and not port.entry_done(start + 1)
    assert not port.trap_pending
    port.drive_cdb_write(CDBWrite(start, 3))
    port.drive_cdb_write_2(CDBWrite(start + 1, 5))
    await edge((start, target, 3), (start + 1, target + 4, 5))
    await edge()
    assert port.empty and not port.trap_pending


@cocotb.test()
async def test_exception_handling(dut: Any) -> None:
    """An exceptional completion at the head raises trap_pending with pc and cause."""
    cocotb.log.info("=== Test: Exception Handling ===")

    dut_if, model = await setup_test(dut)

    await FallingEdge(dut_if.clock)
    req = make_simple_alloc_request(pc=0x1000, rd=1)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    cdb = CDBWrite(tag=0, value=0, exception=True, exc_cause=4)  # Load addr misalign
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await RisingEdge(dut_if.clock)
    assert dut_if.trap_pending, "Should signal trap pending"
    assert dut_if.trap_pc == 0x1000, "Trap PC should match instruction PC"
    assert dut_if.trap_cause == 4, "Trap cause should match"

    await FallingEdge(dut_if.clock)
    dut_if.set_trap_taken(True)
    model.trap_taken = True

    await RisingEdge(dut_if.clock)
    await RisingEdge(dut_if.clock)

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_alloc_priv_fault_survives_nonexception_cdb(dut: Any) -> None:
    """A normal completion cannot erase an allocation-time privilege fault."""
    dut_if, model = await setup_test(dut)

    dut.i_priv.value = PRIV_U
    dut.i_priv_is_u.value = 1
    req = AllocationRequest(
        pc=0x2100,
        dest_reg=5,
        dest_valid=True,
        is_csr=True,
        csr_addr=CSR_MSTATUS,
    )
    tag = await drive_single_alloc(dut_if, req)
    model_tag = model.allocate(req, exception=True, exc_cause=EXC_ILLEGAL_INSTR)
    assert tag == model_tag

    # Change the live privilege after allocation to prove the fault was
    # captured at allocation rather than recomputed at the head. In the
    # integrated core a privilege change would flush this entry; only the
    # standalone unit can be driven this way.
    dut.i_priv.value = PRIV_M
    dut.i_priv_is_u.value = 0

    cdb = CDBWrite(tag=tag, value=0x1234)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    assert model.entries[tag].exception
    assert model.entries[tag].exc_cause == EXC_ILLEGAL_INSTR
    await RisingEdge(dut_if.clock)
    assert dut_if.trap_pending, "Allocation-time privilege fault was erased by CDB"
    assert not dut_if.csr_start, "Faulting CSR must not start serialization"
    assert dut_if.trap_pc == req.pc
    assert dut_if.trap_cause == EXC_ILLEGAL_INSTR


@cocotb.test()
async def test_counter_user_alias_allocation_masks(dut: Any) -> None:
    """Check CY, TM, IR, HPM permissions and access to zero-only aliases."""
    await _check_counter_user_alias_masks(dut, range(11), range(11, 32))


async def _check_counter_user_alias_masks(
    dut: Any, counters: Iterable[int], zero_only: Iterable[int]
) -> None:
    dut_if, _ = await setup_test(dut)
    for counter in counters:
        for priv in (0, 1, 3):
            for blocked, write_intent in ((False, False), (True, False), (False, True)):
                await dut_if.reset_dut(RESET_CYCLES)
                dut.i_priv.value = priv
                dut.i_priv_is_u.value = int(priv == PRIV_U)
                permission_fault = blocked and priv != PRIV_M
                dut.i_counter_blocked.value = (1 << counter) if permission_fault else 0
                req = AllocationRequest(
                    pc=0x2100,
                    dest_reg=5,
                    dest_valid=True,
                    is_csr=True,
                    csr_addr=0xC00 + counter,
                    csr_write_intent=write_intent,
                    csr_op=1 if write_intent else 0,
                )
                tag = await drive_single_alloc(dut_if, req)
                dut_if.drive_cdb_write(CDBWrite(tag=tag, value=0))
                await RisingEdge(dut_if.clock)
                await FallingEdge(dut_if.clock)
                dut_if.clear_cdb_write()
                fault = permission_fault or write_intent
                assert dut_if.trap_pending == fault, (
                    counter,
                    priv,
                    blocked,
                    write_intent,
                )
                assert dut_if.csr_start == (not fault), (
                    counter,
                    priv,
                    blocked,
                    write_intent,
                )
                if fault:
                    assert dut_if.trap_cause == EXC_ILLEGAL_INSTR
                    assert dut_if.trap_pc == req.pc

    for counter in zero_only:
        for priv in (0, 1, 3):
            for write_intent in (False, True):
                await dut_if.reset_dut(RESET_CYCLES)
                dut.i_priv.value = priv
                dut.i_priv_is_u.value = int(priv == PRIV_U)
                dut.i_counter_blocked.value = 0
                req = AllocationRequest(
                    pc=0x2180,
                    dest_reg=5,
                    dest_valid=True,
                    is_csr=True,
                    csr_addr=0xC00 + counter,
                    csr_write_intent=write_intent,
                    csr_op=1 if write_intent else 0,
                )
                tag = await drive_single_alloc(dut_if, req)
                dut_if.drive_cdb_write(CDBWrite(tag=tag, value=0))
                await RisingEdge(dut_if.clock)
                await FallingEdge(dut_if.clock)
                dut_if.clear_cdb_write()
                fault = priv != PRIV_M or write_intent
                assert dut_if.trap_pending == fault, (counter, priv, write_intent)
                assert dut_if.csr_start == (not fault), (counter, priv, write_intent)
                if fault:
                    assert dut_if.trap_cause == EXC_ILLEGAL_INSTR
                    assert dut_if.trap_pc == req.pc


@cocotb.test()
async def test_stimecmp_allocation_permission(dut: Any) -> None:
    """Only blocked stimecmp accesses capture an allocation-time fault."""
    dut_if, _ = await setup_test(dut)
    for addr, blocked in (
        (CSR_STIMECMP, True),
        (CSR_STIMECMP, False),
        (CSR_SSCRATCH, True),
    ):
        await dut_if.reset_dut(RESET_CYCLES)
        dut.i_priv.value = PRIV_S
        dut.i_stimecmp_blocked.value = int(blocked)
        read_insn = (addr << 20) | 0x22F3  # csrrs x5, csr, x0
        req = AllocationRequest(
            pc=0x21C0,
            dest_reg=5,
            dest_valid=True,
            is_csr=True,
            csr_addr=addr,
            csr_op=2,
            insn_bits=read_insn,
        )
        tag = await drive_single_alloc(dut_if, req)
        # The standalone ROB must use the permission from the allocation edge.
        dut.i_stimecmp_blocked.value = 0
        dut_if.drive_cdb_write(CDBWrite(tag=tag, value=0))
        await dut_if.step()
        dut_if.clear_cdb_write()

        fault = addr == CSR_STIMECMP and blocked
        assert dut_if.trap_pending == fault, (addr, blocked)
        assert dut_if.csr_start == (not fault), (addr, blocked)
        if fault:
            assert dut_if.trap_cause == EXC_ILLEGAL_INSTR
            assert dut_if.trap_pc == req.pc
            assert int(dut.o_trap_insn.value) == read_insn


@cocotb.test()
async def test_rv64_counter_high_halves_are_absent(dut: Any) -> None:
    """RV32 upper-half addresses trap even for reads at machine privilege."""
    dut_if, _ = await setup_test(dut)
    # User aliases include timeh. There is no mtimeh CSR in the machine bank.
    for base, indices in (
        (0xC80, range(32)),
        (0xB80, (0, *range(2, 32))),
        (0x720, range(3, 32)),  # mhpmevent3h through mhpmevent31h
    ):
        for index in indices:
            await dut_if.reset_dut(RESET_CYCLES)
            dut.i_priv.value = PRIV_M
            dut.i_priv_is_u.value = 0
            dut.i_counter_blocked.value = 0
            addr = base + index
            req = AllocationRequest(
                pc=0x2180,
                dest_reg=5,
                dest_valid=True,
                is_csr=True,
                csr_addr=addr,
                csr_write_intent=False,
                csr_op=0,
            )
            tag = await drive_single_alloc(dut_if, req)
            dut_if.drive_cdb_write(CDBWrite(tag=tag, value=0))
            await RisingEdge(dut_if.clock)
            await FallingEdge(dut_if.clock)
            dut_if.clear_cdb_write()
            assert dut_if.trap_pending and not dut_if.csr_start, hex(addr)
            assert dut_if.trap_cause == EXC_ILLEGAL_INSTR, hex(addr)
            assert dut_if.trap_pc == req.pc, hex(addr)


@cocotb.test()
async def test_scountovf_allocation_legality(dut: Any) -> None:
    """Sscofpmf scountovf (0xDA0) is an S-level read-only CSR: U and writes trap."""
    dut_if, _ = await setup_test(dut)
    for priv in (0, 1, 3):
        for write_intent in (False, True):
            await dut_if.reset_dut(RESET_CYCLES)
            dut.i_priv.value = priv
            dut.i_priv_is_u.value = int(priv == PRIV_U)
            dut.i_counter_blocked.value = 0
            req = AllocationRequest(
                pc=0x2200,
                dest_reg=6,
                dest_valid=True,
                is_csr=True,
                csr_addr=0xDA0,
                csr_write_intent=write_intent,
                csr_op=1 if write_intent else 0,
            )
            tag = await drive_single_alloc(dut_if, req)
            dut_if.drive_cdb_write(CDBWrite(tag=tag, value=0))
            await RisingEdge(dut_if.clock)
            await FallingEdge(dut_if.clock)
            dut_if.clear_cdb_write()
            fault = priv == PRIV_U or write_intent
            assert dut_if.trap_pending == fault, (priv, write_intent)
            assert dut_if.csr_start == (not fault), (priv, write_intent)
            if fault:
                assert dut_if.trap_cause == EXC_ILLEGAL_INSTR


@cocotb.test()
async def test_fetch_fault_replaces_alloc_illegal_cause(dut: Any) -> None:
    """A fetch fault's completion replaces the IllegalInstr cause of its garbage decode.

    A fetch-fault pseudo-op carries the faulting fetch's bytes, and they can
    decode as a CSR access. Here they name CSR 0x000, which does not exist,
    so allocation records IllegalInstr. The INT ALU shim then completes the
    entry with the fetch fault (access fault 1 on one CDB lane, page fault 12
    on the other), which the privileged spec ranks above illegal-instruction,
    and the trap must report the fetch fault and its address.
    """
    dut_if, model = await setup_test(dut)

    for lane, cause in ((0, EXC_INSTR_ACCESS_FAULT), (1, EXC_INSTR_PAGE_FAULT)):
        # A 4-byte instruction straddling a page boundary: the fault address
        # is the second page.
        pc = 0x2FFE + 0x1000 * lane
        fault_addr = pc + 2
        req = AllocationRequest(
            pc=pc,
            rs_type=RS_INT,
            is_csr=True,
            csr_addr=0x000,
            csr_op=0b001,
            csr_write_intent=True,
        )
        tag = await drive_single_alloc(dut_if, req)
        assert model.allocate(req, exception=True, exc_cause=EXC_ILLEGAL_INSTR) == tag

        cdb = CDBWrite(tag=tag, value=fault_addr, exception=True, exc_cause=cause)
        if lane:
            dut_if.drive_cdb_write_2(cdb)
        else:
            dut_if.drive_cdb_write(cdb)
        model.cdb_write(cdb)
        await dut_if.step()
        dut_if.clear_cdb_writes()
        assert model.entries[tag].exc_cause == cause

        await RisingEdge(dut_if.clock)
        assert dut_if.trap_pending
        assert not dut_if.csr_start, "Faulting CSR decode must not start serialization"
        assert dut_if.trap_pc == pc
        assert dut_if.trap_cause == cause, (
            f"lane {lane}: fetch fault {cause} did not replace IllegalInstr "
            f"(trap cause {dut_if.trap_cause})"
        )
        assert int(dut.o_trap_value.value) == fault_addr

        # Take the trap; its full flush empties the ROB for the next case.
        await FallingEdge(dut_if.clock)
        dut_if.set_trap_taken(True)
        dut_if.drive_full_flush()
        await dut_if.step()
        dut_if.set_trap_taken(False)
        dut_if.clear_full_flush()
        model.flush_all()
        assert dut_if.empty


@cocotb.test()
async def test_fs_off_slot2_blocks_widen_commit_then_traps(dut: Any) -> None:
    """An FS-Off slot-2 fault cannot retire beside an ordinary head entry."""
    dut_if, model = await setup_test(dut)

    dut.i_mstatus_fs_off.value = 1
    req_1 = make_simple_alloc_request(pc=0x2300, rd=7)
    req_2 = AllocationRequest(
        pc=0x2304,
        rs_type=RS_FP,
        dest_rf=1,
        dest_reg=8,
        dest_valid=True,
        is_fp_instruction=True,
        has_fp_flags=True,
    )
    (_, tag_1, _), (_, tag_2, _) = await drive_dual_alloc(dut_if, req_1, req_2)
    assert model.allocate(req_1) == tag_1
    assert model.allocate(req_2, exception=True, exc_cause=EXC_ILLEGAL_INSTR) == tag_2

    # Clear the live gate after allocation; the stored fault must still
    # block widened retirement and cause the trap.
    dut.i_mstatus_fs_off.value = 0

    cdb_2 = CDBWrite(tag=tag_2, value=0x2222)
    dut_if.drive_cdb_write_2(cdb_2)
    model.cdb_write(cdb_2)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write_2()
    assert model.entries[tag_2].exception
    assert model.entries[tag_2].exc_cause == EXC_ILLEGAL_INSTR

    cdb_1 = CDBWrite(tag=tag_1, value=0x1111)
    dut_if.drive_cdb_write(cdb_1)
    model.cdb_write(cdb_1)
    await RisingEdge(dut_if.clock)
    commit_1 = dut_if.read_commit()
    commit_2 = dut_if.read_commit_2()
    assert commit_1["valid"] and commit_1["tag"] == tag_1
    assert not commit_2["valid"], "FS-Off slot 2 retired beside the legal head"
    assert not dut_if.commit_2_valid_raw
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    assert dut_if.count == 1
    assert dut_if.head_tag == tag_2
    await RisingEdge(dut_if.clock)
    assert dut_if.trap_pending, "Held FS-Off entry did not trap at the head"
    assert dut_if.trap_pc == req_2.pc
    assert dut_if.trap_cause == EXC_ILLEGAL_INSTR


@cocotb.test()
async def test_dyn_rm_with_reserved_frm_is_illegal(dut: Any) -> None:
    """fp_dyn_rm captures an allocation fault when frm is 5, 6, or 7.

    Restore frm=RNE after allocation; the stored fault must still block
    widened retirement and trap. Use csr_op values other than 111 to check
    that only fp_dyn_rm controls this fault. Valid frm, static rounding, and
    non-FP instructions with funct3=111 remain legal.
    """
    dut_if, _ = await setup_test(dut)

    def fp_request(pc: int, dyn: bool, csr_op: int) -> AllocationRequest:
        return AllocationRequest(
            pc=pc,
            rs_type=RS_FP,
            dest_rf=1,
            dest_reg=3,
            dest_valid=True,
            is_fp_instruction=True,
            fp_dyn_rm=dyn,
            has_fp_flags=True,
            csr_op=csr_op,
        )

    async def complete(tag: int) -> None:
        dut_if.drive_cdb_write(CDBWrite(tag=tag, value=0x3F80_0000))
        await dut_if.step()
        dut_if.clear_cdb_write()

    async def expect_illegal_head(pc: int) -> None:
        await RisingEdge(dut_if.clock)
        assert dut_if.trap_pending, f"DYN op at {pc:#x} did not trap"
        assert dut_if.trap_pc == pc
        assert dut_if.trap_cause == EXC_ILLEGAL_INSTR
        await FallingEdge(dut_if.clock)
        dut_if.set_trap_taken(True)
        dut_if.drive_full_flush()
        await dut_if.step()
        dut_if.set_trap_taken(False)
        dut_if.clear_full_flush()
        assert dut_if.empty

    for frm in (5, 6, 7):
        pc = 0x6000 + 0x100 * frm
        dut.i_frm.value = frm
        tag = await drive_single_alloc(dut_if, fp_request(pc, True, 0b100))
        dut.i_frm.value = 0
        await complete(tag)
        await expect_illegal_head(pc)

        dut.i_frm.value = frm
        (_, tag_1, _), (_, tag_2, _) = await drive_dual_alloc(
            dut_if,
            make_simple_alloc_request(pc=pc + 0x10, rd=4),
            fp_request(pc + 0x14, True, 0b000),
        )
        dut.i_frm.value = 0
        await complete(tag_2)
        dut_if.drive_cdb_write(CDBWrite(tag=tag_1, value=0x1111))
        await RisingEdge(dut_if.clock)
        commit = dut_if.read_commit()
        assert commit["valid"] and commit["tag"] == tag_1
        assert not dut_if.read_commit_2()["valid"], "Illegal slot-2 DYN op retired"
        await FallingEdge(dut_if.clock)
        dut_if.clear_cdb_write()
        await expect_illegal_head(pc + 0x14)

    legal_cases = (
        ("DYN with frm=RMM", 4, fp_request(0x7000, True, 0b111)),
        ("static RNE with frm=7", 7, fp_request(0x7004, False, 0b000)),
        (
            "non-FP funct3 111 with frm=5",
            5,
            AllocationRequest(pc=0x7008, dest_reg=5, dest_valid=True, csr_op=0b111),
        ),
    )
    for name, frm, req in legal_cases:
        dut.i_frm.value = frm
        tag = await drive_single_alloc(dut_if, req)
        dut_if.drive_cdb_write(CDBWrite(tag=tag, value=0x2222))
        await RisingEdge(dut_if.clock)
        commit = dut_if.read_commit()
        assert commit["valid"] and commit["tag"] == tag, f"{name}: did not retire"
        assert not commit["exception"], f"{name}: marked illegal"
        await FallingEdge(dut_if.clock)
        dut_if.clear_cdb_write()
        assert not dut_if.trap_pending
    dut.i_frm.value = 0


@cocotb.test()
async def test_same_cycle_stale_exception_does_not_override_alloc_illegal(
    dut: Any,
) -> None:
    """A stale CDB collision cannot replace a same-tag allocation's cause."""
    dut_if, model = await setup_test(dut)

    dut.i_priv.value = PRIV_U
    dut.i_priv_is_u.value = 1
    req = AllocationRequest(
        pc=0x2400,
        dest_reg=9,
        dest_valid=True,
        is_csr=True,
        csr_addr=CSR_MSTATUS,
    )
    stale_cause = 7
    stale = CDBWrite(tag=0, value=0xBAD, exception=True, exc_cause=stale_cause)
    dut_if.drive_alloc_request(req)
    dut_if.drive_cdb_write_2(stale)
    model_tag = model.allocate(req, exception=True, exc_cause=EXC_ILLEGAL_INSTR)
    assert model_tag == 0
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()
    dut_if.clear_cdb_write_2()

    dut.i_priv.value = PRIV_M
    dut.i_priv_is_u.value = 0
    completion = CDBWrite(tag=model_tag, value=0xCAFE)
    dut_if.drive_cdb_write(completion)
    model.cdb_write(completion)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await RisingEdge(dut_if.clock)
    assert dut_if.trap_pending
    assert dut_if.trap_cause == EXC_ILLEGAL_INSTR
    assert dut_if.trap_cause != stale_cause


@cocotb.test()
async def test_stale_cdb_fp_flags_lose_to_reallocation(dut: Any) -> None:
    """Reallocation clears FP flags despite a same-tag stale CDB write.

    The stores and branches here complete without CDB, so their flags must
    stay zero. Exercise both allocation ports, CDB lanes, and commit slots;
    later legal completions must still retire their flags.
    """
    dut_if, _ = await setup_test(dut)
    dut.i_commit_hold.value = 1
    tag_mask = REORDER_BUFFER_DEPTH - 1
    all_flags = 0b11111

    async def retire_pair(tags: tuple[int, int]) -> tuple[dict, dict]:
        """Release the commit hold for one edge and return both commit slots."""
        dut.i_commit_hold.value = 0
        await RisingEdge(dut_if.clock)
        commits = (dut_if.read_commit(), dut_if.read_commit_2())
        await FallingEdge(dut_if.clock)
        dut.i_commit_hold.value = 1
        for commit, tag in zip(commits, tags, strict=True):
            assert commit["valid"] and commit["tag"] == tag, (
                f"expected a two-wide retirement of tags {tags}, got "
                f"{[(c['valid'], c['tag']) for c in commits]}"
            )
        assert dut_if.empty
        return commits

    for case in range(8):
        stale_slot = case & 1
        stale_lane = (case >> 1) & 1
        store_first = not (case >> 2) & 1
        pc = 0x9000 + 0x40 * case
        store = make_store_request(pc=pc if store_first else pc + 4)
        branch = make_branch_request(pc=pc + 4 if store_first else pc)
        requests = (store, branch) if store_first else (branch, store)

        head = dut_if.tail_ptr & tag_mask
        tags = (head, (head + 1) & tag_mask)
        stale = CDBWrite(tag=tags[stale_slot], value=0xBAD0 | case, fp_flags=all_flags)
        if stale_lane:
            dut_if.drive_cdb_write_2(stale)
        else:
            dut_if.drive_cdb_write(stale)
        responses = await drive_dual_alloc(dut_if, *requests)
        dut_if.clear_cdb_writes()
        assert tuple(tag for _, tag, _ in responses) == tags

        store_tag, branch_tag = tags if store_first else tags[::-1]
        dut_if.drive_store_complete(store_tag)
        dut_if.drive_branch_update(
            BranchUpdate(tag=branch_tag, taken=False, target=0, mispredicted=False)
        )
        await dut_if.step()
        dut_if.clear_store_complete()
        dut_if.clear_branch_update()

        commits = await retire_pair(tags)
        for slot, commit in enumerate(commits):
            assert commit["fp_flags"] == 0, (
                f"case {case} (stale write on slot {stale_slot + 1}, lane "
                f"{stale_lane}): commit slot {slot + 1} retired tag {commit['tag']} "
                f"with fp_flags {commit['fp_flags']:05b}"
            )

    head = dut_if.tail_ptr & tag_mask
    tags = (head, (head + 1) & tag_mask)
    fp_ops = tuple(
        make_simple_alloc_request(pc=0xA000 + 4 * slot, rd=slot + 1, is_fp=True)
        for slot in range(2)
    )
    responses = await drive_dual_alloc(dut_if, *fp_ops)
    assert tuple(tag for _, tag, _ in responses) == tags
    await dut_if.step()  # No completion in the cycle after allocation.
    flags = (0b00101, 0b11000)
    dut_if.drive_cdb_write_2(CDBWrite(tag=tags[0], value=0x1111, fp_flags=flags[0]))
    dut_if.drive_cdb_write(CDBWrite(tag=tags[1], value=0x2222, fp_flags=flags[1]))
    await dut_if.step()
    dut_if.clear_cdb_writes()
    commits = await retire_pair(tags)
    assert tuple(commit["fp_flags"] for commit in commits) == flags


@cocotb.test()
async def test_flush_reuse_clears_alloc_illegal(dut: Any) -> None:
    """A legal reallocation must not inherit a flushed tag's stored fault."""
    dut_if, model = await setup_test(dut)

    dut.i_priv.value = PRIV_U
    dut.i_priv_is_u.value = 1
    illegal_req = AllocationRequest(
        pc=0x2500,
        dest_reg=10,
        dest_valid=True,
        is_csr=True,
        csr_addr=CSR_MSTATUS,
    )
    stale_tag = await drive_single_alloc(dut_if, illegal_req)
    assert (
        model.allocate(illegal_req, exception=True, exc_cause=EXC_ILLEGAL_INSTR)
        == stale_tag
    )

    dut_if.drive_full_flush()
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_full_flush()
    model.flush_all()
    assert dut_if.empty

    dut.i_priv.value = PRIV_M
    dut.i_priv_is_u.value = 0
    legal_req = make_simple_alloc_request(pc=0x2504, rd=11)
    reused_tag = await drive_single_alloc(dut_if, legal_req)
    assert reused_tag == stale_tag
    assert model.allocate(legal_req) == reused_tag
    assert not model.entries[reused_tag].exception
    assert model.entries[reused_tag].exc_cause == 0

    completion = CDBWrite(tag=reused_tag, value=0xF00D)
    dut_if.drive_cdb_write(completion)
    model.cdb_write(completion)
    await RisingEdge(dut_if.clock)
    commit = dut_if.read_commit()
    assert commit["valid"] and commit["tag"] == reused_tag
    assert not commit["exception"]
    assert commit["exc_cause"] == 0
    assert not dut_if.trap_pending
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()
    assert dut_if.empty


@cocotb.test()
async def test_trap_insn_follows_reallocated_head(dut: Any) -> None:
    """o_trap_insn is the trapping head's own bits, from either write port.

    Two illegal entries allocated behind a branch are flushed, and their tags
    are reallocated: slot 1 to a legal instruction and slot 2 to an illegal
    one with different bits. The trap reports the slot-2 reallocation's bits.
    After a full flush, a slot-1 illegal entry reports its own bits.
    """
    dut_if, model = await setup_test(dut)

    dut.i_priv.value = PRIV_U
    dut.i_priv_is_u.value = 1

    def illegal_csr(pc: int, csr_addr: int, insn_bits: int) -> AllocationRequest:
        return AllocationRequest(
            pc=pc,
            dest_reg=10,
            dest_valid=True,
            is_csr=True,
            csr_addr=csr_addr,
            insn_bits=insn_bits,
        )

    branch = make_branch_request(pc=0x2600, predicted_taken=False)
    branch_tag = await drive_single_alloc(dut_if, branch)
    assert model.allocate(branch) == branch_tag

    # Wrong path: two illegal CSR reads in U.
    wrong_1_req = illegal_csr(0x2604, CSR_MSTATUS, 0x30002573)
    wrong_2_req = illegal_csr(0x2608, CSR_SATP, 0x18002673)
    (_, wrong_1, _), (_, wrong_2, _) = await drive_dual_alloc(
        dut_if, wrong_1_req, wrong_2_req
    )
    model.allocate(wrong_1_req, exception=True, exc_cause=EXC_ILLEGAL_INSTR)
    model.allocate(wrong_2_req, exception=True, exc_cause=EXC_ILLEGAL_INSTR)

    await dut_if.partial_flush(branch_tag)
    model.flush_partial(branch_tag)

    # The correct path reuses both tags: a legal slot 1, an illegal slot 2.
    legal = AllocationRequest(
        pc=0x2700, dest_reg=11, dest_valid=True, insn_bits=0x00000013
    )
    right = illegal_csr(0x2704, CSR_MSTATUS, 0x30002773)
    (_, tag_1, _), (_, tag_2, _) = await drive_dual_alloc(dut_if, legal, right)
    assert (tag_1, tag_2) == (wrong_1, wrong_2)
    assert model.allocate(legal) == tag_1
    assert model.allocate(right, exception=True, exc_cause=EXC_ILLEGAL_INSTR) == tag_2

    dut_if.drive_branch_update(BranchUpdate(tag=branch_tag, taken=False, target=0))
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_branch_update()
    for tag in (tag_1, tag_2):
        dut_if.drive_cdb_write(CDBWrite(tag=tag, value=0x1234))
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_cdb_write()

    for _ in range(10):
        if dut_if.trap_pending:
            break
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
    assert dut_if.trap_pending, "Reallocated slot-2 illegal entry did not trap"
    assert dut_if.head_tag == tag_2
    assert dut_if.trap_pc == right.pc
    assert dut_if.trap_cause == EXC_ILLEGAL_INSTR
    assert int(dut.o_trap_insn.value) == 0x30002773

    await dut_if.full_flush()
    model.flush_all()
    assert dut_if.empty

    single = illegal_csr(0x2800, CSR_SATP, 0x0000_9C7D)
    tag = await drive_single_alloc(dut_if, single)
    dut_if.drive_cdb_write(CDBWrite(tag=tag, value=0))
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()
    await RisingEdge(dut_if.clock)
    assert dut_if.trap_pending, "Slot-1 illegal entry did not trap"
    assert dut_if.trap_pc == single.pc
    assert dut_if.trap_cause == EXC_ILLEGAL_INSTR
    assert int(dut.o_trap_insn.value) == 0x0000_9C7D


# =============================================================================
# Constrained Random Tests
# =============================================================================


async def checked_rob_step(
    dut_if: ReorderBufferInterface,
    model: ReorderBufferModel,
    req: AllocationRequest | None = None,
    cdb: CDBWrite | None = None,
) -> None:
    """Sample both retirement slots, including a same-edge CDB bypass."""
    if req is not None:
        dut_if.drive_alloc_request(req)
    if cdb is not None:
        dut_if.drive_cdb_write(cdb)
        model.cdb_write(cdb)

    await RisingEdge(dut_if.clock)
    if req is not None:
        ready, tag, full = dut_if.read_alloc_response()
        assert ready and not full, f"Allocation rejected at {req.pc:#x}"
        assert tag == model.allocate(req)

    first, second = dut_if.read_commit(), dut_if.read_commit_2()
    assert first["valid"] or not second["valid"], "Slot 2 retired alone"
    for packet in (first, second):
        if packet["valid"]:
            assert model.can_commit(), f"Unexpected retirement: {packet}"
            expected = model.commit()
            for field in (
                "tag",
                "pc",
                "dest_valid",
                "dest_rf",
                "dest_reg",
                "is_branch",
            ):
                assert packet[field] == getattr(expected, field), (
                    field,
                    packet,
                    expected,
                )
            if expected.dest_valid:
                assert packet["value"] == expected.value, (packet, expected)

    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()
    dut_if.clear_cdb_write()
    valid = sum(1 << i for i, entry in enumerate(model.entries) if entry.valid)
    assert int(dut_if.dut.o_entry_valid.value) == valid
    assert dut_if.head_ptr == model.head_ptr
    assert dut_if.tail_ptr == model.tail_ptr
    assert dut_if.count == model.count


@cocotb.test()
async def test_random_allocation_commit(dut: Any) -> None:
    """Check ordered, exactly-once retirement after out-of-order completions."""
    log_random_seed()
    dut_if, model = await setup_test(dut)

    # Always exercise a younger completion waiting behind a different result.
    for i in range(2):
        await checked_rob_step(
            dut_if, model, make_simple_alloc_request(0x1000 + 4 * i, i + 1)
        )
    for tag in (1, 0):
        await checked_rob_step(dut_if, model, cdb=CDBWrite(tag=tag, value=0x1234 + tag))

    pending_tags: set[int] = set()
    for _ in range(200):
        _, _, full = dut_if.read_alloc_response()
        action = random.choices(
            ["allocate", "complete", "idle"], weights=[0.5, 0.4, 0.1]
        )[0]
        if action == "allocate" and not full:
            req = make_simple_alloc_request(
                pc=random.getrandbits(32) & ~3,
                rd=random.randint(0, 31),
                is_fp=random.random() < 0.2,
            )
            pending_tags.add(model.tail_idx)
            await checked_rob_step(dut_if, model, req)
        elif action == "complete" and pending_tags:
            tag = random.choice(list(pending_tags))
            pending_tags.remove(tag)
            await checked_rob_step(
                dut_if, model, cdb=CDBWrite(tag=tag, value=random.getrandbits(64))
            )
        else:
            await checked_rob_step(dut_if, model)

    for tag in pending_tags:
        await checked_rob_step(
            dut_if, model, cdb=CDBWrite(tag=tag, value=random.getrandbits(64))
        )
    for _ in range(REORDER_BUFFER_DEPTH + 10):
        await checked_rob_step(dut_if, model)

    assert dut_if.empty and model.empty
    assert model.total_commits == model.total_allocations > 2
    cocotb.log.info(f"Checked {model.total_commits} retirements")


@cocotb.test()
async def test_random_branch_flush(dut: Any) -> None:
    """Check survivors, tag reuse and retirement order after partial flushes."""
    log_random_seed()
    dut_if, model = await setup_test(dut)
    killed = 0
    for seq in range(20):
        # Start with a guaranteed wrong-path instruction and keep the older
        # ALU pending until recovery so the branch cannot retire before flush.
        seq_len = 3 if seq == 0 else random.randint(3, 8)
        branch_pos = 1 if seq == 0 else random.randint(1, seq_len - 1)
        mispredicted = seq == 0 or random.random() < 0.3
        predicted_taken = random.random() < 0.5
        target = random.getrandbits(16) << 2
        tags = []
        for i in range(seq_len):
            pc = 0x1000 + 4 * i
            req = (
                make_branch_request(pc, predicted_taken, target)
                if i == branch_pos
                else make_simple_alloc_request(pc, rd=i + 1)
            )
            tags.append(model.tail_idx)
            await checked_rob_step(dut_if, model, req)

        branch_tag = tags[branch_pos]
        update = BranchUpdate(
            tag=branch_tag,
            taken=predicted_taken ^ mispredicted,
            target=target,
            mispredicted=mispredicted,
        )
        dut_if.drive_branch_update(update)
        model.branch_update(update)
        await checked_rob_step(dut_if, model)
        dut_if.clear_branch_update()

        if mispredicted:
            dut_if.drive_partial_flush(branch_tag)
            killed += model.flush_partial(branch_tag)
            await checked_rob_step(dut_if, model)
            dut_if.clear_partial_flush()
            if branch_pos + 1 < seq_len:
                # Same tag, distinct PC and destination from the squashed ALU.
                assert model.tail_idx == tags[branch_pos + 1]
                tags = tags[: branch_pos + 2]
                await checked_rob_step(
                    dut_if, model, make_simple_alloc_request(0x2000, rd=20)
                )

        for tag in tags:
            if tag != branch_tag:
                await checked_rob_step(
                    dut_if, model, cdb=CDBWrite(tag=tag, value=random.getrandbits(32))
                )
        for _ in range(seq_len + 5):
            await checked_rob_step(dut_if, model)
        assert dut_if.empty and model.empty, f"Sequence {seq} did not drain"

    assert killed > 0
    assert model.total_commits == model.total_allocations - killed
    cocotb.log.info(f"Checked {model.total_commits} retirements, {killed} squashed")


@cocotb.test()
async def test_stress_full_empty(dut: Any) -> None:
    """Fill the buffer and drain it repeatedly, checking the status outputs.

    StatusMonitor checks o_full against o_count every cycle, including the
    cycles after a retirement from a full buffer, where the registered
    o_full still reads 1.
    """
    cocotb.log.info("=== Test: Stress Full/Empty ===")
    log_random_seed()

    dut_if, _ = await setup_test(dut)
    status_mon = StatusMonitor(dut)
    cocotb.start_soon(status_mon.run())

    num_cycles = 100

    for cycle in range(num_cycles):
        pending_tags: list[int] = []

        while not dut_if.full:
            req = make_simple_alloc_request(
                pc=random.randint(0, 0xFFFF) << 2,
                rd=random.randint(1, 31),
            )
            dut_if.drive_alloc_request(req)
            await RisingEdge(dut_if.clock)
            _, tag, _ = dut_if.read_alloc_response()
            pending_tags.append(tag)
            await FallingEdge(dut_if.clock)
            dut_if.clear_alloc_request()

        assert dut_if.full, f"Cycle {cycle}: DUT should be full"
        assert len(pending_tags) == REORDER_BUFFER_DEPTH, (
            f"Cycle {cycle}: Should have {REORDER_BUFFER_DEPTH} entries"
        )

        for tag in pending_tags:
            cdb = CDBWrite(tag=tag, value=random.randint(0, MASK64))
            dut_if.drive_cdb_write(cdb)
            await RisingEdge(dut_if.clock)
            await FallingEdge(dut_if.clock)
            dut_if.clear_cdb_write()

        for _ in range(10):
            if dut_if.empty:
                break
            await RisingEdge(dut_if.clock)
            await FallingEdge(dut_if.clock)

        assert dut_if.empty, f"Cycle {cycle}: DUT should be empty"

    status_mon.check_complete()
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_mixed_instruction_types(dut: Any) -> None:
    """Retire all 50 accepted instructions in order across both commit slots."""
    log_random_seed()
    dut_if, model = await setup_test(dut)
    monitor = CommitMonitor(dut, model.expected_commits)
    cocotb.start_soon(monitor.run(both_slots=True))

    # Guarantee every class and start with an out-of-order FP completion.
    kinds = ["alu", "fp_alu", "branch", "store", "fp_store"]
    traffic = kinds + random.choices(kinds, weights=[40, 15, 20, 15, 10], k=45)
    accepted: set[str] = set()
    pending: dict[int, AllocationRequest] = {}

    async def complete(tag: int) -> None:
        req = pending.pop(tag)
        if req.is_branch:
            update = BranchUpdate(
                tag=tag,
                taken=random.random() < 0.5,
                target=random.randint(0, 0xFFFF) << 2,
            )
            dut_if.drive_branch_update(update)
            model.branch_update(update)
        elif req.is_store:
            dut_if.drive_store_complete(tag)
            model.store_complete(tag)
        else:
            flags = random.randint(1, 31) if req.has_fp_flags else 0
            write = CDBWrite(tag, random.getrandbits(64), fp_flags=flags)
            dut_if.drive_cdb_write(write)
            model.cdb_write(write)

        # Queue the completed prefix before the edge for same-cycle CDB bypass.
        while model.can_commit():
            model.commit()
        await dut_if.step()
        dut_if.clear_cdb_write()
        dut_if.clear_branch_update()
        dut_if.clear_store_complete()

    for i, instr_type in enumerate(traffic):
        pc = 0x1000 + i * 4
        if instr_type == "alu":
            req = make_simple_alloc_request(pc=pc, rd=random.randint(1, 31))
        elif instr_type == "branch":
            req = make_branch_request(
                pc=pc,
                predicted_taken=random.random() < 0.5,
                predicted_target=random.randint(0, 0xFFFF) << 2,
            )
        elif instr_type == "fp_alu":
            req = AllocationRequest(
                pc=pc,
                dest_rf=1,
                dest_reg=random.randint(0, 31),
                dest_valid=True,
                is_fp_instruction=True,
                has_fp_flags=True,
            )
        else:
            req = make_store_request(pc=pc, is_fp=instr_type == "fp_store")

        # Dispatch cannot assert valid when full. Make progress on older work
        # and retry the same instruction until the ROB accepts it.
        for _ in range(50):
            if not dut_if.full:
                dut_if.drive_alloc_request(req)
                await RisingEdge(dut_if.clock)
                ready, tag, full = dut_if.read_alloc_response()
                await FallingEdge(dut_if.clock)
                dut_if.clear_alloc_request()
                if ready and not full:
                    expected_tag = model.allocate(req)
                    assert tag == expected_tag, (
                        f"{pc:#x}: tag {tag}, expected {expected_tag}"
                    )
                    accepted.add(instr_type)
                    pending[tag] = req
                    break
            if pending:
                await complete(next(iter(pending)))
            else:
                await dut_if.step()
        else:
            raise AssertionError(f"ROB allocation stalled at instruction {i} ({pc:#x})")

        if i == 1:
            await complete(tag)
        elif i > 1 and random.random() < 0.6:
            await complete(random.choice(list(pending)))

    while pending:
        await complete(random.choice(list(pending)))
    for _ in range(50):
        await dut_if.step()
        if dut_if.empty:
            break

    monitor.check_complete()
    assert accepted == set(kinds)
    assert model.total_allocations == monitor.commits_seen == 50
    assert model.empty and dut_if.empty, "ROB failed to drain"


# =============================================================================
# Error Condition Tests
# =============================================================================


@cocotb.test()
async def test_full_buffer_state_stability(dut: Any) -> None:
    """A full, idle buffer keeps its count, head and full flag."""
    cocotb.log.info("=== Test: Full Buffer State Stability ===")

    dut_if, model = await setup_test(dut)

    for i in range(REORDER_BUFFER_DEPTH):
        await FallingEdge(dut_if.clock)
        req = make_simple_alloc_request(pc=0x1000 + i * 4, rd=(i % 31) + 1)
        dut_if.drive_alloc_request(req)
        model.allocate(req)
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_alloc_request()

    await RisingEdge(dut_if.clock)
    assert dut_if.full, "Should be full"

    count_before = dut_if.count
    head_before = dut_if.head_tag

    # The RTL raises an error on alloc_valid while full, so the test does not
    # drive it. It idles for 10 cycles and checks that nothing moved.
    await ClockCycles(dut_if.clock, 10)

    await RisingEdge(dut_if.clock)
    assert dut_if.count == count_before, "Count should not change"
    assert dut_if.head_tag == head_before, "Head should not change"
    assert dut_if.full, "Should still be full"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_back_to_back_commits(dut: Any) -> None:
    """Eight done entries commit back to back."""
    cocotb.log.info("=== Test: Back-to-Back Commits ===")

    dut_if, model = await setup_test(dut)

    num_entries = 8

    for i in range(num_entries):
        req = make_simple_alloc_request(pc=0x1000 + i * 4, rd=i + 1)
        dut_if.drive_alloc_request(req)
        model.allocate(req)
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_alloc_request()

    assert dut_if.count == num_entries, f"Should have {num_entries} entries"

    for i in range(num_entries):
        cdb = CDBWrite(tag=i, value=0x1000 + i)
        dut_if.drive_cdb_write(cdb)
        model.cdb_write(cdb)
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_cdb_write()

    while model.can_commit():
        model.commit()

    await ClockCycles(dut_if.clock, num_entries + 5)

    await FallingEdge(dut_if.clock)
    assert dut_if.empty, "Should be empty after all commits"
    assert model.empty, "Model should also be empty"

    cocotb.log.info("=== Test Passed ===")


# =============================================================================
# Checkpoints, control flow, and serialization tests
# =============================================================================


@cocotb.test()
async def test_checkpoint_assignment(dut: Any) -> None:
    """Check that a branch commits with has_checkpoint=True and checkpoint_id=2."""
    cocotb.log.info("=== Test: Checkpoint Assignment ===")

    dut_if, model = await setup_test(dut)

    expected_commits: deque[ExpectedCommit] = deque()
    monitor = CommitMonitor(dut_if.dut, expected_commits)
    cocotb.start_soon(monitor.run())

    req = make_branch_request(
        pc=0x1000,
        predicted_taken=True,
        predicted_target=0x2000,
    )
    dut_if.drive_alloc_request(req)
    dut_if.drive_checkpoint(2)
    tag = model.allocate(req)
    assert tag is not None, "Allocation should succeed"
    model.set_checkpoint(tag, 2)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()
    dut_if.clear_checkpoint()

    # Queue the expected commit before resolving the branch.
    expected = ExpectedCommit(
        valid=True,
        tag=0,
        dest_rf=0,
        dest_reg=0,
        dest_valid=False,
        value=0,
        pc=0x1000,
        misprediction=False,
        has_checkpoint=True,
        checkpoint_id=2,
        redirect_pc=0x2000,
        predicted_taken=True,
        branch_taken=True,
        branch_target=0x2000,
        is_branch=True,
    )
    expected_commits.append(expected)

    # Resolve as predicted: taken to 0x2000.
    update = BranchUpdate(tag=tag, taken=True, target=0x2000, mispredicted=False)
    dut_if.drive_branch_update(update)
    model.branch_update(update)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_branch_update()

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)

    assert dut_if.empty, "Buffer should be empty after commit"
    monitor.check_complete()

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_jalr_end_to_end(dut: Any) -> None:
    """Allocate a JALR, resolve it through a branch update, and commit it.

    The JALR's value is link_addr = pc+4 from allocation, but the entry is not
    done until the branch update resolves the target. The commit must carry
    dest_valid=True and value=link_addr.
    """
    cocotb.log.info("=== Test: JALR End-to-End ===")

    dut_if, model = await setup_test(dut)

    expected_commits: deque[ExpectedCommit] = deque()
    monitor = CommitMonitor(dut_if.dut, expected_commits)
    cocotb.start_soon(monitor.run())

    jalr_pc = 0x1000
    link_addr = jalr_pc + 4
    req = make_branch_request(
        pc=jalr_pc,
        is_jalr=True,
        link_addr=link_addr,
        predicted_taken=True,
        predicted_target=0x3000,
    )
    dut_if.drive_alloc_request(req)
    tag = model.allocate(req)
    assert tag is not None
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    assert dut_if.head_valid, "Head should be valid"
    assert not dut_if.head_done, "JALR should not be done until branch update"

    # Queue the expected commit before the branch update.
    expected = ExpectedCommit(
        valid=True,
        tag=tag,
        dest_rf=0,
        dest_reg=1,
        dest_valid=True,
        value=link_addr,
        pc=jalr_pc,
        misprediction=False,
        redirect_pc=0x3000,
        predicted_taken=True,
        branch_taken=True,
        branch_target=0x3000,
        is_branch=True,
        is_jalr=True,
    )
    expected_commits.append(expected)

    # Resolve as predicted: taken to 0x3000.
    update = BranchUpdate(tag=tag, taken=True, target=0x3000, mispredicted=False)
    dut_if.drive_branch_update(update)
    model.branch_update(update)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_branch_update()

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)

    assert dut_if.empty, "Buffer should be empty after JALR commit"
    monitor.check_complete()

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_jalr_return_commit_metadata(dut: Any) -> None:
    """JALR return metadata (is_return, is_jalr) reaches the commit bus."""
    cocotb.log.info("=== Test: JALR Return Commit Metadata ===")

    dut_if, model = await setup_test(dut)

    expected_commits: deque[ExpectedCommit] = deque()
    monitor = CommitMonitor(dut_if.dut, expected_commits)
    cocotb.start_soon(monitor.run())

    return_pc = 0x1A00
    target = 0x3400
    req = AllocationRequest(
        pc=return_pc,
        dest_reg=0,
        dest_valid=False,
        is_branch=True,
        predicted_taken=True,
        predicted_target=target,
        is_return=True,
        is_jalr=True,
    )
    dut_if.drive_alloc_request(req)
    tag = model.allocate(req)
    assert tag is not None
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    assert dut_if.head_valid, "Head should be valid"
    assert not dut_if.head_done, "JALR return should wait for branch update"

    expected_commits.append(
        ExpectedCommit(
            tag=tag,
            pc=return_pc,
            predicted_taken=True,
            branch_taken=True,
            redirect_pc=target,
            branch_target=target,
            is_branch=True,
            is_return=True,
            is_jalr=True,
        )
    )

    update = BranchUpdate(tag=tag, taken=True, target=target, mispredicted=False)
    dut_if.drive_branch_update(update)
    model.branch_update(update)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_branch_update()

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)

    assert dut_if.empty, "Buffer should be empty after JALR return commit"
    monitor.check_complete()

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_amo_commits_normally(dut: Any) -> None:
    """An AMO commits like an ordinary entry once its CDB result arrives.

    AMO ordering is enforced at LQ issue, which waits for the AMO to reach
    the ROB head with the SQ committed-empty. The ROB itself does not
    consult i_sq_committed_empty for AMO commit, so the AMO retires while
    the input reports committed stores still draining.
    """
    cocotb.log.info("=== Test: AMO Commits Normally ===")

    dut_if, model = await setup_test(dut)

    expected_commits: deque[ExpectedCommit] = deque()
    monitor = CommitMonitor(dut_if.dut, expected_commits)
    cocotb.start_soon(monitor.run())

    req = AllocationRequest(pc=0x1000, dest_reg=5, dest_valid=True, is_amo=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()
    dut_if.set_sq_committed_empty(False)
    model.sq_committed_empty = False

    # Queue the expected commit before the CDB write: commit fires on the
    # same rising edge that registers done=1, so the monitor needs the
    # expectation already queued.
    expected = ExpectedCommit(
        valid=True,
        tag=0,
        dest_reg=5,
        dest_valid=True,
        value=0xAABBCCDD,
        pc=0x1000,
        is_amo=True,
    )
    expected_commits.append(expected)

    cdb = CDBWrite(tag=0, value=0xAABBCCDD)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)
    assert dut_if.empty, "AMO should have committed (no SQ stall at ROB)"
    monitor.check_complete()

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fence_i_waits_for_sq(dut: Any) -> None:
    """FENCE.I stalls while committed stores are pending, then commits and flushes."""
    cocotb.log.info("=== Test: FENCE.I Waits for SQ ===")

    dut_if, model = await setup_test(dut)

    req = AllocationRequest(pc=0x1000, is_fence_i=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    dut_if.set_sq_committed_empty(False)
    model.sq_committed_empty = False

    await ClockCycles(dut_if.clock, 3)
    await RisingEdge(dut_if.clock)
    assert not dut_if.empty, "FENCE.I should stall waiting for committed_empty"
    assert not dut_if.fence_i_flush, "fence_i_flush should not pulse while stalled"

    await FallingEdge(dut_if.clock)
    dut_if.set_sq_committed_empty(True)
    model.sq_committed_empty = True

    for _ in range(10):
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        if dut_if.empty:
            break  # type: ignore[unreachable]
    assert dut_if.empty, "FENCE.I should have committed"

    # fence_i_flush is registered and pulses the cycle after commit; it may
    # already be visible or still one cycle away.
    seen_flush = False  # type: ignore[unreachable]
    for _ in range(3):
        await RisingEdge(dut_if.clock)
        if dut_if.fence_i_flush:
            seen_flush = True
            break
    assert seen_flush, "fence_i_flush should pulse after FENCE.I commit"

    # Pulse should be one cycle only
    await RisingEdge(dut_if.clock)
    assert not dut_if.fence_i_flush, "fence_i_flush should deassert after one cycle"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_exception_on_csr(dut: Any) -> None:
    """A CSR completing with an exception enters SERIAL_TRAP_WAIT, not CSR_EXEC.

    The exception check precedes CSR serialization, so the head raises
    trap_pending and never csr_start.
    """
    cocotb.log.info("=== Test: Exception on CSR ===")

    dut_if, model = await setup_test(dut)

    req = AllocationRequest(
        pc=0x2000, dest_reg=5, dest_valid=True, is_csr=True, csr_addr=0x340
    )
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    cdb = CDBWrite(tag=0, value=0, exception=True, exc_cause=2)  # Illegal instruction
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await RisingEdge(dut_if.clock)
    assert dut_if.trap_pending, "Should signal trap pending (exception before CSR)"
    assert not dut_if.csr_start, "csr_start should NOT assert when exception present"
    assert dut_if.trap_pc == 0x2000, "Trap PC should match CSR instruction PC"
    assert dut_if.trap_cause == 2, "Trap cause should match"

    await ClockCycles(dut_if.clock, 3)
    await RisingEdge(dut_if.clock)
    assert not dut_if.empty, "Should stall waiting for trap_taken"

    await FallingEdge(dut_if.clock)
    dut_if.set_trap_taken(True)
    model.trap_taken = True

    await RisingEdge(dut_if.clock)
    await RisingEdge(dut_if.clock)

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_flush_during_serialization(dut: Any) -> None:
    """Full flush resets SERIAL_CSR_EXEC; an ordinary instruction can then retire."""
    cocotb.log.info("=== Test: Flush During Serialization ===")

    dut_if, model = await setup_test(dut)

    # csr_addr must exist (see test_csr_serialization).
    req = AllocationRequest(
        pc=0x1000, dest_reg=5, dest_valid=True, is_csr=True, csr_addr=0x340
    )
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    cdb = CDBWrite(tag=0, value=0x12345678)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await RisingEdge(dut_if.clock)
    assert dut_if.csr_start, "CSR should signal csr_start"
    assert not dut_if.empty, "CSR should be stalled in serialization"

    # Flush while the serializer is in SERIAL_CSR_EXEC.
    await dut_if.full_flush()
    model.flush_all()

    await RisingEdge(dut_if.clock)

    assert dut_if.empty, "Buffer should be empty after flush_all"
    assert dut_if.count == 0, "Count should be 0"  # type: ignore[unreachable]

    # Recovery check: an ordinary instruction allocates and commits.
    await FallingEdge(dut_if.clock)
    req = make_simple_alloc_request(pc=0x2000, rd=1)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    cdb = CDBWrite(tag=0, value=0xDEADBEEF)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)

    assert dut_if.empty, "Normal instruction should commit after flush recovery"

    cocotb.log.info("=== Test Passed ===")


# =============================================================================
# Concurrent updates and recovery tests
# =============================================================================


@cocotb.test()
async def test_simultaneous_alloc_cdb_branch_noninterference(dut: Any) -> None:
    """Allocation, a CDB write and a branch update in one cycle do not interfere.

    Each operation targets a different entry. All three must take effect.
    """
    cocotb.log.info("=== Test: Simultaneous Alloc/CDB/Branch Non-Interference ===")

    dut_if, model = await setup_test(dut)

    # Tag 0 (ALU), tag 1 (ALU), tag 2 (branch).
    for i in range(3):
        if i == 2:
            req = make_branch_request(
                pc=0x1000 + i * 4,
                predicted_taken=True,
                predicted_target=0x3000,
            )
        else:
            req = make_simple_alloc_request(pc=0x1000 + i * 4, rd=i + 1)
        dut_if.drive_alloc_request(req)
        model.allocate(req)
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_alloc_request()

    assert dut_if.count == 3, f"Should have 3 entries, got {dut_if.count}"

    # Same falling edge: allocate tag 3, complete tag 1, resolve tag 2.
    alloc_req = make_simple_alloc_request(pc=0x100C, rd=4)
    dut_if.drive_alloc_request(alloc_req)
    model.allocate(alloc_req)

    cdb = CDBWrite(tag=1, value=0xBBBB)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)

    update = BranchUpdate(tag=2, taken=True, target=0x3000, mispredicted=False)
    dut_if.drive_branch_update(update)
    model.branch_update(update)

    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)

    dut_if.clear_alloc_request()
    dut_if.clear_cdb_write()
    dut_if.clear_branch_update()

    assert dut_if.count == 4, f"Should have 4 entries, got {dut_if.count}"

    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    done = dut_if.entry_done(1)
    value = await dut_if.read_entry_value(1)
    assert done, "Entry 1 should be done after CDB write"
    assert value == 0xBBBB, f"Entry 1 value mismatch: {value:#x}"

    cdb = CDBWrite(tag=0, value=0xAAAA)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    cdb = CDBWrite(tag=3, value=0xDDDD)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await ClockCycles(dut_if.clock, 10)
    await FallingEdge(dut_if.clock)

    assert dut_if.empty, "Buffer should be empty after all commits"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fp_flags_commit_verification(dut: Any) -> None:
    """CDB overflow and inexact flags (0b00101) reach the commit unchanged."""
    cocotb.log.info("=== Test: FP Flags Commit Verification ===")

    dut_if, model = await setup_test(dut)

    expected_commits: deque[ExpectedCommit] = deque()
    monitor = CommitMonitor(dut_if.dut, expected_commits)
    cocotb.start_soon(monitor.run())

    # FP instruction writing f1.
    req = make_simple_alloc_request(pc=0x2000, rd=1, is_fp=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    fp_flags_val = 0b00101  # OF (bit 2) + NX (bit 0)
    cdb = CDBWrite(tag=0, value=0x4050000000000000, fp_flags=fp_flags_val)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)

    # Queue the expected commit before the edge; the head commits on it.
    expected = ExpectedCommit(
        valid=True,
        tag=0,
        dest_rf=1,  # FP register
        dest_reg=1,
        dest_valid=True,
        value=0x4050000000000000,
        pc=0x2000,
        fp_flags=fp_flags_val,
    )
    expected_commits.append(expected)

    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)

    assert dut_if.empty, "Buffer should be empty after commit"
    monitor.check_complete()

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_lr_sc_commit_behavior(dut: Any) -> None:
    """LR commits once done; SC is resolved by the wrapper and completes over the CDB.

    Neither consults the SQ in the ROB: LR ordering is enforced at LQ issue,
    and the SC result (0 for success) arrives as an ordinary CDB value. Both
    retire while i_sq_committed_empty reports committed stores draining.
    """
    cocotb.log.info("=== Test: LR/SC Commit Behavior ===")

    dut_if, model = await setup_test(dut)

    expected_commits: deque[ExpectedCommit] = deque()
    monitor = CommitMonitor(dut_if.dut, expected_commits)
    cocotb.start_soon(monitor.run())

    req = AllocationRequest(pc=0x3000, dest_reg=5, dest_valid=True, is_lr=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    # SC is not done at dispatch; it needs the CDB write.
    req = AllocationRequest(pc=0x3004, dest_reg=6, dest_valid=True, is_sc=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()
    dut_if.set_sq_committed_empty(False)
    model.sq_committed_empty = False

    expected_lr = ExpectedCommit(
        valid=True,
        tag=0,
        dest_reg=5,
        dest_valid=True,
        value=0x1234,
        pc=0x3000,
        is_lr=True,
    )
    expected_commits.append(expected_lr)

    expected_sc = ExpectedCommit(
        valid=True,
        tag=1,
        dest_reg=6,
        dest_valid=True,
        value=0x0,
        pc=0x3004,
        is_sc=True,
    )
    expected_commits.append(expected_sc)

    cdb = CDBWrite(tag=0, value=0x1234)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    # SC success.
    cdb = CDBWrite(tag=1, value=0x0)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await ClockCycles(dut_if.clock, 10)
    await FallingEdge(dut_if.clock)

    assert dut_if.empty, "Buffer should be empty after LR/SC commits"
    monitor.check_complete()

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_flush_during_wfi(dut: Any) -> None:
    """Full flush resets WFI_WAIT; an ordinary instruction can then retire."""
    cocotb.log.info("=== Test: Flush During WFI ===")

    dut_if, model = await setup_test(dut)

    req = AllocationRequest(pc=0x4000, is_wfi=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    dut_if.set_interrupt_pending(False)
    await ClockCycles(dut_if.clock, 3)
    await RisingEdge(dut_if.clock)
    assert not dut_if.empty, "WFI should be stalled (WFI_WAIT state)"

    await dut_if.full_flush()
    model.flush_all()
    await RisingEdge(dut_if.clock)

    assert dut_if.empty, "Buffer should be empty after flush_all during WFI_WAIT"
    assert dut_if.count == 0, "Count should be 0"  # type: ignore[unreachable]

    await FallingEdge(dut_if.clock)
    req = make_simple_alloc_request(pc=0x5000, rd=1)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    cdb = CDBWrite(tag=0, value=0xAAAA)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)
    assert dut_if.empty, "Normal instruction should commit after WFI flush recovery"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_flush_during_mret(dut: Any) -> None:
    """Full flush resets MRET_EXEC; an ordinary instruction can then retire."""
    cocotb.log.info("=== Test: Flush During MRET ===")

    dut_if, model = await setup_test(dut)

    req = AllocationRequest(pc=0x6000, is_mret=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    await RisingEdge(dut_if.clock)
    assert dut_if.mret_start, "mret_start should be asserted"

    # mret_done stays low, so the serializer parks in MRET_EXEC.
    await ClockCycles(dut_if.clock, 2)
    await RisingEdge(dut_if.clock)
    assert not dut_if.empty, "MRET should be stalled (MRET_EXEC state)"

    await dut_if.full_flush()
    model.flush_all()
    await RisingEdge(dut_if.clock)

    assert dut_if.empty, "Buffer should be empty after flush_all during MRET_EXEC"
    assert dut_if.count == 0, "Count should be 0"  # type: ignore[unreachable]

    await FallingEdge(dut_if.clock)
    req = make_simple_alloc_request(pc=0x7000, rd=2)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    cdb = CDBWrite(tag=0, value=0xBBBB)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)
    assert dut_if.empty, "Normal instruction should commit after MRET flush recovery"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_sequential_serializing_instructions(dut: Any) -> None:
    """A CSR followed by a FENCE commit in order, each through its own handshake."""
    cocotb.log.info("=== Test: Sequential Serializing Instructions ===")

    dut_if, model = await setup_test(dut)

    # CSR at tag 0. csr_addr must exist (see test_csr_serialization).
    req = AllocationRequest(
        pc=0x8000, dest_reg=5, dest_valid=True, is_csr=True, csr_addr=0x340
    )
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    # FENCE at tag 1.
    req = AllocationRequest(pc=0x8004, is_fence=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    assert dut_if.count == 2, f"Should have 2 entries, got {dut_if.count}"

    cdb = CDBWrite(tag=0, value=0x12345678)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await RisingEdge(dut_if.clock)
    assert dut_if.csr_start, "CSR should signal csr_start"
    assert not dut_if.empty, "Should stall for CSR"

    await FallingEdge(dut_if.clock)
    dut_if.set_csr_done(True)

    await RisingEdge(dut_if.clock)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.set_csr_done(False)

    # The head FENCE is already done and the SQ is empty, so it may commit.
    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)

    assert dut_if.empty, "Both CSR and FENCE should have committed"

    cocotb.log.info("=== Test Passed ===")  # type: ignore[unreachable]


@cocotb.test()
async def test_alloc_ready_deasserts_during_flush(dut: Any) -> None:
    """alloc_ready stays low during either flush and reasserts when the input clears."""
    cocotb.log.info("=== Test: alloc_ready Deasserts During Flush ===")

    dut_if, model = await setup_test(dut)

    for i in range(4):
        req = make_simple_alloc_request(pc=0x9000 + i * 4, rd=i + 1)
        dut_if.drive_alloc_request(req)
        model.allocate(req)
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_alloc_request()

    await RisingEdge(dut_if.clock)
    ready, _, _ = dut_if.read_alloc_response()
    assert ready, "alloc_ready should be asserted in normal operation"

    # --- flush_en ---
    await FallingEdge(dut_if.clock)
    dut_if.drive_partial_flush(1)

    await RisingEdge(dut_if.clock)
    ready, _, _ = dut_if.read_alloc_response()
    assert not ready, "alloc_ready should deassert during flush_en"

    await FallingEdge(dut_if.clock)
    dut_if.clear_partial_flush()

    await RisingEdge(dut_if.clock)
    ready, _, _ = dut_if.read_alloc_response()
    assert ready, "alloc_ready should reassert after flush_en clears"

    # --- flush_all ---
    await FallingEdge(dut_if.clock)
    dut_if.drive_full_flush()

    await RisingEdge(dut_if.clock)
    ready, _, _ = dut_if.read_alloc_response()
    assert not ready, "alloc_ready should deassert during flush_all"

    await FallingEdge(dut_if.clock)
    dut_if.clear_full_flush()

    await RisingEdge(dut_if.clock)
    ready, _, _ = dut_if.read_alloc_response()
    assert ready, "alloc_ready should reassert after flush_all clears"

    cocotb.log.info("=== Test Passed ===")


# =============================================================================
# Atomics / committed_empty Tests
# =============================================================================


@cocotb.test()
async def test_sc_resolves_success(dut: Any) -> None:
    """SC with CDB value=0 commits value=0 (success)."""
    cocotb.log.info("=== Test: SC Resolves Success ===")

    dut_if, model = await setup_test(dut)

    expected_commits: deque[ExpectedCommit] = deque()
    monitor = CommitMonitor(dut_if.dut, expected_commits)
    cocotb.start_soon(monitor.run())

    req = AllocationRequest(pc=0x4000, dest_reg=10, dest_valid=True, is_sc=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    # Queue the expected commit before the CDB write; the head commits on it.
    expected_commits.append(
        ExpectedCommit(
            valid=True,
            tag=0,
            dest_reg=10,
            dest_valid=True,
            value=0,
            pc=0x4000,
            is_sc=True,
        )
    )

    cdb = CDBWrite(tag=0, value=0)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)
    assert dut_if.empty, "SC should have committed"
    monitor.check_complete()
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_sc_resolves_failure(dut: Any) -> None:
    """SC with CDB value=1 commits value=1 (failure)."""
    cocotb.log.info("=== Test: SC Resolves Failure ===")

    dut_if, model = await setup_test(dut)

    expected_commits: deque[ExpectedCommit] = deque()
    monitor = CommitMonitor(dut_if.dut, expected_commits)
    cocotb.start_soon(monitor.run())

    req = AllocationRequest(pc=0x4000, dest_reg=10, dest_valid=True, is_sc=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    # Queue the expected commit before the CDB write; the head commits on it.
    expected_commits.append(
        ExpectedCommit(
            valid=True,
            tag=0,
            dest_reg=10,
            dest_valid=True,
            value=1,
            pc=0x4000,
            is_sc=True,
        )
    )

    cdb = CDBWrite(tag=0, value=1)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)
    assert dut_if.empty, "SC should have committed"
    monitor.check_complete()
    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_sc_commits_via_cdb(dut: Any) -> None:
    """SC is not done at dispatch; it commits only after its CDB write."""
    cocotb.log.info("=== Test: SC Commits Via CDB ===")

    dut_if, model = await setup_test(dut)

    req = AllocationRequest(pc=0x5000, dest_reg=7, dest_valid=True, is_sc=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    await ClockCycles(dut_if.clock, 3)
    await FallingEdge(dut_if.clock)
    assert not dut_if.empty, "SC should not commit without CDB write"

    cdb = CDBWrite(tag=0, value=0)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await ClockCycles(dut_if.clock, 3)
    await FallingEdge(dut_if.clock)
    assert dut_if.empty, "SC should commit after CDB write"


@cocotb.test()
async def test_lr_commits_normally(dut: Any) -> None:
    """An LR at the head commits once done, even with committed stores draining.

    The serializer has no LR state, so i_sq_committed_empty does not hold it.
    """
    cocotb.log.info("=== Test: LR Commits Normally ===")

    dut_if, model = await setup_test(dut)

    req = AllocationRequest(pc=0x6000, dest_reg=8, dest_valid=True, is_lr=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()
    dut_if.set_sq_committed_empty(False)
    model.sq_committed_empty = False

    cdb = CDBWrite(tag=0, value=0xFEEDFACE)
    dut_if.drive_cdb_write(cdb)
    model.cdb_write(cdb)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)
    assert dut_if.empty, "LR should commit once done"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_fence_uses_committed_empty(dut: Any) -> None:
    """FENCE waits for i_sq_committed_empty and nothing else from the SQ.

    Younger, uncommitted stores may sit in the SQ while a FENCE is at the
    head. Only committed stores have to drain; the ROB has no
    all-entries-empty input.
    """
    cocotb.log.info("=== Test: FENCE Uses committed_empty ===")

    dut_if, model = await setup_test(dut)

    await FallingEdge(dut_if.clock)
    req = AllocationRequest(pc=0x7000, is_fence=True)
    dut_if.drive_alloc_request(req)
    model.allocate(req)
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_alloc_request()

    # No committed stores pending, so the FENCE does not stall.
    dut_if.set_sq_committed_empty(True)
    model.sq_committed_empty = True

    await ClockCycles(dut_if.clock, 5)
    await FallingEdge(dut_if.clock)
    assert dut_if.empty, "FENCE should commit when committed_empty=true"

    cocotb.log.info("=== Test Passed ===")


@cocotb.test()
async def test_serializer_edge_decision(dut: Any) -> None:
    """Repeated queries cannot start or finish sync, or lose a one-edge CSR done."""
    b, m = await setup_test(dut)
    for i, req in enumerate(
        (
            AllocationRequest(pc=0x1000, is_fence_i=True),
            AllocationRequest(pc=0x1004, is_fence_i=True, is_sfence_vma=True),
            AllocationRequest(pc=0x1008, is_csr=True, csr_addr=CSR_SATP),
        )
    ):
        b.set_sq_committed_empty(False)
        b.set_fence_i_sync_done(False)
        tag = m.allocate(req)
        assert tag is not None and await drive_single_alloc(b, req) == tag
        if req.is_csr:
            cdb = CDBWrite(tag=tag, value=0)
            b.drive_cdb_write(cdb)
            await b.step()
            b.clear_cdb_write()
            m.cdb_write(cdb)
        for cycle in range(6):
            m.sq_committed_empty = cycle >= 3
            m.fence_i_sync_done = cycle >= 4
            m.csr_done = cycle == 1
            m.commit_hold = cycle in (3, 4)
            b.set_csr_done(m.csr_done)
            b.set_sq_committed_empty(m.sq_committed_empty)
            b.set_fence_i_sync_done(m.fence_i_sync_done)
            dut.i_commit_hold.value = int(m.commit_hold)
            await b.wait_rising()
            state = m.serial_state
            for _ in range(2):
                assert m.can_commit() == (cycle == 5), (i, cycle, state)
                assert m.serial_state == state
            assert b.fence_i_sync_req == (req.is_fence_i and cycle >= 4)
            assert (
                b.sfence_window == m.sfence_window == (req.is_sfence_vma and cycle >= 4)
            )
            packet = b.read_commit()
            assert packet["valid"] == m.can_commit()
            if cycle == 5:
                retired = m.commit()
                assert (packet["pc"], packet["tag"]) == (req.pc, tag)
                assert retired.is_sfence_vma == req.is_sfence_vma
            else:
                assert m.advance() is None
            await b.wait_falling()
        assert b.empty and m.empty
        await b.step()
        await b.step()

    operands = ReorderBufferModel(sfence_operands=True)
    operands.allocate(AllocationRequest(is_fence_i=True, is_sfence_vma=True))
    assert operands.advance() is None and not bool(operands.sfence_window)
    operands.head_entry.sfence_ready = True
    assert operands.advance() is None and operands.sfence_window
    assert operands.can_commit() and operands.commit().is_sfence_vma


@cocotb.test()
async def test_replay_generations(dut: Any) -> None:
    """Hit observed sectors across CDB, faults, flush, reuse and both commit lanes."""
    b, m = await setup_test(dut)
    sector = 0x8000_0480
    for i, case in enumerate(
        ("same", "before", "prior_fault", "fault", "partial", "full", "other", "retire")
    ):
        pc = 0x2000 + 16 * i
        a = make_simple_alloc_request(pc, 5)
        load = AllocationRequest(pc=pc + 4, rs_type=RS_MEM, dest_reg=6, dest_valid=True)
        head, tag = m.allocate(a), m.allocate(load)
        assert head is not None and tag is not None
        (r1, t1, _), (r2, t2, _) = await drive_dual_alloc(b, a, load)
        assert r1 and r2 and (t1, t2) == (head, tag)
        m.observe_load(tag, sector + 24)
        fault = case in ("fault", "prior_fault")
        wb = CDBWrite(
            tag=tag, value=0xABCD + i, exception=fault, exc_cause=5 if fault else 0
        )
        if case not in ("same", "fault"):
            b.drive_cdb_write(wb)
            await b.step()
            b.clear_cdb_write()
            m.cdb_write(wb)
        cut = m.cut(sector + (32 if case == "other" else 0))
        assert set(cut) == (set() if case in ("other", "prior_fault") else {tag})
        if case == "prior_fault":
            # A late mark against an already faulted load cannot replace its cause.
            b.drive_replay([tag])
        elif case != "retire":
            b.drive_replay(cut)
        if case in ("same", "fault"):
            b.drive_cdb_write(wb)
        if case == "partial":
            b.drive_partial_flush(head)
        if case == "full":
            b.drive_full_flush()
        await b.wait_rising()
        assert not b.commit_valid and not b.read_commit_2()["valid"]
        await b.wait_falling()
        b.drive_replay()
        b.clear_cdb_write()
        b.clear_partial_flush()
        b.clear_full_flush()
        if case in ("same", "fault"):
            m.cdb_write(wb)
        if case == "partial":
            m.flush_partial(head)
        elif case == "full":
            m.flush_all()
        if case != "retire":
            m.apply_cut(cut)
        if case in ("partial", "full"):
            if case == "full":
                assert await drive_single_alloc(b, a) == m.allocate(a) == head
            load.pc += 4
            load.link_addr += 4
            assert await drive_single_alloc(b, load) == m.allocate(load) == tag
            m.apply_cut(cut)
            assert not m.entries[tag].exception
            wb = CDBWrite(tag=tag, value=0xBEEF + i)
            b.drive_cdb_write(wb)
            await b.step()
            b.clear_cdb_write()
            m.cdb_write(wb)
        # The cut is registered. Retirement on its own edge precedes the mark.
        if case == "retire":
            b.drive_replay(cut)
        first = CDBWrite(tag=head, value=0x777 + i)
        b.drive_cdb_write(first)
        m.cdb_write(first)
        await b.wait_rising()
        for packet in (b.read_commit(), b.read_commit_2()):
            assert packet["valid"] == m.can_commit(), (case, packet)
            if packet["valid"]:
                exp = m.commit()
                for key in ("pc", "tag", "dest_reg", "dest_valid", "value"):
                    assert packet[key] == getattr(exp, key), (case, packet, exp)
        await b.wait_falling()
        b.clear_cdb_write()
        b.drive_replay()
        if case == "retire":
            m.apply_cut(cut)
        assert b.empty == m.empty
        assert bool(m.trap) == (case in ("same", "before", "prior_fault", "fault"))
        if m.trap:
            assert m.trap == (load.pc, 5 if fault else 24)
            for _ in range(2):
                await b.wait_rising()
                assert b.trap_pending and (b.trap_pc, b.trap_cause) == m.trap
                assert not b.commit_valid and not b.read_commit_2()["valid"]
                assert m.advance() is None
                await b.wait_falling()
            b.drive_full_flush()
            await b.step()
            b.clear_full_flush()
            m.flush_all()
        assert b.empty and not b.trap_pending


# ============================================================================
# RVY: a carrier moves every bit of a value, not only the low 64
# ============================================================================
WIDE_VALUE = (
    (0x1_5A5A_A5A5_0F0F_F0F0_3C3C_C3C3 << 64) | 0x0123_4567_89AB_CDEF
) & MASK_VAL

if RVY:

    async def check_call_links(dut: Any, calls: tuple[tuple[bool, bool], ...]) -> None:
        """Check all six bypass reads across a full flush and immediate tag reuse."""
        dut_if, _ = await setup_test(dut)
        dut.i_commit_hold.value = 1
        held_tags = None
        for n, pair in enumerate(calls):
            # Change address, metadata and tag on each reuse. The two
            # slots share the PCC fields and have distinct link addresses.
            high = ((0x1234567 ^ n) << 65) | (((n + 1) & 1) << 64) | (0x8888 + n)
            dut.i_rvy_link_hi.value = high
            reqs = []
            for slot, call in enumerate(pair):
                pc = 0x1800 + 0x20 * n + 4 * slot
                reqs.append(
                    make_branch_request(
                        pc=pc,
                        predicted_taken=True,
                        predicted_target=pc + 16,
                        branch_target=pc + 16,
                        is_jal=True,
                        is_call=True,
                        link_addr=pc + 4,
                    )
                    if call
                    else make_simple_alloc_request(pc=pc, rd=5)
                )
            first, second = await drive_dual_alloc(dut_if, reqs[0], reqs[1])
            assert first[0] and second[0]
            tags = (first[1], second[1])
            if held_tags is not None:
                assert tags == held_tags
            held_tags = tags
            expected = tuple(
                ((high << 64) | req.link_addr) if req.is_jal else 0 for req in reqs
            )
            dut.i_rvy_link_hi.value = 0
            dut_if.set_bypass_tags(tags * 3)
            await Timer(100, unit="ps")
            assert dut_if.read_bypass_values() == expected * 3
            # The flush coincides with the pending write's drain. Reuse
            # the addresses on the first allocation edge afterwards.
            dut_if.drive_full_flush()
            await dut_if.step()
            dut_if.clear_full_flush()
            assert dut_if.empty

    @cocotb.test()
    async def test_rvy_call_link_reuse(dut: Any) -> None:
        """A tagged call in either slot keeps its whole link across reuse."""
        await check_call_links(dut, ((True, False), (False, True), (True, False)))

    @cocotb.test()
    async def test_rvy_two_call_links(dut: Any) -> None:
        """The unrestricted four-bank ROB accepts two call links together."""
        await check_call_links(dut, ((True, True), (True, True)))

    @cocotb.test()
    async def test_wide_cdb_value_to_commit(dut: Any) -> None:
        """A completion value reaches the commit output with every bit."""
        dut_if, _ = await setup_test(dut)
        dut_if.drive_alloc_request(make_simple_alloc_request(pc=0x1000, rd=5))
        await RisingEdge(dut_if.clock)
        await FallingEdge(dut_if.clock)
        dut_if.clear_alloc_request()
        dut_if.drive_cdb_write(CDBWrite(tag=0, value=WIDE_VALUE))
        seen = None
        for _ in range(6):
            await RisingEdge(dut_if.clock)
            commit = read_commit_output(dut)
            if commit["valid"]:
                seen = commit["value"]
                break
            await FallingEdge(dut_if.clock)
            dut_if.clear_cdb_write()
        assert seen == WIDE_VALUE, f"got {seen!r}"


# ============================================================================
# RVY: the system-register permission (ASR) of the PCC
# ============================================================================
# Every CSR address the core implements, with its ASR class
# (riscv-cheri riscv-unpriv-integration.adoc, "ASR-permission"):
#   "any"   - a privileged CSR: every access needs ASR
#   "write" - a thread identifier CSR: only a write needs ASR
#   "none"  - an unprivileged CSR: no access needs ASR
#   "debug" - a debug CSR: legal only in Debug Mode, which grants ASR
# The third field says whether an M-mode read is legal in this bench with ASR
# granted (it has no vector unit, and it is not in Debug Mode).
ASR_CLASS_TABLE: list[tuple[str, int, str, bool]] = (
    [
        ("fflags", 0x001, "none", True),
        ("frm", 0x002, "none", True),
        ("fcsr", 0x003, "none", True),
        ("vstart", 0x008, "none", False),
        ("vxsat", 0x009, "none", False),
        ("vxrm", 0x00A, "none", False),
        ("vcsr", 0x00F, "none", False),
        ("utidc", 0x07F, "write", True),
        ("cycle", 0xC00, "none", True),
        ("time", 0xC01, "none", True),
        ("instret", 0xC02, "none", True),
    ]
    + [(f"hpmcounter{n}", 0xC00 + n, "none", True) for n in range(3, 32)]
    + [
        ("vl", 0xC20, "none", False),
        ("vtype", 0xC21, "none", False),
        ("vlenb", 0xC22, "none", False),
        ("sstatus", 0x100, "any", True),
        ("sie", 0x104, "any", True),
        ("stvec", 0x105, "any", True),
        ("scounteren", 0x106, "any", True),
        ("senvcfg", 0x10A, "any", True),
        ("sscratch", 0x140, "any", True),
        ("sepc", 0x141, "any", True),
        ("scause", 0x142, "any", True),
        ("stval", 0x143, "any", True),
        ("sip", 0x144, "any", True),
        ("stimecmp", 0x14D, "any", True),
        ("siselect", 0x150, "any", True),
        ("sireg", 0x151, "any", True),
        ("stopei", 0x15C, "any", True),
        ("stidc", 0x17F, "write", True),
        ("satp", 0x180, "any", True),
        ("scountovf", 0xDA0, "any", True),
        ("stopi", 0xDB0, "any", True),
        ("mstatus", 0x300, "any", True),
        ("misa", 0x301, "any", True),
        ("medeleg", 0x302, "any", True),
        ("mideleg", 0x303, "any", True),
        ("mie", 0x304, "any", True),
        ("mtvec", 0x305, "any", True),
        ("mcounteren", 0x306, "any", True),
        ("mvien", 0x308, "any", True),
        ("mvip", 0x309, "any", True),
        ("menvcfg", 0x30A, "any", True),
        ("mcountinhibit", 0x320, "any", True),
    ]
    + [(f"mhpmevent{n}", 0x320 + n, "any", True) for n in range(3, 32)]
    + [
        ("mscratch", 0x340, "any", True),
        ("mepc", 0x341, "any", True),
        ("mcause", 0x342, "any", True),
        ("mtval", 0x343, "any", True),
        ("mip", 0x344, "any", True),
        ("miselect", 0x350, "any", True),
        ("mireg", 0x351, "any", True),
        ("mtopei", 0x35C, "any", True),
        ("mtidc", 0x37F, "write", True),
        ("dcsr", 0x7B0, "debug", False),
        ("dpc", 0x7B1, "debug", False),
        ("dscratch0", 0x7B2, "debug", False),
        ("dscratch1", 0x7B3, "debug", False),
        ("ddata", 0x7B4, "debug", False),
        ("drootcsel", 0x7BD, "debug", False),
        ("drootc", 0x7BE, "debug", False),
        ("mperfsel", 0x7C0, "any", True),
        ("mperfctl", 0x7C1, "any", True),
        ("mcycle", 0xB00, "any", True),
        ("minstret", 0xB02, "any", True),
    ]
    + [(f"mhpmcounter{n}", 0xB00 + n, "any", True) for n in range(3, 32)]
    + [
        ("mvendorid", 0xF11, "any", True),
        ("marchid", 0xF12, "any", True),
        ("mimpid", 0xF13, "any", True),
        ("mhartid", 0xF14, "any", True),
        ("mconfigptr", 0xF15, "any", True),
        ("mtopi", 0xFB0, "any", True),
        ("mperfdata", 0xFC0, "any", True),
        ("mperfdatah", 0xFC1, "any", True),
        ("mperfcount", 0xFC2, "any", True),
    ]
)


@cocotb.test(skip=not RVY)
async def test_hpm_user_alias_allocation_masks(dut: Any) -> None:
    """Each HPM alias uses its own allocation-time permission bit."""
    await _check_counter_user_alias_masks(dut, range(3, 11), (11, 31))


def asr_needed(asr_class: str, write_intent: bool) -> bool:
    """Whether an access of this class needs ASR outside Debug Mode."""
    return asr_class in ("any", "debug") or (asr_class == "write" and write_intent)


async def alloc_faults(
    dut: Any,
    dut_if: ReorderBufferInterface,
    req: AllocationRequest,
    *,
    asr_denied: bool,
    debug_mode: bool = False,
    complete: bool = True,
    tidc_blocked: int = 0,
) -> tuple[bool, int, bool]:
    """Allocate req from reset and return (fault, cause, started).

    complete broadcasts the entry's completion, which a CSR needs before the
    serializer takes it; an xRET is done at allocation and takes none.
    """
    await dut_if.reset_dut(RESET_CYCLES)
    dut.i_priv.value = PRIV_M
    dut.i_priv_is_u.value = 0
    dut.i_debug_mode.value = int(debug_mode)
    dut.i_rvy_asr_denied.value = int(asr_denied)
    dut.i_rvy_tidc_blocked.value = tidc_blocked
    tag = await drive_single_alloc(dut_if, req)
    if complete:
        dut_if.drive_cdb_write(CDBWrite(tag=tag, value=0))
    await RisingEdge(dut_if.clock)
    await FallingEdge(dut_if.clock)
    dut_if.clear_cdb_write()
    started = dut_if.csr_start or dut_if.mret_start
    return dut_if.trap_pending, dut_if.trap_cause, started


if RVY:

    @cocotb.test()
    async def test_rvy_asr_class_of_every_csr(dut: Any) -> None:
        """Each CSR access is refused without ASR exactly as its class says.

        A refused access is an illegal instruction (cause 2) recorded at
        allocation, so the CSR operation never starts and has no side effect.
        """
        dut_if, _ = await setup_test(dut)
        addresses = [row[1] for row in ASR_CLASS_TABLE]
        assert len(set(addresses)) == len(addresses), "duplicate address in the table"
        checked = 0
        for name, addr, asr_class, m_read_legal in ASR_CLASS_TABLE:
            for write_intent in (False, True):
                req = AllocationRequest(
                    pc=0x2200,
                    dest_reg=6,
                    dest_valid=True,
                    is_csr=True,
                    csr_addr=addr,
                    csr_write_intent=write_intent,
                    csr_op=1 if write_intent else 0,
                )
                base_fault, _, base_started = await alloc_faults(
                    dut, dut_if, req, asr_denied=False
                )
                if not write_intent:
                    assert base_fault == (not m_read_legal), (name, base_fault)
                assert base_started == (not base_fault), name
                fault, cause, started = await alloc_faults(
                    dut, dut_if, req, asr_denied=True
                )
                expect = base_fault or asr_needed(asr_class, write_intent)
                assert fault == expect, (name, hex(addr), write_intent, fault)
                assert started == (not expect), (name, hex(addr), write_intent)
                if fault:
                    assert cause == EXC_ILLEGAL_INSTR, (name, cause)
                checked += 1
        assert checked == 2 * len(ASR_CLASS_TABLE)
        cocotb.log.info("checked %d CSR accesses", checked)

    @cocotb.test()
    async def test_rvy_tidc_stateen_blocks(dut: Any) -> None:
        """Smstateen's TIDC blocks refuse stidc ([0]) and utidc ([1]) only.

        csr_file folds the privilege, mstateen0.TIDC and sstateen0.TIDC into
        i_rvy_tidc_blocked; a blocked access is an illegal instruction
        recorded at allocation, and no other CSR is affected.
        """
        dut_if, _ = await setup_test(dut)
        targets = {"stidc": 0b01, "utidc": 0b10}
        csrs = (
            ("stidc", 0x17F),
            ("utidc", 0x07F),
            ("mtidc", 0x37F),
            ("sscratch", 0x140),
        )
        for name, addr in csrs:
            for blocked in range(4):
                for write_intent in (False, True):
                    req = AllocationRequest(
                        pc=0x2200,
                        dest_reg=6,
                        dest_valid=True,
                        is_csr=True,
                        csr_addr=addr,
                        csr_write_intent=write_intent,
                        csr_op=1 if write_intent else 0,
                    )
                    fault, cause, started = await alloc_faults(
                        dut, dut_if, req, asr_denied=False, tidc_blocked=blocked
                    )
                    expect = bool(blocked & targets.get(name, 0))
                    assert fault == expect, (name, blocked, write_intent, fault)
                    assert started == (not expect), (name, blocked, write_intent)
                    if fault:
                        assert cause == EXC_ILLEGAL_INSTR, (name, cause)

    @cocotb.test()
    async def test_rvy_asr_debug_mode_grants(dut: Any) -> None:
        """Debug Mode grants ASR: debug and privileged CSRs stay accessible."""
        dut_if, _ = await setup_test(dut)
        for name, addr, asr_class, _ in ASR_CLASS_TABLE:
            if asr_class not in ("debug", "write") and name not in (
                "mstatus",
                "stopei",
                "mtopei",
            ):
                continue
            req = AllocationRequest(
                pc=0x2200,
                dest_reg=6,
                dest_valid=True,
                is_csr=True,
                csr_addr=addr,
                csr_write_intent=True,
                csr_op=1,
            )
            fault, _, started = await alloc_faults(
                dut, dut_if, req, asr_denied=True, debug_mode=True
            )
            assert not fault and started, (name, hex(addr))

    @cocotb.test()
    async def test_rvy_asr_xret(dut: Any) -> None:
        """MRET and SRET need ASR; DRET does not."""
        dut_if, _ = await setup_test(dut)
        cases = [
            ("mret", dict(is_mret=True), False, True),
            ("sret", dict(is_mret=True, is_sret=True), False, True),
            ("dret", dict(is_mret=True, is_dret=True), True, False),
        ]
        for name, flags, debug_mode, needs_asr in cases:
            req = AllocationRequest(pc=0x2300, **flags)
            fault, _, started = await alloc_faults(
                dut,
                dut_if,
                req,
                asr_denied=False,
                debug_mode=debug_mode,
                complete=False,
            )
            assert not fault and started, name
            fault, cause, started = await alloc_faults(
                dut, dut_if, req, asr_denied=True, debug_mode=debug_mode, complete=False
            )
            assert fault == needs_asr, name
            assert started == (not needs_asr), name
            if fault:
                assert cause == EXC_ILLEGAL_INSTR, name
