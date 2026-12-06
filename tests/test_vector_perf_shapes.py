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

"""Keep new software method comparisons complete and subject to the strict gate."""

import json
from pathlib import Path

import pytest

from test_vector_perf import commit, git, write_policy
from vector_perf import BASELINE, ROOT, WIDTHS, Counts, read_baseline
from vector_perf_shapes import (
    SHAPES,
    Shape,
    check_shapes_history,
    check_shapes_output,
    read_shapes,
)


def policy(vector: int = 120, scalar: int = 100) -> str:
    """Provide one method of an already excepted kernel at all widths."""
    return json.dumps(
        {
            "schema_version": 1,
            "methods": [
                {
                    "kernel": "loss_tile4",
                    "reference": "loss",
                    "measurements_by_vlen": {
                        str(w): {"scalar": scalar, "vector": vector} for w in WIDTHS
                    },
                }
            ],
        }
    )


def sample(width: int = 128, scalar: int = 100, vector: int = 120) -> str:
    """Build one self-checked completed-call sample."""
    milli = (vector * 1000 + scalar // 2) // scalar
    return (
        f"PAIR loss_tile4 vlen={width} scalar={scalar} vector={vector} "
        f"ratio={milli // 1000}.{milli % 1000:03d} id=1 OK\n<<PASS>>\n"
    )


def shapes(vector: int = 120) -> dict[tuple[str, int], Shape]:
    """Provide one historical method measurement at every width."""
    return {("loss_tile4", w): Shape("loss", Counts(100, vector)) for w in WIDTHS}


@pytest.mark.parametrize("width", WIDTHS)
def test_new_methods_cannot_inherit_a_kernel_exception(width: int) -> None:
    """The original method's exception never authorizes another losing row."""
    with pytest.raises(ValueError, match="new slower pair"):
        check_shapes_output(sample(width), width, shapes=shapes())


@pytest.mark.parametrize("vector", (100, 101))
def test_ties_and_losses_fail_after_a_recorded_win(vector: int) -> None:
    """Equality and regressions past scalar never meet the strict goal."""
    with pytest.raises(ValueError, match="new slower pair"):
        check_shapes_output(sample(vector=vector), 128, shapes=shapes(99))


def test_live_recovery_does_not_rewrite_historical_measurements() -> None:
    """The initial slow count remains evidence while a new measured count wins."""
    check_shapes_output(sample(vector=99), 128, shapes=shapes())


@pytest.mark.parametrize(
    "change,expected",
    [
        ("duplicate", "duplicate"),
        ("width", "cover VLEN"),
        ("name", "distinct method"),
        ("count", "positive integers"),
    ],
)
def test_policy_rejects_ambiguous_or_missing_methods(
    change: str, expected: str
) -> None:
    """Reject ways to misidentify or omit a measured pair."""
    baseline = {("loss", w): Counts(100, 120) for w in WIDTHS}
    raw = json.loads(policy())
    method = raw["methods"][0]
    if change == "duplicate":
        raw["methods"].append(method)
    elif change == "width":
        method["measurements_by_vlen"].pop("128")
    elif change == "name":
        method["reference"] = "unrelated"
    else:
        method["measurements_by_vlen"]["128"]["vector"] = 0
    with pytest.raises(ValueError, match=expected):
        read_shapes(json.dumps(raw), baseline)


@pytest.mark.parametrize(
    "change,expected",
    [
        ("vector", "initial FP software measurements"),
        ("scalar", "initial FP software measurements"),
        ("coverage", "coverage must be retained"),
    ],
)
def test_method_history_retains_initial_measurements_and_coverage(
    tmp_path: Path, change: str, expected: str
) -> None:
    """Preserve the original measurements and every registered method."""
    git(tmp_path, "init", "-q")
    known = {str(w): ["loss"] for w in WIDTHS}
    write_policy(tmp_path, known)
    (tmp_path / SHAPES).write_text(policy())
    before = commit(tmp_path)
    if change == "vector":
        (tmp_path / SHAPES).write_text(policy(121))
    elif change == "scalar":
        (tmp_path / SHAPES).write_text(policy(scalar=101))
    elif change == "coverage":
        raw = json.loads(policy())
        raw["methods"][0]["kernel"] = "loss_other"
        (tmp_path / SHAPES).write_text(json.dumps(raw))
    with pytest.raises(ValueError, match=expected):
        check_shapes_history(before, root=tmp_path)


def test_method_history_cannot_reset_the_initial_measurement(tmp_path: Path) -> None:
    """A successful later sample cannot replace the immutable initial evidence."""
    git(tmp_path, "init", "-q")
    write_policy(tmp_path, {str(w): ["loss"] for w in WIDTHS})
    (tmp_path / SHAPES).write_text(policy())
    before = commit(tmp_path)
    (tmp_path / SHAPES).write_text(policy(99))
    with pytest.raises(ValueError, match="initial FP software measurements"):
        check_shapes_history(before, root=tmp_path)


def test_checked_in_shapes_keep_the_kernel_ratchet() -> None:
    """Apply both historical policies to the actual checkout."""
    check_shapes_history()


@pytest.mark.parametrize("width", WIDTHS)
def test_shapes_are_collected_once_with_the_same_measurement_conditions(
    width: int,
) -> None:
    """Match fixed memory/start settings and include the numerical checks in CI."""
    from test_run_cocotb import DDR_TIER_EXCLUDE, REAL_PROGRAM_TESTS, TEST_REGISTRY

    name = f"vec_perf_bench_shapes_v{width}"
    assert name in REAL_PROGRAM_TESTS and name in DDR_TIER_EXCLUDE
    config = TEST_REGISTRY[name]
    original = TEST_REGISTRY[f"vec_perf_bench_v{width}"]
    assert config.app_name == "vec_perf_bench_shapes"
    assert not config.rerun_after_reset
    assert config.verilator_extra_args == original.verilator_extra_args
    env = dict(config.extra_env)
    for key, value in original.extra_env:
        if key != "COCOTB_MAX_CYCLES":
            assert env[key] == value
    baseline = read_baseline((ROOT / BASELINE).read_text())
    methods = read_shapes((ROOT / SHAPES).read_text(), baseline)
    assert len([pair for pair in methods if pair[1] == width]) == 2
