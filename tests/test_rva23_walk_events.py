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

"""Guard the oracles behind the page-table-entry extremes bench.

The bench (test_rva23_walk_edges.py) only runs through ./scripts/frost.py cocotb, so the claims it
makes live in verif/cocotb_tests/integration/rva23_walk_events.py. Every check here feeds that
module a correct observation and then a deliberately broken one, so a rewrite that stops rejecting a
stale entry, a discarded response taken as fresh, an exchanged end of the aperture or a written-back
block fails in the fast tests before it can weaken a CLI run.
"""

import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))
from cocotb_tests.integration import rva23_walk_events as ev

BENCH = (
    Path(__file__).resolve().parents[1]
    / "verif/cocotb_tests/integration/test_rva23_walk_edges.py"
)
ALL = ev.cases()


def test_images_cover_every_level_end_and_client() -> None:
    """18 publish and 18 discard images, six extra instruction trials, four counterexamples."""
    publish = [c for c in ALL if c.kind == "publish"]
    discard = [c for c in ALL if c.kind == "discard" and not c.extra]
    extra = [c for c in ALL if c.extra]
    assert (len(publish), len(discard), len(extra)) == (18, 18, 6)
    grid = {(c.level, c.end, c.client) for c in publish}
    assert grid == {
        (lv, e, cl) for lv in (2, 1, 0) for e in ("first", "last") for cl in "IDV"
    }
    assert {(c.level, c.end, c.client) for c in discard} == grid
    assert all(c.client == "I" for c in extra)
    assert len({c.key for c in ALL}) == len(ALL)
    for case in ALL:
        assert case.pte == (ev.FIRST_PTE if case.end == "first" else ev.LAST_PTE)
        assert case.table + 8 * case.index == case.pte
    assert ev.FIRST_PTE == 0x80000000 and ev.LAST_PTE == 0xBFFFFFF8
    kinds = Counter((c.kind, c.exchange, c.change) for c in ev.controls())
    assert kinds == {
        ("publish", True, True): 2,
        ("discard", False, False): 2,
    }


def test_branch_pages_give_every_image_its_own_branch_address() -> None:
    """Images that share a branch page take consecutive slots below the page end."""
    pages = Counter(c.x_va for c in [*ALL, *ev.controls()] if c.kind != "publish")
    assert max(pages.values()) < 12
    tails = [ev.tail_offset(slot) for slot in range(max(pages.values()))]
    assert len(set(tails)) == len(tails)
    for tail in tails:
        # ld, add, ld, beq, then a short sled that falls into the walked page
        assert 0xF00 <= tail and tail + 16 <= ev.PAGE
        assert (ev.PAGE - tail - 16) // 4 <= 16


def test_valid_observations_pass_and_every_mutation_is_rejected() -> None:
    """Each named negative is raised, in the category of its own check."""
    assert ev.challenge() == 18 * 9


def test_discard_bins_follow_the_reply_cycle() -> None:
    """The reply cycle against the root write and SFENCE.VMA picks one of four bins."""
    case = ev.Case(1, "first", "D", "discard")
    good = ev.synthetic_discard(case)
    assert ev.check_discard(case, good) == "late_reply_across_discard"
    early = replace(
        good,
        retired={**good.retired, "satp": 60},
        walks=[replace(good.walks[0], reply=80), good.walks[1]],
    )
    assert ev.check_discard(case, early) == "reply_after_root_write"
    drained = replace(early, retired={**early.retired, "satp": 90})
    assert ev.check_discard(case, drained) == "drained_before_change"
    assert ev.check_discard(case, replace(good, walks=[good.walks[1]])) == (
        "no_wrong_path_walk"
    )
    assert ev.check_discard(case, replace(good, held=False)) == "not_held"


def test_a_discarded_response_tagged_as_fresh_is_rejected() -> None:
    """The negative control on the live observation: the old reply relabeled as the new one."""
    for client in "IDV":
        case = ev.Case(0, "last", client, "discard")
        good = ev.synthetic_discard(case)
        tagged = ev.tag_discarded_as_fresh(good, case)
        assert tagged != good
        ev.reject(lambda: ev.check_discard(case, tagged), "tagged as the fresh one")


def test_exchanging_the_first_and_final_entries_is_rejected() -> None:
    """An observation of one end does not satisfy the other end, for both image kinds."""
    for level in (2, 1, 0):
        for end in ("first", "last"):
            case = ev.Case(level, end, "D")
            swapped = ev.exchange_entries(case)
            assert swapped.end != case.end and swapped.pte != case.pte
            ev.reject(
                lambda: ev.check_publish(swapped, ev.synthetic_publish(case)),
                "entry line",
            )
            dcase = ev.Case(level, end, "D", "discard")
            ev.reject(
                lambda: ev.check_discard(
                    ev.exchange_entries(dcase), ev.synthetic_discard(dcase)
                ),
                "entry line",
            )


@pytest.mark.parametrize("level", (2, 1, 0))
def test_publish_requires_the_dirty_cache_and_not_the_memory(level: int) -> None:
    """A block written back before the read, or a stale walker word, is refused."""
    case = ev.Case(level, "last", "I")
    good = ev.synthetic_publish(case)
    ev.check_publish(case, good)
    ev.reject(
        lambda: ev.check_publish(
            case, replace(good, axi_writes=[(50, case.pte & ~(ev.BLOCK - 1))])
        ),
        "written back",
    )
    stale = replace(
        good, walks=[good.walks[0], replace(good.walks[1], data=good.walks[0].data)]
    )
    ev.reject(lambda: ev.check_publish(case, stale), "stale entry")


def test_the_bench_runs_every_control_it_documents() -> None:
    """The CLI bench wires the exchange and the tagged-response controls to live observations."""
    text = BENCH.read_text()
    for name in (
        "tag_discarded_as_fresh",
        "exchange_entries",
        "ev.challenge()",
        "late_reply_across_discard",
        "reply_after_root_write",
        "drained_before_change",
        "no_wrong_path_walk",
    ):
        assert name in text, name
    assert "FROST_RVA23_SLICE" not in text
