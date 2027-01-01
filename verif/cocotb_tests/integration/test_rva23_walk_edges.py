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

"""Page-table entries at the physical extremes of coherent DDR, published dirty and discarded late.

Run ./scripts/frost.py cocotb rva23_walk_edges. One test drives cpu_top with the integration bench's
sparse AXI memory and a supervisor program built by rva23_walk_events.py, which also holds every
oracle. Each table level uses the entry at 0x80000000 and the last entry at 0xbf7ffff8
(0xbffffff8 without the internal tag table). Each case runs for instruction fetch, a
scalar load and a four-element vector load.

* publish. The hart warms the old walk, stores the new entry with one aligned dirty store, fences
  and executes SFENCE.VMA. The client's next use must reach the new frame, and the walker's request
  for the entry line must be answered with the new word while the raw backing still holds the old
  one, so the dirty cache and not the memory supplied it. 18 images.
* discard. An instruction walk of the page behind an unresolved taken branch goes down an old, cold
  path and the cache's fill for it is held. The root changes with the same ASID, SFENCE.VMA discards
  the walk, the held fill is released when SFENCE.VMA retires or, after 150 cycles without a
  retirement, as a drain, and the client then uses the same page, which must come from a fresh walk
  of the extreme entry. Each image is binned by when the old-path reply came back:
  late_reply_across_discard (after SFENCE.VMA retired), reply_after_root_write (after the satp write
  but before SFENCE.VMA retired), drained_before_change (before the satp write) or, when the
  branch never launched the walk of the old leaf line, no_wrong_path_walk. 18 images, then six more
  instruction-client trials: the first-end image again at a second position in the branch page, and
  the last-end image with an invalid old leaf.

Four more images are on-target counterexamples with a predictable different result: the new entry
stored at the other end of the aperture, and an invalidation with no root change. The checks reject
each one, and one mutated copy of every captured family is rejected as well. The log ends with the
exact counts and bins.
"""

from __future__ import annotations

import os
from collections import Counter
from dataclasses import replace
from typing import Any

import cocotb

from cocotb_tests.integration import rva23_walk_events as ev
from cocotb_tests.integration.test_rva23_memory import DONE, Machine

STALL = 150  # cycles without a retirement before a held fill is released as a drain
LIMIT = 24000


class Edge(Machine):
    """The cached-DDR machine with its sparse boot away from every walked page."""

    def __init__(self, dut: Any) -> None:
        """Relocate the boot image so no table or frame overlaps it."""
        super().__init__(dut)
        self.boot = ev.BOOT

    async def finish(self, limit: int = 4000) -> None:
        """Check the ordered completion marker and the relocated boot fill."""
        assert await self.until_write(DONE, limit) == 0, "completion marker"
        assert any(
            kind == "read" and pa == ev.BOOT and size == 6 and cache == 15
            for _, kind, pa, size, cache, _ in self.transactions
        ), "boot line was not fetched through the cached path"


class Run:
    """The pieces of one finished image the checks and the log use."""

    def __init__(self, machine: Edge, program: ev.Program, obs: ev.Observation) -> None:
        """Keep the machine, its program and the observation."""
        self.machine = machine
        self.program = program
        self.obs = obs


def site_value(
    s: Edge, program: ev.Program, case: ev.Case, tag: str, nth: int
) -> int | None:
    """Return the value a client's access retired, or None if it never did."""
    if case.client == "I":
        history = s.retired.get(
            case.va, []
        )  # the pad runs once per use, `nth` counts the uses
    else:
        name = f"{tag}_load" if case.client == "D" else f"{tag}_vld"
        history = s.retired.get(program.sites.get(name, -1), [])
        nth = 0  # each tag has its own labeled site
    return history[nth][2] if len(history) > nth else None


async def image(dut: Any, case: ev.Case, slot: int) -> Run:
    """Build, run and observe one image."""
    if case.kind == "publish":
        memory, first_root = ev.publish_image(case)
        program = ev.publish_program(case)
    else:
        memory, first_root, _ = ev.discard_image(case, slot)
        program = ev.discard_program(case, slot)
    s = Edge(dut)
    s.memory.update(memory)
    cache, cpu = s.cache, s.cpu
    requests: list[tuple[int, int, int]] = []
    replies: list[tuple[int, int, int, int]] = []
    raws: list[bytes] = []
    lines: dict[int, list[int]] = {}
    progress = [0]

    def watch() -> None:
        if int(cache.i_walk_req_valid.value) and int(cache.o_walk_req_ready.value):
            line = int(cache.i_walk_req_addr.value) & ~(ev.LINE - 1)
            ident = int(cache.i_walk_req_id.value)
            requests.append((s.cycle, line, ident))
            lines.setdefault(ident, []).append(line)
        if int(cache.o_walk_resp_valid.value):
            ident = int(cache.o_walk_resp_id.value)
            replies.append(
                (
                    s.cycle,
                    ident,
                    int(cache.o_walk_resp_data.value),
                    int(cache.o_walk_resp_error.value),
                )
            )
            queue = lines.get(ident, [])
            line = queue.pop(0) if queue else 0
            raws.append(bytes(s.memory.get(line + i, 0) for i in range(ev.LINE)))
        if int(cpu.dbg_commit_valid.value) or int(cpu.dbg_commit_2_valid.value):
            progress[0] = s.cycle

    s.watch = watch
    obs = ev.Observation()
    await s.start(ev.machine_code(first_root, program))
    if case.kind == "publish":
        await s.finish(LIMIT)
    else:
        block = case.old_leaf & ~(ev.BLOCK - 1)
        flush = program.sites["fence_flush"]
        sfence = program.sites["sfence"]
        armed = False
        for _ in range(LIMIT):
            await s.step()
            if not armed and s.retired.get(flush):
                s.hold_read = block  # arm only once the old leaf line has been flushed
                armed = True
            if s.held_read is not None and obs.released is None:
                obs.held = True
                if s.retired.get(sfence):
                    obs.reason = "discard"
                elif s.cycle - progress[0] > STALL:
                    obs.reason = "drain"
                if obs.reason:
                    s.release()
                    obs.released = s.cycle
            if any(addr == DONE for _, addr, _ in s.effects):
                break
        else:
            raise AssertionError(
                f"{case.key}: no completion; AXI {s.transactions[-6:]}"
            )
        assert [v for _, a, v in s.effects if a == DONE] == [0], case.key
    s.watch = None
    obs.walks = ev.pair_walks(requests, replies, raws)
    for name, pc in program.sites.items():
        history = s.retired.get(pc, [])
        if history:
            obs.retired[name] = history[0][0]
        obs.retirements[name] = len(history)
    obs.retirements["v_pad"] = len(s.retired.get(case.va, []))
    nth = 0 if case.kind == "discard" else 1
    for tag, index in (("warm", 0), ("use", nth)):
        value = site_value(s, program, case, tag, index)
        if value is not None:
            obs.values[tag] = value
    obs.axi_writes = [
        (c, a & ~(ev.BLOCK - 1)) for c, kind, a, *_ in s.transactions if kind == "write"
    ]
    for line in {case.pte & ~(ev.LINE - 1), case.other_pte & ~(ev.LINE - 1)}:
        obs.lines[line] = await s.readback(line, ev.LINE)
    if case.kind == "discard" and os.environ.get("FROST_RVA23_WALK_DEBUG"):
        after = obs.retired.get("fence_flush", 0)
        tail = ev.tail_offset(slot)
        dut._log.info(
            "DEBUG %s retire flush=%s branch_call=%s sfence=%s satp=%s ld=%s beq=%s held=%s | "
            "walks after flush %s | frame reads %s",
            case.key,
            obs.retired.get("fence_flush"),
            obs.retired.get("branch_call"),
            obs.retired.get("sfence"),
            obs.retired.get("satp"),
            [c for c, *_ in s.retired.get(case.x_va + tail, [])],
            [c for c, *_ in s.retired.get(case.x_va + tail + 12, [])],
            obs.held,
            [(w.request, hex(w.line), w.reply) for w in obs.walks if w.request > after],
            [
                (c, hex(a))
                for c, k, a, *_ in s.transactions
                if k == "read" and a in (ev.FRAME_OLD, ev.FRAME_NEW)
            ],
        )
    return Run(s, program, obs)


def fail(failures: list[tuple[str, str]], key: str, error: AssertionError) -> None:
    """Record one failed image so a single run reports all of them."""
    failures.append((key, str(error).splitlines()[0][:400]))


# The discard image whose old-path reply came latest (against the discard) is the best live
# observation for the "tag a discarded response as fresh" control.
RANK = {
    "late_reply_across_discard": 0,
    "reply_after_root_write": 1,
    "drained_before_change": 2,
}


@cocotb.test()
async def rva23_walk_edges(dut: Any) -> None:
    """Run the publish and discard images and the controls, then log the counts and bins."""
    mutations = ev.challenge()
    failures: list[tuple[str, str]] = []
    bins: Counter[str] = Counter()
    publish = discard = extra = 0
    captured_publish: tuple[ev.Case, ev.Observation] | None = None
    captured_discard: tuple[ev.Case, ev.Observation, str] | None = None
    ordinal: Counter[int] = Counter()

    def next_slot(case: ev.Case) -> int:
        """Images that share a branch page take consecutive branch addresses."""
        if case.kind == "publish":
            return 0
        ordinal[case.x_va] += 1
        return ordinal[case.x_va] - 1

    for case in ev.cases():
        slot = next_slot(case)
        try:
            run = await image(dut, case, slot)
            if case.kind == "publish":
                ev.check_publish(case, run.obs)
                publish += 1
                captured_publish = captured_publish or (case, run.obs)
            else:
                kind = ev.check_discard(case, run.obs)
                bins[kind] += 1
                bins[f"{kind}.L{case.level}.{case.end}.{case.client}"] += 0
                if case.extra:
                    extra += 1
                else:
                    discard += 1
                if kind in RANK and (
                    captured_discard is None or RANK[kind] < RANK[captured_discard[2]]
                ):
                    captured_discard = (case, run.obs, kind)
                dut._log.info(
                    "%s bin=%s released=%s/%s reply=%s sfence=%s",
                    case.key,
                    kind,
                    run.obs.released,
                    run.obs.reason,
                    [
                        w.reply
                        for w in run.obs.walks
                        if w.line == case.old_leaf & ~(ev.LINE - 1)
                    ],
                    run.obs.retired.get("sfence"),
                )
            walks = [(w.request, hex(w.line), w.ident, w.reply) for w in run.obs.walks]
            dut._log.info(
                "%s cycles=%d walks=%d %s",
                case.key,
                run.machine.cycle,
                len(walks),
                walks[-4:],
            )
        except AssertionError as error:
            fail(failures, case.key, error)
    controls = 0
    for case in ev.controls():
        slot = next_slot(case)
        try:
            run = await image(dut, case, slot)
            if case.kind == "publish":
                ev.reject(lambda: ev.check_publish(case, run.obs), "stale entry")
                other = case.other_pte & ~(ev.LINE - 1)
                canaries = b"".join(
                    ev.canary(a).to_bytes(8, "little")
                    for a in range(other, other + ev.LINE, 8)
                )
                assert run.obs.lines[other] != canaries, (
                    "the exchanged store did not land"
                )
                assert ev.get(
                    {i: b for i, b in enumerate(run.obs.lines[other])},
                    case.other_pte & 31,
                ) == (ev.new_value(case)), (
                    "the exchanged store did not write the new entry at the other end"
                )
            else:
                bins[ev.check_discard(case, run.obs)] += 0
                ev.reject(
                    lambda: ev.check_discard(replace(case, change=True), run.obs),
                    "entry line",
                )
            controls += 1
        except AssertionError as error:
            fail(failures, case.key, error)
    if captured_publish is not None:
        case, obs = captured_publish
        ev.reject(
            lambda: ev.check_publish(ev.exchange_entries(case), obs), "entry line"
        )
        controls += 1
    if captured_discard is not None:
        case, obs, _ = captured_discard
        tagged = ev.tag_discarded_as_fresh(obs, case)
        ev.reject(lambda: ev.check_discard(case, tagged), "tagged as the fresh one")
        controls += 1
    summary = {k: v for k, v in sorted(bins.items()) if "." not in k}
    dut._log.info(
        "rva23_walk_edges: %d publish and %d discard images (+%d extra instruction trials), "
        "%d controls, %d mutation checks, bins %s, %d failures",
        publish,
        discard,
        extra,
        controls,
        mutations,
        summary,
        len(failures),
    )
    assert not failures, failures
    assert publish == 18 and discard == 18 and extra == 6, (publish, discard, extra)
