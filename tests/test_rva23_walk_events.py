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

import ast
import sys
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))
from cocotb_tests.integration import rva23_walk_events as ev
from config import RVY_TAG_TABLE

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
        assert case.index == (0 if case.end == "first" else 511)
    assert ev.FIRST_PTE == 0x8000_0000
    assert ev.END == (0xBF80_0000 if RVY_TAG_TABLE else 0xC000_0000)
    assert ev.LAST_PAGE == ev.END - 4096
    assert ev.LAST_PTE == (0xBF7F_FFF8 if RVY_TAG_TABLE else 0xBFFF_FFF8)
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


EXPECTED_TUPLES = {
    (lv, end, client) for lv in ev.LEVELS for end in ev.ENDS for client in ev.CLIENTS
}
PUBLISH_REASONS = (
    "entry line",
    "was not read back",
    "stale entry",
    "not the new frame",
    "written back",
    "opposite end",
)
DISCARD_REASONS = (
    "tagged as the fresh one",
    "entry line",
    "expected the new frame",
    "stale or wrong entry",
)


def _assert_challenge_accounting(
    monkeypatch: pytest.MonkeyPatch, run_challenge: Callable[[], int]
) -> None:
    """Require ten rejections on each tuple's own publish and discard cases."""
    real_reject = ev.reject
    real_publish = ev.check_publish
    real_discard = ev.check_discard
    in_reject = False
    active_case: ev.Case | None = None
    rejected_calls: list[tuple[str, ev.Case]] = []
    observed: dict[tuple[str, tuple[int, str, str]], list[str]] = defaultdict(list)

    def observe_check(kind: str, case: ev.Case) -> None:
        nonlocal active_case
        if in_reject:
            rejected_calls.append((kind, case))
        else:
            active_case = case

    def spy_publish(case: ev.Case, obs: ev.Observation) -> None:
        observe_check("publish", case)
        real_publish(case, obs)

    def spy_discard(case: ev.Case, obs: ev.Observation) -> str:
        observe_check("discard", case)
        return real_discard(case, obs)

    def spy_reject(check: Callable[[], object], reason: str) -> str:
        nonlocal in_reject
        assert not in_reject
        in_reject = True
        rejected_calls.clear()
        try:
            message = real_reject(check, reason)
        finally:
            in_reject = False
        assert active_case is not None
        expected = active_case
        if reason == "entry line":
            # The deliberate exchange changes only the end of the aperture.
            other_end = "last" if active_case.end == "first" else "first"
            expected = replace(active_case, end=other_end)
        assert rejected_calls == [(active_case.kind, expected)], (
            f"{reason}: rejection ran on {rejected_calls}, expected {expected.key}"
        )
        source_tuple = (active_case.level, active_case.end, active_case.client)
        observed[(active_case.kind, source_tuple)].append(reason)
        return message

    monkeypatch.setattr(ev, "check_publish", spy_publish)
    monkeypatch.setattr(ev, "check_discard", spy_discard)
    monkeypatch.setattr(ev, "reject", spy_reject)
    reported = run_challenge()
    publish_total = sum(len(observed[("publish", tup)]) for tup in EXPECTED_TUPLES)
    discard_total = sum(len(observed[("discard", tup)]) for tup in EXPECTED_TUPLES)
    observed_total = sum(len(reasons) for reasons in observed.values())
    assert reported == 180, reported
    assert observed_total == 180 == reported, (observed_total, reported)
    assert publish_total == 18 * 6 == 108, publish_total
    assert discard_total == 18 * 4 == 72, discard_total
    for tup in sorted(EXPECTED_TUPLES):
        pub_reasons = observed[("publish", tup)]
        dis_reasons = observed[("discard", tup)]
        assert len(pub_reasons) == 6 and Counter(pub_reasons) == Counter(
            PUBLISH_REASONS
        ), (tup, pub_reasons)
        assert len(dis_reasons) == 4 and Counter(dis_reasons) == Counter(
            DISCARD_REASONS
        ), (tup, dis_reasons)


def test_valid_observations_pass_and_every_mutation_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each named negative is raised, in the category of its own check (108 publish + 72 discard)."""
    _assert_challenge_accounting(monkeypatch, ev.challenge)


def test_challenge_counts_via_wrapper_without_manual_subtotals() -> None:
    """challenge() must increment its counter only inside the local reject wrapper."""
    tree = ast.parse(Path(ev.__file__).read_text(encoding="utf-8"))
    challenge_fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "challenge"
    )
    nested_fns = [
        node for node in challenge_fn.body if isinstance(node, ast.FunctionDef)
    ]
    assert len(nested_fns) == 1
    wrapper = nested_fns[0]
    wrapper_increments = [
        node
        for node in ast.walk(wrapper)
        if isinstance(node, ast.AugAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "count"
    ]
    assert len(wrapper_increments) == 1
    assert isinstance(wrapper_increments[0].value, ast.Constant)
    assert wrapper_increments[0].value.value == 1
    # No second manual subtotal anywhere outside the local wrapper (only count = 0 init).
    outer_statements = [node for node in challenge_fn.body if node is not wrapper]
    outer_count_aug = [
        node
        for stmt in outer_statements
        for node in ast.walk(stmt)
        if isinstance(node, ast.AugAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "count"
    ]
    assert outer_count_aug == []
    outer_count_assigns = [
        node
        for stmt in outer_statements
        for node in ast.walk(stmt)
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "count" for t in node.targets)
    ]
    assert len(outer_count_assigns) == 1
    assert isinstance(outer_count_assigns[0].value, ast.Constant)
    assert outer_count_assigns[0].value.value == 0


@pytest.mark.parametrize(
    ("drop_kind", "drop_reason", "forge_total"),
    [
        ("publish", "entry line", False),
        ("publish", "entry line", True),
        ("discard", "stale or wrong entry", False),
        ("discard", "stale or wrong entry", True),
        ("discard", "tagged as the fresh one", False),
    ],
)
def test_challenge_accounting_fails_on_missing_publish_or_discard_call(
    monkeypatch: pytest.MonkeyPatch,
    drop_kind: str,
    drop_reason: str,
    forge_total: bool,
) -> None:
    """Omitting the publish exchange-entry call or any discard call fails the guard."""

    def mutated_challenge() -> int:
        count = 0

        def check_reject(kind: str, check: Callable[[], object], reason: str) -> None:
            nonlocal count
            if kind == drop_kind and reason == drop_reason:
                return
            ev.reject(check, reason)
            count += 1

        for level in ev.LEVELS:
            for end in ev.ENDS:
                for client in ev.CLIENTS:
                    case = ev.Case(level, end, client)
                    good = ev.synthetic_publish(case)
                    ev.check_publish(case, good)
                    check_reject(
                        "publish",
                        lambda: ev.check_publish(ev.exchange_entries(case), good),
                        "entry line",
                    )
                    check_reject(
                        "publish",
                        lambda: ev.check_publish(case, replace(good, lines={})),
                        "was not read back",
                    )
                    stale = replace(
                        good,
                        walks=[
                            good.walks[0],
                            replace(good.walks[1], data=good.walks[0].data),
                        ],
                    )
                    check_reject(
                        "publish",
                        lambda: ev.check_publish(case, stale),
                        "stale entry",
                    )
                    check_reject(
                        "publish",
                        lambda: ev.check_publish(
                            case,
                            replace(
                                good,
                                values={
                                    **good.values,
                                    "use": ev.expected_value(case, "old"),
                                },
                            ),
                        ),
                        "not the new frame",
                    )
                    check_reject(
                        "publish",
                        lambda: ev.check_publish(
                            case,
                            replace(
                                good, axi_writes=[(50, case.pte & ~(ev.BLOCK - 1))]
                            ),
                        ),
                        "written back",
                    )
                    lines = dict(good.lines)
                    other = case.other_pte & ~(ev.LINE - 1)
                    lines[other] = bytes(ev.LINE)
                    check_reject(
                        "publish",
                        lambda: ev.check_publish(case, replace(good, lines=lines)),
                        "opposite end",
                    )
                    dcase = ev.Case(level, end, client, "discard")
                    dgood = ev.synthetic_discard(dcase)
                    ev.check_discard(dcase, dgood)
                    tagged = ev.tag_discarded_as_fresh(dgood, dcase)
                    check_reject(
                        "discard",
                        lambda: ev.check_discard(dcase, tagged),
                        "tagged as the fresh one",
                    )
                    check_reject(
                        "discard",
                        lambda: ev.check_discard(ev.exchange_entries(dcase), dgood),
                        "entry line",
                    )
                    check_reject(
                        "discard",
                        lambda: ev.check_discard(
                            dcase,
                            replace(
                                dgood,
                                values={"use": ev.expected_value(dcase, "old")},
                            ),
                        ),
                        "expected the new frame",
                    )
                    bad = replace(
                        dgood,
                        walks=[
                            dgood.walks[0],
                            replace(dgood.walks[1], data=dgood.walks[0].data),
                        ],
                    )
                    check_reject(
                        "discard",
                        lambda: ev.check_discard(dcase, bad),
                        "stale or wrong entry",
                    )
        return 180 if forge_total else count

    with pytest.raises(AssertionError):
        _assert_challenge_accounting(monkeypatch, mutated_challenge)


def test_reject_wrong_reason_no_exception_and_non_assertion_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wrong reasons, missing exceptions and unexpected runtime errors never earn credit."""
    with pytest.raises(AssertionError, match="accepted a broken observation"):
        ev.reject(lambda: None, "entry line")

    def raise_wrong() -> None:
        raise AssertionError("unrelated failure")

    with pytest.raises(AssertionError, match="rejected for the wrong reason"):
        ev.reject(raise_wrong, "entry line")

    def raise_runtime() -> None:
        raise RuntimeError("missing symbol")

    with pytest.raises(RuntimeError, match="missing symbol"):
        ev.reject(raise_runtime, "entry line")

    # End-to-end through challenge(): suppressing a publish rejection fails no-exception control.
    real_publish = ev.check_publish

    def accept_stale(case: ev.Case, obs: ev.Observation) -> None:
        if len(obs.walks) >= 2 and obs.walks[0].data == obs.walks[1].data:
            return
        real_publish(case, obs)

    monkeypatch.setattr(ev, "check_publish", accept_stale)
    with pytest.raises(AssertionError, match="accepted a broken observation"):
        ev.challenge()
    monkeypatch.undo()

    # End-to-end through challenge(): wrong reason on a discard rejection fails wrong-reason control.
    real_discard = ev.check_discard

    def wrong_discard_reason(case: ev.Case, obs: ev.Observation) -> str:
        if len(obs.walks) >= 2 and obs.walks[0].data == obs.walks[1].data:
            raise AssertionError("different category")
        return real_discard(case, obs)

    monkeypatch.setattr(ev, "check_discard", wrong_discard_reason)
    with pytest.raises(AssertionError, match="rejected for the wrong reason"):
        ev.challenge()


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
