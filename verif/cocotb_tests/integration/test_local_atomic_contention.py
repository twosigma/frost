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

"""Exercise CPU SC completion while the cache defers competing home work."""

from collections.abc import Callable
from typing import Any

import cocotb

from cocotb_tests.cache.l2_index import l2_alias, l2_set
from cocotb_tests.cache.test_coherence_home import CTAG_BITS, unpack
from cocotb_tests.integration.lrsc_progress import (
    BASE,
    COLD,
    FORMS,
    ORDERS,
    PAGE,
    Loop,
    bnez,
    sector,
)
from cocotb_tests.integration.memory_order import (
    DELAYS,
    NOP,
    SPIN,
    CoherentTrace,
    FetchGate,
    atomic,
    put,
    signals,
)
from cocotb_tests.integration.test_coherent_cpu_faults import System, literal
from cocotb_tests.integration.test_cpu_top import (
    _jal_x0,
    addi,
    csr,
    load,
    pointers,
    store,
    trap_program,
)
from encoders.instruction_encode import enc_b, enc_fence, enc_i_jalr, enc_lui


# The older load and the LR occupy different L1D and home sets.
_BLOCK_OFFSET = 64
_SC_TIMEOUT = 20000


def local_sc_sequence() -> list[int]:
    """Keep SC off the ROB head with an older load from a different set."""
    return [
        atomic(2, 6, 4, 0, 3),
        load(9, 4, _BLOCK_OFFSET, 3),
        addi(7, 0, 99),
        atomic(3, 6, 4, 7, 3),
        load(8, 5, 0, 3),
    ]


async def _stage_sc(
    s: System,
    address: int,
    younger: int,
    ready: Callable[[], bool] | None = None,
) -> tuple[int, int, int]:
    """Hold retirement until the younger response can compete with SC.

    The two AXI reads can arrive in either order. Return the older one
    to let SC arm. The caller releases the younger response at the
    arm or lookup handshake, depending on the contention being tested.
    """
    older = address + _BLOCK_OFFSET
    pending: dict[int, tuple[int, int, int]] = {}
    cpu = s.dut.hart.cpu_inst
    while s.cycle < _SC_TIMEOUT:
        await s.step()
        if s.accepted_read and s.accepted_read[0] in (older, younger):
            addr, ident = s.accepted_read
            assert addr not in pending
            # System.step appends the response for the accepted AR.
            _, rid, value, status = s.reads.pop()
            assert rid == ident
            pending[addr] = (rid, value, status)
        if len(pending) == 2 and (ready is None or ready()):
            s.reads.append((s.cycle, *pending[older]))
            return pending[younger]
        assert not int(cpu.coherent_arm_valid.value)
    raise AssertionError(f"SC setup did not finish: {pending=} {s.transactions[-20:]}")


@cocotb.test()
async def sc_retires_with_held_probe_grant_and_control_entry(dut: Any) -> None:
    """Complete a protected SC beside a younger same-set fill and DMA probe."""
    for debug in (False, True):
        s = System(dut)
        address = 0x80000000
        other = address + 256
        cache = dut.hart.gen_coherent_tier.hart_cache.l1d
        cpu = dut.hart.cpu_inst
        body = literal(4, address) + literal(5, other) + pointers(4, 5)
        body += [addi(7, 0, 11), store(7, 4, 0, 3)]
        body += [addi(2, 0, 8), csr(0, 2, 0x304), csr(0, 2, 0x300)]
        body += local_sc_sequence() + [SPIN]
        trap_program(s, body)
        await s.reset()
        await s.start_with_memory()
        arm_cycle: int | None = None
        dma_offered = False
        control_offered = False
        local_seen = False
        writes = 0
        sc_tag: int | None = None
        committed = False
        overlap_phases: set[int] = set()

        def observe() -> None:
            nonlocal local_seen, writes, sc_tag, committed, arm_cycle
            if arm_cycle is None and int(cpu.coherent_arm_valid.value):
                arm_cycle = s.cycle
            if int(cache.i_sc_valid.value) and int(cache.o_sc_ready.value):
                assert arm_cycle is not None and sc_tag is None
                sc_tag = int(cache.i_sc_tag.value)
            if int(cpu.o_coherent_sc_commit.value):
                assert not committed and int(cpu.head_tag.value) == sc_tag
                committed = True
            local = bool(int(cache.atomic_local_q.value))
            local_seen |= local
            if local and int(cache.i_p_valid.value) and int(cache.grant_valid.value):
                ep = int(cache.grant_pick.value)
                assert ep and int(cache.ld_line_q[ep].value) == other >> 5
                assert not int(cache.o_p_ready.value)
                assert not int(cache.o_cut_hold.value)
                assert not int(cache.grant_ready.value)
                assert control_offered
                overlap_phases.add(int(cache.phase_q.value))
            if int(cache.atomic_done_q.value):
                assert committed and int(cache.o_sc_write_tag.value) == sc_tag
                writes += 1
            if int(cpu.coherent_atomic_active.value):
                assert not int(cpu.trap_taken.value) and not int(dut.o_dbg_parked.value)

        s.before_edge = observe
        held_read: tuple[int, int, int] | None = await _stage_sc(s, address, other)
        while s.cycle < _SC_TIMEOUT:
            if sc_tag is not None and held_read is not None:
                s.reads.append((s.cycle, *held_read))
                held_read = None
            if arm_cycle is not None and not dma_offered:
                dut.i_coherent_req_addr.value = address
                dut.i_coherent_req_id.value = 3
                dut.i_coherent_req_write.value = 0
                dut.i_coherent_req_valid.value = 1
                dma_offered = True
            if s.coherent_requests:
                dut.i_coherent_req_valid.value = 0
            if int(cache.atomic_local_q.value) and not control_offered:
                if debug:
                    dut.i_dbg_haltreq.value = 1
                else:
                    dut.i_interrupts.value = 1
                control_offered = True
            entered = (
                int(dut.o_dbg_parked.value)
                if debug
                else any(addr == 0x40000020 for _, addr, _ in s.effects)
            )
            if entered and s.coherent_responses:
                break
            await s.step()
        else:
            raise AssertionError(
                f"SC contention did not finish: {arm_cycle=} {sc_tag=} {local_seen=} "
                f"{overlap_phases=} {writes=} requests={s.coherent_requests} responses={s.coherent_responses}"
            )
        dut._log.info(
            "SC contention debug=%s overlap_phases=%s", debug, sorted(overlap_phases)
        )
        assert committed and local_seen and control_offered and writes == 1
        assert {5, 6, 13} <= overlap_phases, overlap_phases
        if not debug:
            assert [v for _, a, v in s.effects if a == 0x40000010] == [(1 << 63) | 3]
        assert s.coherent_responses == [(3, 99, 0)]
        assert not int(cache.o_atomic_live.value)


def _sc_state(t: CoherentTrace) -> tuple[int, ...]:
    """Sample write completion, reservation validity and queued SCs."""
    return (
        *signals(t.cache, "atomic_written_q o_sc_write_done"),
        int(t.wrapper.sc_clear_reservation.value),
        *signals(t.lq, "reservation_clear_q o_reservation_valid"),
        int(t.sq.o_committed_empty.value),
        int(t.cache.atomic_sc_selected.value),
        (int(t.sq.sq_valid.value) & int(t.sq.sq_is_sc.value)).bit_count(),
    )


@cocotb.test()
async def lrsc_install_vs_done_edge(dut: Any) -> None:
    """Compare array acceptance, registered done and the LQ clear for two queued SCs."""
    addr = 0x81000000
    for local in (True, False):
        for nops in range(3):
            for delay in DELAYS:
                s = System(dut)
                put(s, addr, 8)
                setup = literal(10, addr) + pointers(10)
                setup += [addi(11, 0, 9), addi(12, 0, 10)]
                if local:
                    setup += [addi(7, 0, 8), store(7, 10, 0, 3), 0x0FF0000F]
                pc = s.boot + 4 * len(setup)
                s.program(
                    setup
                    + [atomic(2, 5, 10, 0, 3), atomic(3, 6, 10, 11, 3)]
                    + [NOP] * nops
                    + [atomic(3, 7, 10, 12, 3), SPIN]
                )
                await s.reset()
                t = CoherentTrace(s, delay)
                c = t.cache
                samples: dict[int, list[tuple[int, ...]]] = {}
                edge = None
                grant = False
                overlap = False

                def observe() -> None:
                    nonlocal edge, grant, overlap
                    if int(c.grant_install.value) and int(c.acquisition_sc_q.value):
                        grant = True
                    state = _sc_state(t)
                    overlap |= state[-1] == 2
                    if signals(c, "operation_q phase_q update_complete") == (5, 6, 1):
                        assert edge is None
                        edge = s.cycle
                    if (t.installs and s.cycle == t.installs[0].cycle) or (
                        edge and s.cycle in (edge, edge + 1)
                    ):
                        samples[s.cycle] = [state]

                t.monitor = observe
                end = pc + 8 + 4 * nops
                while not t.done or not any(r.pc == end for r in t.commits):
                    await t.tick(t.start + 8192, "two SCs")
                    if s.cycle in samples:
                        samples[s.cycle].append(_sc_state(t))
                for _ in range(128):
                    await t.tick(t.start + 8192 + 128, "quiet tail")
                t.monitor = None
                final = await t.dma(addr)
                seq = [r for r in t.commits if r.pc in (pc, pc + 4, end)]
                dut._log.info(
                    "queued SC B=%#x initial=8 local=%s grant=%s overlap=%s nops=%d delay=%d "
                    "pre/post(written,done,clear,clear_q,valid,empty,selected,queued)=%s %s",
                    addr,
                    local,
                    grant,
                    overlap,
                    nops,
                    delay,
                    samples,
                    list(t.events),
                )
                assert [(r.rd, r.value) for r in seq] == [(5, 8), (6, 0), (7, 1)]
                assert len(t.installs) == 1 and final == 9 and grant != local
                install = t.installs[0]
                assert install[1:] == (seq[1].tag, addr, 0xFF, 9, local)
                assert (
                    edge is not None
                    and install.cycle < edge
                    and t.done == [(edge + 1, seq[1].tag)]
                )
                assert [tag for _, tag, _, _ in t.selections] == [seq[1].tag]
                assert seq[2].cycle > edge + 1
                assert samples[install.cycle][0][4] == 1
                assert samples[edge][0][:5] == (0, 0, 0, 0, 1)
                assert (
                    samples[edge][1][:5] == samples[edge + 1][0][:5] == (1, 1, 1, 0, 1)
                )
                assert samples[edge + 1][1][1:5] == (0, 0, 1, 0)
                assert overlap


def _split_program(s: System, loop: Loop, state: int, train: int | None) -> None:
    """Map adjacent 4 KiB executable leaves and enter S mode with a cold SC page."""
    setup = literal(10, loop.addr) + literal(11, COLD) + pointers(10, 11)
    setup += [addi(7, 0, 1)]
    if state == 3:
        setup += [addi(8, 0, 8), store(8, 10, 0, loop.size), 0x0FF0000F]
    elif state == 2:
        setup += [load(8, 10, 0, loop.size), 0x0FF0000F]
    if train is not None:
        # Enter at BNE once. On fall-through use a different load address
        # and redirect to LR. The measured fall-through is still cold.
        setup += [addi(6, 0, train), addi(12, 0, 1 - train)]
        if not train:
            setup += [addi(11, 11, 128)] + pointers(11)
        setup += [_jal_x0(loop.branch - s.boot - len(setup) * 4)]
        stub = [bnez(12, 8), SPIN, addi(12, 0, 0), addi(11, 11, -128)] + pointers(11)
        s.program(
            stub + [_jal_x0(loop.lr - loop.exit - 4 - 4 * len(stub))], loop.exit + 4
        )
    else:
        root, middle, leaves = 0x83000000, 0x83001000, 0x83002000
        put(s, root + 16, (middle >> 2) | 1)
        for page in (BASE, COLD):
            put(s, middle + ((page >> 21) & 511) * 8, ((page & ~0x1FFFFF) >> 2) | 0xC7)
        put(s, middle + ((PAGE >> 21) & 511) * 8, (leaves >> 2) | 1)
        for page in (PAGE - 4096, PAGE):
            put(s, leaves + ((page >> 12) & 511) * 8, (page >> 2) | 0xCB)
        setup += literal(13, (8 << 60) | (root >> 12)) + [csr(0, 13, 0x180), 0x12000073]
        setup += literal(13, 0x800) + [csr(0, 13, 0x300)]
        setup += literal(13, loop.lr) + pointers(13)
        setup += [csr(0, 13, 0x341), 0x30200073]
    s.program(setup)


async def _split_trial(
    dut: Any,
    form: str,
    size: int,
    order: tuple[int, int],
    state: int,
    delays: tuple[int, int, int],
    interfere: bool,
    train: int | None = None,
) -> None:
    """Require a completed coherent byte write before the first SC may select."""
    s = System(dut)
    s.boot = 0x82000000
    loop = Loop(s, BASE + 32 - (1 << size), size, form, order)
    _split_program(s, loop, state, train)
    await s.reset()
    fetch, walk, data = delays
    t = CoherentTrace(s, data)
    loop.attach(t)
    sc_delay = 128 if interfere else fetch

    def latency(addr: int) -> int:
        if addr == PAGE:
            return 1 + sc_delay
        if addr >> 24 == 0x83:
            return 1 + walk
        return 1 + (fetch if addr >> 24 == 0x82 else data)

    s.read_delay = latency
    entry = t.start
    if train is None:
        while not any(r.value == loop.lr and r.rd == 13 for r in t.commits):
            await t.tick(t.start + 65536, "set loop entry")
        entry = s.cycle
    deadline = entry + 32768
    if interfere:
        while not loop.loads:
            await t.tick(entry + 8192, "initial LR")
        assert not t.selections and loop.loads[0].value == 8
        lane = loop.addr % 32
        t.offer(BASE, 40 << (8 * lane), 1 << lane)
        while not t.responses:
            await t.tick(entry + 8192, "intervening byte write")
        assert not t.selections and not loop.results, t.dump("missed LR/SC interval")
        while not loop.results:
            await t.tick(entry + 8192, "first SC")
        assert loop.results[0].value != 0 and not t.installs and not t.done
        while len(loop.loads) < 2:
            await t.tick(loop.results[0].cycle + 4096, "fresh LR")
        deadline = loop.loads[1].cycle + 32768
    if form not in FORMS:
        while s.cycle < deadline and not (loop.winner and t.done):
            await t.tick(deadline, "unconstrained observation")
        if not (loop.winner and t.done):
            assert not t.installs or (
                loop.winner and t.installs[0].tag == loop.winner.tag
            )
            dut._log.info(
                "%s control observation ended without a win %s", form, t.dump("end")
            )
            return
    await loop.finish(t, deadline)
    assert [r.value for r in loop.loads] == [8] + [40 if interfere else 8] * (
        len(loop.loads) - 1
    )
    assert loop.value == (41 if interfere else 9)
    final = await t.dma(BASE)
    dut._log.info(
        "split B=%#x initial=%064x form=%s size=%d order=%s state=%d training=%s "
        "fetch/walk/data=%s SCdelay=%d entry=%d image=%s replace/slots/drain/selected=%s "
        "lookups=%s retired=%s write=%s exit=%s pre-edge=%s",
        BASE,
        sector(loop.addr, size, 8),
        form,
        size,
        order,
        state,
        train,
        delays,
        sc_delay,
        entry,
        [hex(i) for i in loop.image],
        (loop.replace, loop.slots, loop.drain, loop.selected),
        loop.states,
        loop.results,
        t.done,
        loop.exited,
        list(t.events),
    )
    assert final == sector(loop.addr, size, loop.value)
    assert loop.states[0] == state
    if train is None:
        assert int(t.cpu.csr_priv.value) == 1
        assert {PAGE - 64, PAGE, 0x83002040} <= {
            a for _, op, a, *_ in s.transactions if op == "read"
        }
    else:
        assert any(
            r.pc == loop.branch and r.cycle < loop.loads[0].cycle for r in t.commits
        )


@cocotb.test()
async def lrsc_retry_16_fetch_split(dut: Any) -> None:
    """Check quiet and one-write retries across an executable page boundary."""
    for i, form in enumerate(FORMS):
        for j, size in enumerate((2, 3)):
            for k, order in enumerate(ORDERS):
                for m, delay in enumerate(DELAYS):
                    # Rotate the line state and the three independent services.
                    state = (0, 2, 3)[(i + j + k + m) % 3]
                    delays = (DELAYS[(i + m) % 3], DELAYS[(k + m) % 3], delay)
                    for interfere in (False, True):
                        await _split_trial(
                            dut, form, size, order, state, delays, interfere
                        )
    for delay in DELAYS:
        for train in (0, 1):
            await _split_trial(dut, "long", 3, ORDERS[1], 0, (delay,) * 3, False, train)


@cocotb.test()
async def lrsc_unconstrained_controls(dut: Any) -> None:
    """Observe 17-instruction and multiply loops without a progress verdict."""
    for form in ("seventeen", "mul"):
        for size in (2, 3):
            for delay in DELAYS:
                await _split_trial(dut, form, size, ORDERS[0], 0, (delay,) * 3, False)


async def _traffic_setup(
    dut: Any, delay: int, prefetch: int | None = None
) -> tuple[CoherentTrace, Loop, FetchGate]:
    """Keep setup code off the home path and stop at the LR fetch response."""
    s = System(dut)
    loop = Loop(s, sc=s.boot + 0x108)
    code = literal(10, BASE) + literal(11, COLD) + pointers(10, 11)
    if prefetch:
        # Three successive missing sectors train the L1D stream up to B.
        # Each returns zero. Chain their addresses so the fetch gate is
        # ready by the time the last demand starts the target prefetch.
        # With RVY the YADDRW that makes a3 a pointer reads a3, keeping the chain.
        add_a3 = [0x00C506B3] + pointers(13)  # add a3,a0,a2
        code += [load(12, 10, -96, 3)] + add_a3 + [load(12, 13, -64, 3)]
        code += add_a3 + [load(12, 13, -32, 3)]
    s.program(code + [_jal_x0(loop.lr - s.boot - 4 * len(code))])
    await s.reset()
    t = CoherentTrace(s, delay)
    loop.attach(t)
    gate = FetchGate(t, loop.lr, delay)
    if prefetch:
        # Give the target prefetch a valid victim before the stream confirms.
        assert await t.dma(prefetch) == 0
    await gate.ready()
    # Start the traffic once main memory is served, as it is from reset without RVY.
    while not s.memory_served():
        await t.tick(t.start + 65536, "capability tag clear")
    return t, loop, gate


def _target_prefetch(c: Any) -> int:
    """Identify a live prefetch endpoint by its stored sector address."""
    active = int(c.live.value) & int(c.ld_prefetch_q.value)
    return sum(
        1 << i
        for i in range(1, len(c.live))
        if active & (1 << i) and int(c.ld_line_q[i].value) == BASE >> 5
    )


async def _read_pressure(dut: Any, mode: str, delay: int, offset: int) -> None:
    """Track replacement decisions, LR retry opportunities and ordered DMA replies."""
    geometry = signals(dut, "L2_CACHE_BYTES L2_WAYS L2_LINE_BYTES")
    capacity, ways, line = geometry
    index = l2_set(BASE, *geometry)
    aliases = [
        l2_alias(BASE, BASE + i * capacity, *geometry) for i in range(1, ways + 2)
    ]
    assert line == 64 and len(set(aliases + [BASE])) == ways + 2
    assert all(l2_set(a, *geometry) == index for a in aliases)
    rotation = [a for alias in aliases for a in (alias, BASE)]
    t, loop, gate = await _traffic_setup(
        dut, delay, aliases[-1] if mode == "prefetch" else None
    )
    h, c, s = t.home, t.cache, t.s
    probes: list[int] = []
    allocated: dict[int, tuple[int, int, int, int]] = {}
    replacements: list[tuple[int, int, int, int, int]] = []
    # Count cycles with a missed LR out of credit separately from cycles
    # when the selector can choose it but dispatch is occupied.
    no_credit = eligible_wait = 0
    samples: list[tuple[int, ...]] = []

    def observe() -> None:
        nonlocal no_credit, eligible_wait
        if int(c.probe_capture.value) and int(c.o_cut_capture_address.value) == BASE:
            probes.append(s.cycle)
        if (
            int(h.array_response.value)
            and int(h.decision_fill.value)
            and int(h.array_state.value)
        ):
            query, victim, way = signals(h, "array_query array_addr array_way")
            if query in rotation:
                assert (
                    query != victim
                    and l2_set(victim, *geometry) == index
                    and way < ways
                )
                allocated[int(h.fill_free_index.value)] = (s.cycle, victim, query, way)
        # A good fill wakes on the first clock after array acceptance.
        # The victim decision can precede entry when prefetch is in flight.
        woke = int(h.fill_wake.value)
        for slot in tuple(allocated):
            if woke & (1 << slot):
                assert not int(h.fill_error_q.value) & (1 << slot)
                replacements.append((s.cycle - 1, *allocated.pop(slot)))
        credit, retry, live, ep_ok, wb, count, turn, miss, kinds, picked, selected = (
            signals(
                c,
                "retry_credit rd_atomic_retry_q live ep0_wb_ok wb_free read_probe_count_q local_turn_q rd_miss_q rd_kind_flat rd_pick idle_read_found",
            )
        )
        parked, wake, dispatch = signals(h, "waiting wake work_valid")
        lr = sum(1 << i for i in range(8) if (kinds >> (2 * i)) & 3 == 1) & int(
            c.rd_valid_q.value
        )
        eligible = lr & int(c.read_select.reference_eligible.value)
        ready, owned, waiting = signals(c.read_select, "i_ready i_owned i_waiting")
        no_credit += bool(lr & miss & ~(retry | ready | owned | waiting))
        eligible_wait += bool(eligible and not (selected and eligible & (1 << picked)))
        state = (
            (credit >> 1) & 1,
            retry,
            live,
            ep_ok,
            wb,
            count,
            turn,
            eligible,
            parked,
            wake,
            dispatch,
        )
        if not samples or state != samples[-1][1:]:
            samples.append((s.cycle, *state))
        t.history[-1] += (
            f" credit/retry/live/ep0/wb/probes/turn/eligible/parked/wake/dispatch={state}"
        )

    loop.extra = observe
    if mode == "dirty":
        await t.dma(aliases[-1], 0x35, 1)
    if mode == "prefetch":
        while not _target_prefetch(c):
            await t.tick(t.start + 4096, "target prefetch")
    begin = len(t.accepted)
    entry = None
    target = 0
    ready_at = None
    while not (loop.winner and t.done):
        count = len(t.accepted) - begin
        if not t.offered:
            t.offer(rotation[count % len(rotation)])
        if ready_at is None and count >= (1 if mode == "prefetch" else len(rotation)):
            ready_at = s.cycle + offset
        if entry is None and s.cycle == ready_at:
            target = _target_prefetch(c)
            entry = gate.release()
        await t.tick(
            entry + 32768 if entry is not None else t.start + 65536,
            "allocating DMA reads",
        )
    stop = s.cycle
    assert entry and loop.winner and entry < loop.winner.cycle <= stop
    await t.drain(stop + 4096)
    await loop.finish(t, entry + 32768)
    reads = t.responses[begin:]
    assert len(reads) == len(t.accepted) - begin
    for _, addr, data in reads:
        if addr == BASE:
            assert data in (sector(BASE, 3, 8), sector(BASE, 3, 9))
        else:
            assert data == (0x35 if mode == "dirty" and addr == aliases[-1] else 0)
    assert all(r.value == 8 for r in loop.loads)
    final = await t.dma(BASE)
    dut._log.info(
        "pressure B=%#x initial=%064x mode=%s delay=%d offset=%d geometry=%s set=%d rotation=%s "
        "entry=%d stop=%d prefetch=%x reads=%d probes=%s replacements=%s no_credit=%d eligible_wait=%d "
        "credit/retry/live/ep0/wb/probes/turn/eligible/parked/wake/dispatch=%s pre-edge=%s",
        BASE,
        sector(BASE, 3, 8),
        mode,
        delay,
        offset,
        geometry,
        index,
        list(map(hex, rotation)),
        entry,
        stop,
        target,
        len(reads),
        probes,
        replacements,
        no_credit,
        eligible_wait,
        samples,
        list(t.events),
    )
    assert final == sector(BASE, 3, 9)
    assert mode != "prefetch" or target
    assert mode != "dirty" or any(a == aliases[-1] for _, a in s.completed_writes)
    assert any(entry < n <= stop for n in probes)
    assert any(entry < n <= stop for n, *_ in replacements)
    assert any(entry < n <= stop for n, *_ in t.accepted[begin:])
    assert {a for _, a, _ in reads} == set(rotation)


@cocotb.test()
async def lrsc_read_pressure_replacement(dut: Any) -> None:
    """Require a completed increment while allocating reads replace the target set."""
    for mode in ("prefetch", "clean", "dirty"):
        for delay in DELAYS:
            for offset in (0, 1, 3, 7):
                await _read_pressure(dut, mode, delay, offset)


def _dma_install(t: CoherentTrace) -> tuple[int, int, int] | None:
    """Read an accepted DMAWrite update at the home array, including the upper sector."""
    h = t.home
    a = h.array
    if not (int(a.i_update_valid.value) and int(a.o_update_ready.value)):
        return None
    engine = int(a.i_update_token.value)
    if (
        engine >= len(h.engine_update)
        or (int(h.engine_opcode.value) >> (4 * engine)) & 15 != 8
    ):
        return None
    addr, mask, data = signals(a, "i_update_addr i_update_mask i_update_data")
    lane = addr % 64
    assert mask & (1 << lane)
    return t.s.cycle, addr, (data >> (8 * lane)) & 255


async def _write_stream(
    dut: Any, delta: int, gap: int, offset: int, delay: int, fetch_delay: int = 0
) -> bool:
    """Write one changing byte until the win, or for 256 clocks on the operand."""
    assert int(dut.L2_LINE_BYTES.value) == 64
    t, loop, gate = await _traffic_setup(dut, delay)
    s, c = t.s, t.cache
    addr = BASE + delta
    again = None
    wait = s.boot + 0x200
    resume = s.device_base + 8
    if delta:
        put(s, addr, sector(addr, 3, 0), 32)
    else:
        # A cold jump may fetch the wait loop before a replay redirects
        # to the first LR. Answer every fetch. A Device register supplies
        # the next PC only after the first result has been checked.
        again = Loop(s, sc=loop.sc + 0x1000)
        put(s, resume, wait)
        s.program([_jal_x0(wait - loop.exit - 4)], loop.exit + 4)
        s.program(
            [
                enc_lui(12, resume >> 12),
                load(12, 12, resume & 0xFFF, 3),
                enc_i_jalr(0, 12, 0),
            ],
            wait,
        )
    writes: list[tuple[int, int, int]] = []
    phases: list[tuple[int, ...]] = []

    def observe() -> None:
        if int(t.cpu.trap_taken.value):
            assert int(t.cpu.trap_target.value) == int(t.cpu.rob_trap_pc.value)
        commit = _dma_install(t)
        if commit:
            writes.append(commit)
            t.log(f"home {commit[1]:x}={commit[2]:x}")
        cut, admit, hold, staged, issue, replay, sc = (
            int(c.o_cut_hold.value),
            int(t.wrapper.coh_lq_admit_pulse.value),
            *signals(t.lq, "coh_launch_hold_q coh_staged_amo_lr o_mem_read_en"),
            int(t.wrapper.coh_replay_set_mask.value),
            int(c.i_sc_valid.value),
        )
        lr = issue and int(t.lq.sq_check_is_lr_q.value)
        state = (cut, admit, hold, staged, lr, replay, sc)
        if not phases or phases[-1][1:] != state:
            phases.append((s.cycle, *state))
        t.history[-1] += f" cut/admit/hold/staged/LR/replay/SC={state}"

    loop.extra = observe
    entry = gate.release(fetch_delay)
    while True:
        if delta and loop.winner and t.done:
            break
        if not delta and s.cycle == entry + 256:
            break
        next_offer = t.accepted[-1][0] + gap if t.accepted else entry + offset
        if not t.offered and s.cycle >= next_offer:
            t.offer(addr, (40 + len(t.accepted)) & 255, 1)
        await t.tick(entry + 32768, "byte stream")
    stop = s.cycle
    assert t.accepted and any(n <= stop and admit for n, _, admit, *_ in phases)
    await t.drain(stop + 4096)
    drained = s.cycle
    assert len(writes) == len(t.responses) == len(t.accepted)
    assert [(a, byte, 1) for _, a, byte in writes] == [
        (a, data, mask) for _, a, data, mask in t.accepted
    ]
    assert all(a == addr for _, a, _ in writes)
    if delta:
        assert loop.winner and loop.winner.cycle <= stop and t.done[0][0] <= stop
        await loop.finish(t, entry + 32768)
        assert all(r.value == 8 for r in loop.loads)
        assert await t.dma(BASE) == sector(BASE, 3, 9)
        assert await t.dma(addr) == sector(addr, 3, writes[-1][2])
    else:
        assert again
        while not loop.loads:
            await t.tick(drained + 4096, "control LR")
        while not loop.winner and loop.loads[-1].cycle <= drained:
            await t.tick(drained + 4096, "post-drain retry")
        fresh = loop.loads[-1].cycle > drained
        deadline = loop.loads[-1].cycle + 32768 if fresh else drained + 4096
        await loop.finish(t, deadline)
        install = t.installs[0]
        assert all(n != install.cycle for n, _, _ in writes)
        # The two arrays cannot install same-sector writes concurrently.
        # Merge the recorded installs by clock, independent of response order.
        expected = 8
        for n, _, byte in sorted([*writes, (install.cycle, BASE, loop.value)]):
            if n == install.cycle:
                assert loop.loads[-1].value == expected
            expected = byte
        assert await t.dma(BASE) == sector(BASE, 3, expected)
        assert not any(r.pc == again.lr for r in t.commits)
        t.installs.clear()
        t.done.clear()
        t.selections.clear()
        again.cursor = len(t.commits)
        again.attach(t)
        restart = s.cycle
        put(s, resume, again.lr)
        while not again.loads:
            await t.tick((restart if fresh else drained) + 4096, "post-drain LR")
        assert any(
            r.pc == wait + 4 and r.value == again.lr and r.cycle > restart
            for r in t.commits
        )
        assert again.loads[0].value == expected
        await again.finish(t, again.loads[0].cycle + 32768)
        assert again.value == expected + 1
        assert await t.dma(BASE) == sector(BASE, 3, again.value)
        dut._log.info(
            "same-address delay=%d drained=%d first=%s resume=%d second=%s value=%d",
            delay,
            drained,
            loop.winner,
            restart,
            again.winner,
            again.value,
        )
    dut._log.info(
        "byte stream B=%#x initial=%064x addr=%#x gap=%d offset=%d delay=%d entry=%d stop=%d drained=%d "
        "fetch_delay=%d home=%s LR=%s SC=%s cut/admit/hold/staged/LR/replay/SC=%s pre-edge=%s",
        BASE,
        sector(BASE, 3, 8),
        addr,
        gap,
        offset,
        delay,
        entry,
        stop,
        drained,
        fetch_delay,
        writes,
        loop.loads,
        loop.results,
        phases,
        list(t.events),
    )
    return any(admit and staged for _, _, admit, _, staged, *_ in phases)


@cocotb.test()
async def lrsc_sibling_dma_stream(dut: Any) -> None:
    """Keep stores outside the reservation active through a completed increment."""
    for delta in (32, 64):
        for gap in (0, 1, 3, 7):
            for offset in range(16):
                for delay in DELAYS:
                    await _write_stream(dut, delta, gap, offset, delay)


@cocotb.test()
async def lrsc_same_address_control(dut: Any) -> None:
    """Stop writing the operand after 256 clocks and score a fresh reservation."""
    for delay in DELAYS:
        await _write_stream(dut, 0, 0, 0, delay)


@cocotb.test()
async def lrsc_staged_admission(dut: Any) -> None:
    """Move the first DMA admission into the LR staging interval."""
    for delta in (32, 64):
        for delay in DELAYS:
            overlap = False
            for offset in range(11, 16):
                overlap |= await _write_stream(dut, delta, 0, offset, delay, 32)
            assert overlap, (delta, delay)


@cocotb.test()
async def local_sc_slot_contention_completes_invalidating_probe(dut: Any) -> None:
    """Complete an invalidating probe held behind a local SC losing MEM slots."""
    max_probe_to_capture_cycles = 64
    max_capture_to_reply_cycles = 32
    max_probe_to_reply_cycles = 96
    max_probe_to_dma_cycles = 128
    msip_cause = (1 << 63) | 3

    for mode in ("load_completion", "store_fault"):
        for drain in (False, True):
            s = System(dut)
            address = 0x80000000
            gate_addr = 0x5000
            l1d = dut.hart.gen_coherent_tier.hart_cache.l1d
            cpu = dut.hart.cpu_inst
            wrapper = dut.hart.cpu_inst.u_tomasulo
            addr_bits = len(l1d.i_address)
            expected_cause = (
                msip_cause if drain else (4 if mode == "load_completion" else 6)
            )

            body = literal(4, address) + literal(5, gate_addr) + pointers(4, 5)
            body += [addi(7, 0, 11), store(7, 4, 0, 3)]
            if drain:
                body += [addi(2, 0, 8), csr(0, 2, 0x304), csr(0, 2, 0x300)]
            # Drain the setup store before filling the queues behind SC.
            body += [enc_fence()]
            body += local_sc_sequence()
            faults = 7
            if mode == "load_completion":
                # The older misaligned load supplies the synchronous trap.
                # Aligned loads outside the memory map supply completions
                # while the SC owns a cache sector.
                put(s, gate_addr, 0x200000)
                # YADDRW depends on the held gate read just like the loads.
                body += pointers(8) + [load(12, 5, 1, 3)]
                body += [load(13 + idx, 8, 0, 3) for idx in range(faults)]
            else:
                add_x12 = (8 << 20) | (5 << 15) | (12 << 7) | 0x33
                body += (
                    [add_x12]
                    + pointers(12)
                    + [store(7, 12, 1, 3) for _ in range(faults)]
                )

            # Keep the trap program's fall-through store out of contention.
            trap_program(s, body + [enc_fence()])
            await s.reset()
            # The gated read must not go out before the LR has its data.
            await s.start_with_memory()

            gate_read: tuple[int, int, int] | None = None
            gate_held_at_release: bool | None = None
            arm_cycle: int | None = None
            sc_request_cycle: int | None = None
            dma_offered = False
            control_offered = False
            local_seen = False
            writes = 0
            result_offered_cycle: int | None = None
            slot_denied_cycles: list[tuple[int, str]] = []
            slot_accepted_cycle: int | None = None
            sc_committed_cycle: int | None = None
            sc_write_done_cycle: int | None = None
            probe_offered_cycle: int | None = None
            probe_held_behind_local = False
            probe_overlap_denial_cycles: list[int] = []
            probe_denial_drain_overlap_cycles: list[int] = []
            sc_commit_drain_overlap = False
            probe_captured_cycle: int | None = None
            reply_cycle: int | None = None
            reply_opcode: int | None = None
            dma_response_cycle: int | None = None
            trace: list[str] = []

            def observe() -> None:
                nonlocal sc_request_cycle, gate_held_at_release, arm_cycle, local_seen
                nonlocal writes, result_offered_cycle, slot_accepted_cycle
                nonlocal sc_committed_cycle, sc_write_done_cycle
                nonlocal probe_offered_cycle, probe_held_behind_local
                nonlocal sc_commit_drain_overlap
                nonlocal probe_captured_cycle, reply_cycle, reply_opcode
                nonlocal dma_response_cycle

                if (
                    sc_request_cycle is None
                    and int(l1d.i_sc_valid.value)
                    and int(l1d.o_sc_ready.value)
                ):
                    sc_request_cycle = s.cycle

                # Return the held read when the SC arms, before the L1D
                # accepts it. The dependent accesses then compete for MEM
                # before the SC result arrives and until it is taken.
                if arm_cycle is None and int(cpu.coherent_arm_valid.value):
                    arm_cycle = s.cycle
                    gate_held_at_release = gate_read is not None

                local = bool(int(l1d.atomic_local_q.value))
                local_seen |= local
                phase = int(l1d.phase_q.value)
                sc_res_valid = bool(int(l1d.o_sc_result_valid.value))
                sc_res_ready = bool(int(l1d.i_sc_result_ready.value))
                lq_valid = bool(int(wrapper.u_lq.cdb_stage_valid.value))
                st_fault_valid = bool(int(wrapper.mem_source_valid.value) & 1)
                slot_ready = bool(int(wrapper.sc_pending_unit_inst.sc_slot_ready.value))

                expected_denial = False
                if sc_res_valid:
                    if result_offered_cycle is None:
                        result_offered_cycle = s.cycle
                        assert phase == 11, (mode, drain, phase)
                        assert bool(int(l1d.o_sc_success.value)), (mode, drain)
                    if not sc_res_ready:
                        assert not slot_ready
                        if mode == "load_completion" and lq_valid:
                            assert bool(int(wrapper.lq_result_accepted.value))
                            slot_denied_cycles.append((s.cycle, "load_completion"))
                            expected_denial = True
                        elif mode == "store_fault" and st_fault_valid:
                            slot_denied_cycles.append((s.cycle, "store_fault"))
                            expected_denial = True
                        else:
                            slot_denied_cycles.append(
                                (
                                    s.cycle,
                                    f"other:lq={int(lq_valid)}:sf={int(st_fault_valid)}",
                                )
                            )
                    elif slot_accepted_cycle is None:
                        slot_accepted_cycle = s.cycle

                drain_wait = bool(int(cpu.trap_drain_wait.value))
                head_protected = bool(int(cpu.coherent_head_protected.value))
                if int(cpu.o_coherent_sc_commit.value) and sc_committed_cycle is None:
                    sc_committed_cycle = s.cycle
                    sc_commit_drain_overlap = drain_wait and head_protected
                if int(l1d.o_sc_write_done.value) and sc_write_done_cycle is None:
                    sc_write_done_cycle = s.cycle
                writes += int(l1d.atomic_done_q.value)

                probe = unpack(int(l1d.i_p.value), (2, 6, 1, addr_bits, 2, 2, 9, 5, 3))
                is_inval_probe = (
                    bool(int(l1d.i_p_valid.value))
                    and probe[0] == 1
                    and probe[3] == address
                )
                if is_inval_probe:
                    if probe_offered_cycle is None:
                        probe_offered_cycle = s.cycle
                    if (
                        local
                        and not int(l1d.o_p_ready.value)
                        and not int(l1d.probe_valid_q.value)
                    ):
                        probe_held_behind_local = True
                        if phase == 11 and expected_denial:
                            probe_overlap_denial_cycles.append(s.cycle)
                            if drain_wait and head_protected:
                                probe_denial_drain_overlap_cycles.append(s.cycle)
                    if int(l1d.o_p_ready.value) and probe_captured_cycle is None:
                        assert not local
                        assert sc_write_done_cycle is not None
                        probe_captured_cycle = s.cycle

                if int(l1d.o_r_valid.value) and int(l1d.i_r_ready.value):
                    reply = unpack(
                        int(l1d.o_r.value),
                        (2, 6, 1, 1, addr_bits, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS),
                    )
                    if (
                        reply[4] == address
                        and probe_captured_cycle is not None
                        and reply_cycle is None
                    ):
                        reply_cycle = s.cycle
                        reply_opcode = reply[0]

                if int(dut.o_coherent_resp_valid.value) and dma_response_cycle is None:
                    dma_response_cycle = s.cycle

                if sc_request_cycle is not None and len(trace) < 60:
                    trace.append(
                        f"c={s.cycle} ph={phase} loc={int(local)} "
                        f"sc_v={int(sc_res_valid)} sc_r={int(sc_res_ready)} "
                        f"lq_v={int(lq_valid)} sf_v={int(st_fault_valid)} "
                        f"dw={int(drain_wait)} hp={int(head_protected)} "
                        f"sc_cmt={int(cpu.o_coherent_sc_commit.value)} "
                        f"sc_wd={int(l1d.o_sc_write_done.value)} "
                        f"p_v={int(is_inval_probe)} p_r={int(l1d.o_p_ready.value)} "
                        f"pv_q={int(l1d.probe_valid_q.value)} "
                        f"r_v={int(l1d.o_r_valid.value)} r_r={int(l1d.i_r_ready.value)}"
                    )

                if int(cpu.coherent_atomic_active.value):
                    assert not int(cpu.trap_taken.value) and not int(
                        dut.o_dbg_parked.value
                    )

            def contenders_queued() -> bool:
                # The two held loads take LQ slots. A pair of loads can
                # stall at dispatch with one slot free. The SQ has room
                # for the SC and all seven dependent stores.
                if mode == "load_completion":
                    lq = wrapper.u_lq
                    return bool(int(lq.o_full_for_2.value)) or (
                        int(lq.lq_valid.value).bit_count() >= 2 + faults
                    )
                return int(wrapper.u_sq.sq_valid.value).bit_count() >= 1 + faults

            s.before_edge = observe
            gate_read = await _stage_sc(s, address, gate_addr, contenders_queued)
            while s.cycle < _SC_TIMEOUT:
                # Give this read the first free R beat after the SC arms.
                if arm_cycle is not None and gate_read is not None and s.r is None:
                    s.r = (s.cycle + 1, *gate_read)
                    gate_read = None

                if arm_cycle is not None and not dma_offered:
                    dut.i_coherent_req_addr.value = address
                    dut.i_coherent_req_id.value = 3
                    dut.i_coherent_req_write.value = 1
                    dut.i_coherent_req_wdata.value = 0xA500
                    dut.i_coherent_req_wstrb.value = 0x2
                    dut.i_coherent_req_valid.value = 1
                    dma_offered = True
                if s.coherent_requests:
                    dut.i_coherent_req_valid.value = 0

                if drain and slot_denied_cycles and not control_offered:
                    # Assert the low MSIP bit of interrupt_t (machine software interrupt).
                    dut.i_interrupts.value = 1
                    control_offered = True

                if (
                    probe_offered_cycle is not None
                    and dma_response_cycle is None
                    and s.cycle - probe_offered_cycle > max_probe_to_dma_cycles
                ):
                    dut._log.error(
                        "Invalidating probe bound exceeded %s drain=%s:\n%s",
                        mode,
                        drain,
                        "\n".join(trace),
                    )
                    raise AssertionError(
                        f"Invalidating probe bound exceeded for {mode=} {drain=}: "
                        f"{probe_offered_cycle=} {probe_captured_cycle=} "
                        f"{reply_cycle=} {result_offered_cycle=} {slot_denied_cycles=} "
                        f"{slot_accepted_cycle=} {sc_committed_cycle=} {sc_write_done_cycle=}"
                    )

                mcauses = [value for _, addr, value in s.effects if addr == 0x40000010]
                handler_done = any(addr == 0x40000020 for _, addr, _ in s.effects)
                if handler_done and mcauses and mcauses != [expected_cause]:
                    dut._log.error(
                        "SC slot contention unexpected trap cause %s drain=%s "
                        "expected=0x%x got=%s:\n%s",
                        mode,
                        drain,
                        expected_cause,
                        [hex(c) for c in mcauses],
                        "\n".join(trace),
                    )
                    raise AssertionError(
                        f"Unexpected trap cause for {mode=} {drain=}: "
                        f"expected {hex(expected_cause)}, got {[hex(c) for c in mcauses]}"
                    )
                entered = handler_done and mcauses == [expected_cause]
                if (
                    entered
                    and s.coherent_responses
                    and reply_cycle is not None
                    and not int(l1d.o_atomic_live.value)
                ):
                    break
                await s.step()
            else:
                dut._log.error(
                    "SC slot contention did not finish %s drain=%s:\n%s",
                    mode,
                    drain,
                    "\n".join(trace),
                )
                raise AssertionError(
                    f"SC slot contention did not finish for {mode=} {drain=}: "
                    f"{arm_cycle=} {gate_read=} {sc_request_cycle=} "
                    f"{gate_held_at_release=} {local_seen=} {writes=} "
                    f"{result_offered_cycle=} {slot_denied_cycles=} "
                    f"{probe_offered_cycle=} {probe_captured_cycle=} {reply_cycle=} "
                    f"requests={s.coherent_requests} responses={s.coherent_responses}"
                )

            dut.i_interrupts.value = 0
            s.before_edge = None

            if not (
                slot_denied_cycles
                and result_offered_cycle is not None
                and slot_denied_cycles[0] == (result_offered_cycle, mode)
            ):
                dut._log.error(
                    "SC slot contention alignment miss %s drain=%s gate_held=%s:\n%s",
                    mode,
                    drain,
                    gate_held_at_release,
                    "\n".join(trace),
                )
            assert gate_held_at_release, (mode, drain)
            assert local_seen and writes == 1, (mode, drain, writes)
            assert result_offered_cycle is not None, (mode, drain)
            assert slot_denied_cycles and slot_denied_cycles[0] == (
                result_offered_cycle,
                mode,
            ), (mode, drain, result_offered_cycle, slot_denied_cycles)
            assert (
                slot_accepted_cycle is not None
                and slot_accepted_cycle > result_offered_cycle
            )
            assert (
                sc_committed_cycle is not None
                and sc_committed_cycle > slot_accepted_cycle
            )
            assert (
                sc_write_done_cycle is not None
                and sc_write_done_cycle > sc_committed_cycle
            )
            assert (
                probe_offered_cycle is not None
                and probe_offered_cycle < sc_write_done_cycle
            )
            assert probe_held_behind_local, (
                mode,
                drain,
                probe_offered_cycle,
                sc_write_done_cycle,
            )
            assert probe_overlap_denial_cycles, (
                mode,
                drain,
                probe_offered_cycle,
                slot_denied_cycles,
                slot_accepted_cycle,
            )
            assert (
                probe_offered_cycle
                <= probe_overlap_denial_cycles[0]
                < slot_accepted_cycle
            ), (
                mode,
                drain,
                probe_offered_cycle,
                probe_overlap_denial_cycles,
                slot_accepted_cycle,
            )
            mcauses = [value for _, addr, value in s.effects if addr == 0x40000010]
            assert mcauses == [expected_cause], (
                mode,
                drain,
                [hex(c) for c in mcauses],
            )
            if drain:
                assert probe_denial_drain_overlap_cycles, (
                    mode,
                    drain,
                    probe_overlap_denial_cycles,
                    slot_denied_cycles,
                )
                assert sc_commit_drain_overlap, (
                    mode,
                    drain,
                    sc_committed_cycle,
                )
            assert (
                probe_captured_cycle is not None
                and probe_captured_cycle > sc_write_done_cycle
            )
            assert reply_cycle is not None and reply_opcode == 1
            assert dma_response_cycle is not None
            assert (
                probe_captured_cycle - probe_offered_cycle
            ) <= max_probe_to_capture_cycles
            assert (reply_cycle - probe_captured_cycle) <= max_capture_to_reply_cycles
            assert (reply_cycle - probe_offered_cycle) <= max_probe_to_reply_cycles
            assert (dma_response_cycle - probe_offered_cycle) <= max_probe_to_dma_cycles
            assert s.coherent_responses == [(3, 0, 0)]
            assert not int(l1d.o_atomic_live.value)
            dut._log.info(
                "SC slot contention invalidating probe %s drain=%s denied=%s "
                "probe_held=%s ovl=%s drain_ovl=%s commit_drain=%s "
                "arm=%d req=%d res=%d acc=%d cmt=%d wd=%d p_off=%d p_cap=%d r=%d dma=%d",
                mode,
                drain,
                slot_denied_cycles,
                probe_held_behind_local,
                probe_overlap_denial_cycles,
                probe_denial_drain_overlap_cycles,
                sc_commit_drain_overlap,
                arm_cycle,
                sc_request_cycle,
                result_offered_cycle,
                slot_accepted_cycle,
                sc_committed_cycle,
                sc_write_done_cycle,
                probe_offered_cycle,
                probe_captured_cycle,
                reply_cycle,
                dma_response_cycle,
            )
            assert (await s.dma(address) & ((1 << 64) - 1)) == 0xA563


@cocotb.test()
async def lr_sc_width_mismatch_replacement_and_control_flow(dut: Any) -> None:
    """Check LR/SC width, replacement, branches, ECALL and a conflicting load."""
    divu_t0 = (0x01 << 25) | (29 << 20) | (28 << 15) | (5 << 12) | (30 << 7) | 0x33
    ecall = 0x00000073
    mret = 0x30200073
    fence = enc_fence()
    old_val = 0x1122_3344_5566_7788
    new_val = 0x0000_0000_0000_0456
    alt_val = 0x0000_0000_0000_0789

    # Exercise both cached coherent DDR and uncached low BRAM.
    for base in (0x8000_0200, 0x5200):
        other = base + 64
        s = System(dut)
        put(s, base, old_val)
        put(s, other, old_val)
        # Handler at boot+0x400 advances mepc past ECALL and returns via MRET.
        handler_pc = s.boot + 0x400
        s.program(
            [
                csr(26, 0, 0x341, 2),
                addi(26, 26, 4),
                csr(0, 26, 0x341, 1),
                mret,
            ],
            handler_pc,
        )
        body = (
            literal(1, 0x4000_0000)
            + literal(10, base)
            + literal(11, other)
            + literal(12, old_val)
            + literal(13, new_val)
            + literal(14, alt_val)
            + literal(27, handler_pc)
            + [
                csr(0, 27, 0x305, 1),  # mtvec = handler_pc
                addi(28, 0, 997),
                addi(29, 0, 7),
                # Dirty base so cached DDR hits Modified in L1D (local SC path).
                store(12, 10, 0, 3),
                store(12, 11, 0, 3),
                fence,
                # 1. LR.D(A) -> SC.W(A) fails (1) & consumes reservation (SC.D fails).
                atomic(2, 5, 10, 0, 3),
                atomic(3, 6, 10, 13, 2),
                atomic(3, 7, 10, 13, 3),
                store(6, 1, 0x00, 3),
                store(7, 1, 0x08, 3),
                # 2. LR.W(A) -> SC.D(A) fails (1) & consumes reservation (SC.W fails).
                atomic(2, 5, 10, 0, 2),
                atomic(3, 6, 10, 13, 3),
                atomic(3, 7, 10, 13, 2),
                store(6, 1, 0x10, 3),
                store(7, 1, 0x18, 3),
                # 3. LR replacement: LR.D(A) -> LR.D(B) -> SC.D(A) fails & clears B.
                atomic(2, 5, 10, 0, 3),
                atomic(2, 5, 11, 0, 3),
                atomic(3, 6, 10, 13, 3),
                atomic(3, 7, 11, 13, 3),
                store(6, 1, 0x20, 3),
                store(7, 1, 0x28, 3),
                # 4. LR.D(A) -> LR.D(B) -> SC.D(B) succeeds (0).
                atomic(2, 5, 10, 0, 3),
                atomic(2, 5, 11, 0, 3),
                atomic(3, 6, 11, 14, 3),
                store(6, 1, 0x30, 3),
                # 5. Same-address width replacement: LR.D(A) -> LR.W(A) -> SC.D(A) fails.
                atomic(2, 5, 10, 0, 3),
                atomic(2, 5, 10, 0, 2),
                atomic(3, 6, 10, 13, 3),
                store(6, 1, 0x38, 3),
                # 6. Failed SC(B) clears reservation on A.
                atomic(2, 5, 10, 0, 3),
                atomic(3, 6, 11, 13, 3),
                atomic(3, 7, 10, 13, 3),
                store(6, 1, 0x40, 3),
                store(7, 1, 0x48, 3),
                # 7. Branching over SD and SC must preserve the reservation.
                atomic(2, 5, 10, 0, 3),
                divu_t0,
                enc_b(0, 30, 1, 16),  # bne x30, x0, +16 (taken)
                store(14, 10, 0, 3),  # wrong-path SD(A)
                atomic(3, 6, 10, 14, 3),  # wrong-path SC.D(A)
                NOP,
                atomic(3, 6, 10, 13, 3),  # on-path SC.D(A) must succeed (0)
                store(6, 1, 0x50, 3),
                # 8. ECALL + MRET clears reservation.
                atomic(2, 5, 10, 0, 3),
                ecall,
                atomic(3, 6, 10, 14, 3),
                store(6, 1, 0x58, 3),
                # Read back A and B and signal done.
                fence,
                load(8, 10, 0, 3),
                load(9, 11, 0, 3),
                store(8, 1, 0x60, 3),
                store(9, 1, 0x68, 3),
                store(0, 1, 0x70, 3),
                SPIN,
            ]
        )
        s.program(body)
        await s.reset()
        assert await s.until_write(0x4000_0070) == 0
        got = {
            addr - 0x4000_0000: val
            for _, addr, val in s.effects
            if 0x4000_0000 <= addr <= 0x4000_0070
        }
        assert got[0x00] == 1 and got[0x08] == 1, (hex(base), got)
        assert got[0x10] == 1 and got[0x18] == 1, (hex(base), got)
        assert got[0x20] == 1 and got[0x28] == 1, (hex(base), got)
        assert got[0x30] == 0, (hex(base), got)
        assert got[0x38] == 1, (hex(base), got)
        assert got[0x40] == 1 and got[0x48] == 1, (hex(base), got)
        assert got[0x50] == 0, (hex(base), got)
        assert got[0x58] == 1, (hex(base), got)
        assert got[0x60] == new_val and got[0x68] == alt_val, (hex(base), got)
        if base >= 0x8000_0000:
            assert (await s.dma(base) & ((1 << 64) - 1)) == new_val
            assert (await s.dma(other) & ((1 << 64) - 1)) == alt_val

    # Part 2 (cached DDR, 1-way 256B L1D): L1D capacity eviction alone preserves
    # the reservation (quiet SC succeeds), whereas a coherent DMA write after
    # L1D eviction invalidates it (SC fails and DMA bytes survive).
    base = 0x8000_0200
    evictor = base + 256  # Same 1-way 256B L1D set, different L2 set.
    flag = 0x4000_0100
    ready = 0x4000_0108
    for dma_write in (False, True):
        s = System(dut)
        put(s, base, old_val)
        put(s, evictor, 0x9999)
        put(s, flag, 0)
        body = (
            literal(1, 0x4000_0000)
            + literal(10, base)
            + literal(11, evictor)
            + literal(13, new_val)
            + literal(15, flag)
            + [
                atomic(2, 5, 10, 0, 3),  # LR.D(base)
                load(16, 11, 0, 3),  # access the same L1D set
                store(16, 1, ready - 0x4000_0000, 3),  # report the load
                load(17, 15, 0, 2),
                enc_b(0, 17, 0, -4),  # beq x17, x0, -4 (wait for bench)
                atomic(3, 6, 10, 13, 3),  # SC.D(base)
                store(6, 1, 0x80, 3),
                SPIN,
            ]
        )
        s.program(body)
        await s.reset()
        assert await s.until_write(ready) == 0x9999
        if dma_write:
            await s.dma(base, 0xCAFE_BEEF, strobe=0xFF)
        put(s, flag, 1, 4)
        sc_res = await s.until_write(0x4000_0080)
        assert sc_res == int(dma_write), (dma_write, sc_res)
        final_word = await s.dma(base) & ((1 << 64) - 1)
        assert final_word == (0xCAFE_BEEF if dma_write else new_val), (
            dma_write,
            hex(final_word),
        )
