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

"""Replacement recalls, admission registers and prefetch recovery."""

from dataclasses import replace
from typing import Any

import pytest

from test_perf_memory import HeldLower, advance, coherent_l1d, load, tick_l1d, warm_l1d
from test_perf_model import _load, model


class HeldProbes:
    """Hold each P until the test supplies its R."""

    def __init__(self) -> None:
        """Begin with no accepted probe offers."""
        self.requests: list[tuple[int, Any]] = []

    def offer_probe(self, address: int, complete: Any) -> None:
        """Retain the address and reply callback for explicit completion."""
        self.requests.append((address, complete))


def home() -> tuple[Any, Any, Any, HeldProbes]:
    """Build one home set backed by a manually completed memory port."""
    loop = model.EventLoop()
    lower = HeldLower()
    cache = model.CoherentHome(
        "l2",
        loop,
        lower,
        256,
        64,
        4,
        8,
        2,
        2,
        3,
        6,
        1,
        1,
        5,
        buffered_writeback=True,
        lookup_interval_cycles=5,
    )
    probes = HeldProbes()
    cache.l1d = probes
    for index, line in enumerate(cache._ways(0)):
        line.valid, line.tag = True, index
    return cache, loop, lower, probes


def test_clean_victim_waits_for_both_replies_before_slot_release() -> None:
    """Even an early memory return cannot end a clean victim's recall."""
    cache, loop, lower, probes = home()
    answers: list[int] = []
    assert cache.submit(load(0x8000_0000, answers))
    advance(loop, 20)
    assert len(probes.requests) == 1
    assert len(cache._used_wb_slots) == 1
    assert len(lower.requests) == 1
    lower.requests[0].complete(True)
    advance(loop, 80)
    assert not answers and len(cache._used_wb_slots) == 1
    address, reply = probes.requests[0]
    reply(False)
    advance(loop, 90)
    assert len(probes.requests) == 2
    assert probes.requests[1][0] == address + 32
    assert len(cache._used_wb_slots) == 1
    probes.requests[1][1](False)
    advance(loop, 110)
    assert not cache._used_wb_slots
    assert answers == [0x8000_0000]
    assert cache.stats["recall_detaches"] == 1
    assert cache.stats["writebacks_completed"] == 0


def test_dirty_recall_freezes_only_after_both_sectors() -> None:
    """A Modified reply turns a nominally clean victim into a detached write."""
    cache, loop, lower, probes = home()
    assert cache.submit(load(0x8000_0000))
    advance(loop, 20)
    probes.requests[0][1](True)
    advance(loop, 30)
    assert all(not request.is_write for request in lower.requests)
    probes.requests[1][1](False)
    advance(loop, 45)
    writes = [request for request in lower.requests if request.is_write]
    assert len(writes) == 1 and len(cache._used_wb_slots) == 1
    writes[0].complete(True)
    assert not cache._used_wb_slots


@pytest.mark.parametrize("dirty, reply_cycle", [(False, 3), (True, 6)])
def test_probe_owns_controller_through_reply(dirty: bool, reply_cycle: int) -> None:
    """An offered probe wins over reads and hints, then downgrades Modified."""
    cache, loop, _lower = coherent_l1d(
        l1d_hit_path=False, l1d_recall_controller=True, l1d_lookahead_hints=True
    )
    address = 0x8000_0000
    warm_l1d(cache, address)
    line = cache._ways(0)[0]
    line.dirty = dirty
    replies: list[tuple[int, bool]] = []
    cache.offer_probe(address, lambda data: replies.append((loop.cycle, data)))
    assert cache.submit(load(address))
    tick_l1d(cache, loop, reply_cycle)
    assert replies == [(reply_cycle, dirty)]
    assert not cache.stats["hits"] and not cache.stats["lookahead_lookups"]
    assert line.valid and not line.dirty
    tick_l1d(cache, loop, reply_cycle + 1)
    assert cache.stats["hits"] == 1


def test_local_turn_can_serve_store_before_next_probe() -> None:
    """R acceptance credits ready local work even with another P waiting."""
    cache, loop, _lower = coherent_l1d(
        l1d_hit_path=False, l1d_recall_controller=True, l1d_lookahead_hints=True
    )
    cache.push_store(0x8000_1000)
    cache.offer_probe(0x9000_0000, lambda _dirty: None)
    cache.offer_probe(0x9000_0020, lambda _dirty: None)
    tick_l1d(cache, loop, 4)
    assert cache.stats["recall_probes"] == 1
    assert cache.stats["store_acquisitions"] == 1
    tick_l1d(cache, loop, 15)
    assert cache.stats["recall_probes"] == 2


def test_recall_sees_reserved_victim_until_install() -> None:
    """An acquisition does not erase the victim before a probe can read it."""
    cache, loop, _lower = coherent_l1d(
        l1d_hit_path=False,
        l1d_recall_controller=True,
        l1d_lookahead_hints=True,
        l1d_bytes=128,
        l1d_ways=4,
    )
    warm_l1d(cache, 0x8000_0000)
    cache._ways(0)[0].dirty = True
    status = cache._allocate_miss(load(0x9000_0000), 0x9000_0000 // 32, 0, 0, 1)
    assert status is not None and status.waiting_for_wb
    replies: list[bool] = []
    cache.offer_probe(0x8000_0000, replies.append)
    tick_l1d(cache, loop, 7)
    assert replies == [True]
    assert not status.waiting_for_wb


def test_acceptance_trains_even_while_victim_slots_are_full() -> None:
    """D admission and its one training report do not wait for a fill decision."""
    cache, loop, _lower, _probes = home()
    cache._used_wb_slots.update((0, 1))
    observed: list[int] = []
    cache.request_observer = observed.append
    assert cache.submit(load(0x8000_0000))
    assert observed == [0x8000_0000 // 64]
    advance(loop, 40)
    assert observed == [0x8000_0000 // 64]
    assert not cache.mshrs and cache.stats["lookup_retries"] > 0


def test_stream_load_and_advance_use_same_old_registers() -> None:
    """A simultaneous advance/load keeps ahead and predicts from the old frontier."""
    cache, loop, _lower, _probes = home()
    stream = model.StreamPrefetcher(
        loop, cache, replace(model.ModelConfig(), l2_prefetch_distance=8)
    )
    entry = model.PrefetchStream(0x0200_0002, True, 0)
    stream.streams[0] = entry
    loop.cycle = 2
    stream.observations.append((2, entry.line + 1))
    stream._pump()
    assert entry.line == 0x0200_0003 and entry.ahead == 0
    assert stream.live == {0: 0x0200_0003}


def test_all_successor_entries_advance_together() -> None:
    """Repeated observations can leave multiple entries with one frontier."""
    cache, loop, _lower, _probes = home()
    stream = model.StreamPrefetcher(loop, cache, model.ModelConfig())
    stream.streams[:2] = [
        model.PrefetchStream(100, True, 8),
        model.PrefetchStream(100, True, 8),
    ]
    loop.cycle = 2
    stream.observations.append((2, 101))
    stream._pump()
    assert [(entry.line, entry.ahead) for entry in stream.streams[:2]] == [
        (101, 7),
        (101, 7),
    ]


@pytest.mark.parametrize("offer_cycle", [4, 6])
def test_probe_cancels_hint_at_lookup_or_acquire(offer_cycle: int) -> None:
    """Any offered P vetoes a speculative GetS, including an unrelated sector."""
    cache, loop, lower = coherent_l1d(
        l1d_hit_path=False, l1d_recall_controller=True, l1d_lookahead_hints=True
    )
    for sector in range(3):
        cache.stream.demand(0x8000_0000 + 32 * sector, True)
    cache.hint = cache.stream.consume()
    cache._hint_loaded = -2
    cache._hint_checked = cache._hint_eligible = True
    cache._hint_checked_cycle = -1
    cache._start_hint()
    loop.at(offer_cycle, lambda: cache.offer_probe(0x9000_0000, lambda _dirty: None))
    tick_l1d(cache, loop, 8)
    assert cache.stats["lookahead_cancelled"] == 1
    assert not cache.stats["lookahead_issued"] and not lower.requests


def test_store_on_acquire_edge_is_after_the_conflict_register() -> None:
    """A new store on Acquire sees the previous conflict sample, as in RTL."""
    cache, loop, _lower = coherent_l1d(
        l1d_hit_path=False, l1d_recall_controller=True, l1d_lookahead_hints=True
    )
    address = 0x8000_0000
    for sector in range(3):
        cache.stream.demand(address + 32 * sector, True)
    tick_l1d(cache, loop, 7)
    cache.push_store(address + 96)
    tick_l1d(cache, loop, 8)
    assert cache.stats["lookahead_issued"] == 1
    assert cache.stats["lookahead_cancelled"] == 0


def test_credited_read_miss_keeps_its_turn_without_acquiring() -> None:
    """A waiting nonzero grant vetoes a new miss on its credited read turn."""
    cache, loop, lower = coherent_l1d(
        l1d_hit_path=False, l1d_recall_controller=True, l1d_lookahead_hints=True
    )
    status = cache._allocate_miss(load(0x8000_0000), 0x8000_0000 // 32, 0, 0, 1)
    assert status is not None
    advance(loop, 5)
    lower.requests[0].complete(True)
    assert cache.submit(load(0x8000_0040))
    advance(loop, loop.cycle)
    cache._grant_read_turn = True
    tick_l1d(cache, loop, loop.cycle)
    assert cache.stats["grant_retry_misses"] == 1
    assert 0x8000_0040 // 32 not in cache.mshrs
    assert cache._read_cursor == 0


def test_recall_observer_checks_replies_detach_and_local_credit(tmp_path: Any) -> None:
    """Reject wrong sectors, premature detach and a missing local-service credit."""
    observer = _load("tools/summarize_recall.py", "recall_observer_test")
    l1d = (
        "B 10 00000000 0 1 0\n"
        "E 13 00000000 0 0 0 0 0 0 0 0\n"
        "B 20 00000020 0 1 0\n"
        "E 23 00000020 0 0 1 1 0 0 0 0\n"
        "Y 24 1 0 0 0 0\n"
        "TOTAL 2 0\n"
    )
    home = (
        "F 8 0 1 0 80000000 00000000 0 0 0 0 0\n"
        "R 13 24 00000000 0 0\n"
        "R 23 24 00000020 0 0\n"
        "F 25 0 2 3 80000000 00000000 0 1 1 0 0\n"
        "F 31 0 5 3 80000000 00000000 0 1 1 0 0\n"
    )
    (tmp_path / "recall_l1d.log").write_text(l1d)
    (tmp_path / "recall_home.log").write_text(home)
    memory = "W 8 01 00 00\nM 9 0 80000000 0\nW 26 00 00 00\nR 93 0\n"
    (tmp_path / "home_probe.log").write_text(memory)
    (tmp_path / "agent_probe.log").write_text("")
    result = observer.summary(tmp_path, True)
    assert result["violation_count"] == 0
    assert result["spans"]["capture_to_reply_clean"] == {3: 2}
    assert result["spans"]["memory_read_response"] == {84: 1}
    assert result["counts"]["clean_slot_releases"] == 1
    (tmp_path / "home_probe.log").write_text(memory.replace("W 26", "W 24"))
    assert observer.summary(tmp_path)["violation_count"] > 0
    (tmp_path / "home_probe.log").write_text(memory)
    (tmp_path / "recall_home.log").write_text(
        home.replace("R 23 24 00000020", "R 23 24 00000000")
    )
    assert observer.summary(tmp_path)["violation_count"] == 1
    (tmp_path / "recall_home.log").write_text(home.replace("0 1 1 0 0", "0 1 0 0 0"))
    assert observer.summary(tmp_path)["violation_count"] == 1
    (tmp_path / "recall_home.log").write_text(home)
    (tmp_path / "recall_l1d.log").write_text(
        l1d.replace("0 0 1 1 0 0 0 0", "0 0 0 1 0 0 0 0")
    )
    assert observer.summary(tmp_path)["violation_count"] == 2
    (tmp_path / "recall_l1d.log").write_text(l1d)
    (tmp_path / "home_probe.log").write_text(
        "W 8 01 00 00\n"
        "M 9 0 80000000 0\n"
        "T 15 1 80000040 0 0 0 0 0 0 1 1 1 1 0 1\n"
        "W 26 00 00 00\n"
        "T 40 1 80000040 0 1 1 0 0 0 1 1 1 1 0 1\n"
        "R 93 0\n"
    )
    (tmp_path / "agent_probe.log").write_text(
        "L 1 40 0\n"
        "Q 2 80000040 0\n"
        "L 2 40 1\n"
        "Q 3 80000040 1\n"  # dropped while identity zero owns the line
        "D 5 80000040\n"
        "U 25 0\n"
        "L 26 40 0\n"
        "Q 27 80000040 0\n"
        "D 30 80000040\n"
        "U 51 0\n"
    )
    result = observer.summary(tmp_path)
    assert result["violation_count"] == 0
    assert result["counts"]["prefetch_duplicate_drops"] == 1
    assert result["spans"]["prefetch_table_load_to_D"] == {4: 2}
    assert result["spans"]["prefetch_decision_to_U_absent"] == {10: 1}
    assert result["spans"]["prefetch_decision_to_U_hit"] == {11: 1}
    (tmp_path / "recall_home.log").write_text(home.replace("0 1 1 0 0", "0 1 1 1 0"))
    (tmp_path / "home_probe.log").write_text(
        "W 8 01 00 00\nM 9 0 80000000 0\nM 27 1 00000000 16\n"
        "R 93 0\nR 112 16\nW 113 00 00 00\n"
    )
    (tmp_path / "agent_probe.log").write_text("")
    result = observer.summary(tmp_path)
    assert result["violation_count"] == 0
    assert result["counts"]["dirty_slot_releases"] == 1
    (tmp_path / "home_probe.log").write_text(memory)
    assert observer.summary(tmp_path)["violation_count"] > 0


def test_prefetch_identity_release_distinguishes_hit_service() -> None:
    """An absent Prefetch returns before its fill; a hit adds the Service edge."""
    spans = []
    for resident in (False, True):
        cache, loop, _lower, _probes = home()
        for line in cache._ways(0):
            line.valid = False
        predicted = 0x8000_0040 // 64
        _address, index, tag = cache._set_and_tag(predicted * 64)
        if resident:
            cache._ways(index)[0] = model.CacheLine(tag=tag, valid=True)
        stream = model.StreamPrefetcher(
            loop,
            cache,
            replace(
                model.ModelConfig(), l2_prefetch_distance=1, l2_prefetch_inflight=1
            ),
        )
        stream.streams[0] = model.PrefetchStream(predicted - 1, True, 0)
        decisions: list[int] = []
        releases: list[int] = []
        lookup, release = cache.prefetch_lookup, stream._release

        def observe_lookup(line: int, reserve: int) -> bool:
            decisions.append(loop.cycle)
            return lookup(line, reserve)

        def observe_release(ident: int) -> None:
            releases.append(loop.cycle)
            release(ident)

        cache.prefetch_lookup, stream._release = observe_lookup, observe_release
        stream._schedule()
        advance(loop, 60)
        assert len(decisions) == len(releases) == 1
        spans.append(releases[0] - decisions[0])
        assert bool(cache.mshrs) == (not resident)
    assert spans == [10, 11]


def test_stream_advance_does_not_change_an_already_matching_entry() -> None:
    """A mutated successor must not make an unchanged old entry look advanced."""
    cache, loop, _lower, _probes = home()
    stream = model.StreamPrefetcher(loop, cache, model.ModelConfig())
    stream.streams[:2] = [
        model.PrefetchStream(100, True, 3),
        model.PrefetchStream(101, True, 2),
    ]
    stream.live = {
        index: 200 + index for index in range(stream.config.l2_prefetch_inflight)
    }
    loop.cycle = 2
    stream.observations.append((2, 101))
    stream._pump()
    assert [(entry.line, entry.ahead) for entry in stream.streams[:2]] == [
        (101, 2),
        (101, 2),
    ]


def test_blocked_grant_does_not_credit_a_local_probe_turn() -> None:
    """A nonzero G without victim credit is offered but not grant_valid."""
    cache, loop, lower = coherent_l1d(
        l1d_hit_path=False, l1d_recall_controller=True, l1d_lookahead_hints=True
    )
    status = cache._allocate_miss(load(0x8000_0000), 0x8000_0000 // 32, 0, 0, 1)
    assert status is not None
    advance(loop, 5)
    lower.requests[0].complete(True)
    cache._used_wb_slots.update((0, 1))
    cache.offer_probe(0x9000_0000, lambda _dirty: None)
    cache.offer_probe(0x9000_0020, lambda _dirty: None)
    tick_l1d(cache, loop, loop.cycle + 4)
    assert cache.stats["recall_probes"] == 2
    assert not cache._probe_local_turn
    assert status in cache.grants


def test_shared_upgrade_touches_its_reserved_resident_way() -> None:
    """GrantOp sees its own Shared image despite the model's reservation marker."""
    cache, loop, lower = coherent_l1d(l1d_bytes=128, l1d_ways=4)
    address = 0x8000_0000
    for way, line in enumerate(cache._ways(0)):
        line.valid, line.tag = True, address // 32 + way
    assert cache._victim(0) == 0
    cache.push_store(address)
    assert cache._start_store()
    advance(loop, 5)
    lower.requests[0].complete(True)
    cache.plru[0] = 0  # isolate GrantOp's touch from the earlier store lookup
    assert cache._start_grant()
    advance(loop, cache.busy_until + 5)
    assert cache._victim(0) != 0
