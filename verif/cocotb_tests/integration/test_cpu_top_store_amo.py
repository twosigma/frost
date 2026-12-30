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

"""Exercise the shared write port as the last older store drains before an AMO."""

from typing import Any, NamedTuple

import cocotb

from cocotb_tests.integration.test_cpu_top import (
    NORMAL_CACHE,
    System,
    addi,
    load,
    store,
)
from cocotb_tests.integration.test_cpu_top_writethrough import atomic


class Timing(NamedTuple):
    """Observed cycles of the AMO head, store response, drain and AMO read."""

    head: int
    response: int
    drain: int
    launch: int


def _read_address_this_cycle(s: System) -> int | None:
    """Find the cycle's single accepted AR in the AXI transaction log."""
    for cycle, kind, addr, *_ in reversed(s.transactions):
        if cycle != s.cycle:
            break
        if kind == "read":
            return addr
    return None


async def _run_handoff(
    dut: Any, cached_store: bool, release: int | None, *, adjacent: bool = False
) -> Timing:
    s = System(dut)
    ddr, normal = 0x8000_0000, 0x5000
    sq_base, amo_addr = (ddr, normal) if cached_store else (normal, ddr)
    sq_reg, amo_reg = (4, 5) if cached_store else (5, 4)
    first, last = sq_base + 8, sq_base + 24
    old, increment = 0x1234_5678_9ABC_FFFE, 0x35
    first_data, last_data = 0x135, 0x246
    result = old + increment
    s.memory.update(
        {amo_addr + n: byte for n, byte in enumerate(old.to_bytes(8, "little"))}
    )
    # Start the AMO's fetch block after SD. During the sweep DIVU keeps the
    # AMO in the ROB until its fetch has cleared the shared response path.
    delay = [] if adjacent else [0x0284D4B3]  # divu x9,x9,x8
    fetch = s.boot + 32
    amo_pc = fetch + 4 * len(delay)
    s.program(
        [
            0x400000B7,  # x1 = Device base
            0x00109213,  # slli x4, x1, 1 (DDR)
            0x000052B7,  # x5 = Normal base
            addi(6, 0, first_data),
            addi(7, 0, last_data),
            addi(8, 0, increment),
            addi(9, 0, -1),
            store(6, sq_reg, 8, 3),
            *delay,
            atomic(0, 9, amo_reg, 8),  # amoadd.d x9, x8, (amo_reg)
            store(7, sq_reg, 24, 3),
            0x0FF0000F,  # fence iorw, iorw
            load(10, amo_reg, 0, 3),
            load(11, sq_reg, 8, 3),
            load(12, sq_reg, 24, 3),
            *[store(reg, 1, 8 * (reg - 9), 3) for reg in range(9, 13)],
            0x0000006F,
        ]
    )
    await s.reset()
    await s.start_with_memory()
    cpu = dut.hart.cpu_inst
    router = cpu.data_mem_request_router_inst
    l1d = dut.hart.gen_coherent_tier.hart_cache.l1d
    reports = [
        (s.device_base + 8 * i, value)
        for i, value in enumerate((old, result, first_data, last_data))
    ]
    expected = [(first, first_data), (amo_addr, result), (last, last_data), *reports]
    writes: list[tuple[bool, int, int, int]] = []
    completions: list[str] = []
    head = response = drain = launch = 0
    fill_id: int | None = None

    def observe() -> None:
        nonlocal head, response, drain, launch
        at_head = bool(cpu.head_valid.value and cpu.rob_head_is_amo.value)
        if at_head and not head:
            assert int(cpu.rob_head_fallthrough_pc.value) == amo_pc + 4
            head = s.cycle
        if cached_store:
            if s.r and s.r[1] == fill_id and dut.o_axi_rready.value:
                assert not response
                response = s.cycle
            if l1d.store_pop.value and not drain:
                drain = s.cycle
        else:
            if s.b and s.b[3] == first and dut.o_axi_bready.value:
                assert not response
                response = s.cycle
            if router.o_sq_mem_write_done.value and not drain:
                drain = s.cycle
        if at_head and not drain:
            assert not cpu.sq_committed_empty.value
        if cpu.u_tomasulo.u_lq.amo_launch.value:
            assert not launch and at_head and cpu.sq_committed_empty.value
            assert 0 < response < drain < s.cycle
            launch = s.cycle

        cached = int(router.o_data_mem_cached_byte_wr_en.value)
        uncached = int(router.o_uncached_write_byte_en.value)
        if cached or uncached:
            assert not (cached and uncached)
            assert len(writes) == len(completions)
            assert bool(router.amo_mem_write_en.value) == (len(writes) == 1)
            assert bool(router.sq_mem_write_en.value) == (len(writes) != 1)
            data = (
                router.o_data_mem_cached_wr_data
                if cached
                else router.o_data_mem_wr_data
            )
            writes.append(
                (
                    bool(cached),
                    int(router.o_data_mem_addr.value),
                    cached or uncached,
                    int(data.value),
                )
            )
        sq_done = bool(router.o_sq_mem_write_done.value)
        amo_done = bool(router.o_amo_mem_write_done.value)
        if sq_done or amo_done:
            assert not (sq_done and amo_done)
            assert len(writes) == len(completions) + 1
            is_cached, addr, _, _ = writes[-1]
            if is_cached:
                assert router.i_cached_write_done.value
            else:
                assert s.completed_writes and s.completed_writes[-1][1] == addr
            completions.append("AMO" if amo_done else "SQ")

    s.before_edge = observe
    for _ in range(3000):
        await s.step()
        # Retarget only queued responses, before VALID is presented.
        addr = _read_address_this_cycle(s)
        if addr is not None:
            due, ident, value, status = s.reads[-1]
            if addr == fetch and not adjacent:
                due += 160
            if cached_store and addr == ddr:
                assert fill_id is None
                fill_id = ident
                if release is not None:
                    due = release
            elif cached_store and due == release:
                # Keep a younger instruction fetch off the selected R edge.
                due += 1
            assert due > s.cycle
            s.reads[-1] = (due, ident, value, status)
        if not cached_store and s.effects and s.effects[-1][:2] == (s.cycle, first):
            if release is not None:
                assert release > s.cycle
                _, ident, status, addr = s.replies[-1]
                s.replies[-1] = (release, ident, status, addr)
        if len(completions) == len(expected):
            break
    else:
        raise AssertionError((writes, completions, s.transactions[-10:]))

    # Check both the port and architectural readback. A dirty DDR line need
    # not have reached backing memory at the fence.
    assert writes == [(addr >= ddr, addr, 0xFF, value) for addr, value in expected]
    assert completions == ["SQ", "AMO", "SQ"] + ["SQ"] * len(reports)
    external = [(addr, value) for addr, value in expected if addr < ddr]
    assert [(addr, value) for _, addr, value in s.effects] == external
    assert [addr for _, addr in s.completed_writes] == [addr for addr, _ in external]
    timing = Timing(head, response, drain, launch)
    dut._log.info("First SD at %#x, release %s, observed %s", first, release, timing)
    assert 0 < head < launch and 0 < response < drain < launch, timing
    return timing


@cocotb.test()
async def memory_if_last_store_to_amo_handoff(dut: Any) -> None:
    """Sweep the first store's fill or B across the AMO's arrival at the ROB head."""
    for cached_store in (True, False):
        adjacent = await _run_handoff(dut, cached_store, None, adjacent=True)
        buffered = cached_store or NORMAL_CACHE
        if buffered:
            assert adjacent.head < adjacent.drain, adjacent
        reference = await _run_handoff(dut, cached_store, None)
        assert reference.drain < reference.head - 8, reference
        # Sweep both the AXI transfer and its effect at the CPU. For a
        # cached SD that effect is installation, after its early SQ ack.
        latency = reference.drain - reference.response
        offsets = set()
        for offset in range(-8 - latency, 9):
            release = reference.head + offset
            actual = await _run_handoff(dut, cached_store, release)
            assert actual.response == release, actual
            offsets.add(actual.response - actual.head)
            if buffered:
                assert actual.response - actual.head == offset, actual
                assert actual.drain - actual.head == offset + latency, actual
            else:
                # A strict uncached SD cannot retire before B. Delaying B
                # beyond the reference head must delay the head itself.
                assert actual.drain < actual.head, actual
                assert actual.head >= reference.head, actual
        if not buffered:
            assert -8 in offsets and max(offsets) < 0, offsets
            dut._log.info(
                "Strict SD waits for B. Actual B offsets from AMO head %s",
                sorted(offsets),
            )
