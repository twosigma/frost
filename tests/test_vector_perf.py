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

"""Exercise vector performance regressions, recoveries and exception history."""

import json
from pathlib import Path
import subprocess

import pytest

from vector_perf import (
    BASELINE,
    KNOWN_SLOWER,
    ROOT,
    WIDTHS,
    Counts,
    check_history,
    check_output,
    initial_exceptions,
    read_baseline,
    read_exceptions,
)


@pytest.fixture
def baseline() -> dict[tuple[str, int], Counts]:
    """Provide one persistent loss and one winner at each supported width."""
    return {
        (name, width): Counts(100, cycles)
        for width in WIDTHS
        for name, cycles in [("loss", 120), ("win", 80)]
    }


def output(width: int = 128) -> str:
    """Supply a complete small UART sample with a successful completion marker."""
    return (
        f"PAIR loss vlen={width} scalar=100 vector=120 ratio=1.200 id=1 OK\n"
        f"PAIR win vlen={width} scalar=100 vector=80 ratio=0.800 id=2 OK\n"
        "<<PASS>>\n"
    )


@pytest.mark.parametrize("width", WIDTHS)
def test_recorded_main_counts_validate_with_the_initial_exceptions(width: int) -> None:
    """The frozen record remains replayable after future exceptions are removed."""
    baseline = read_baseline((ROOT / BASELINE).read_text())
    lines = []
    rows = [(p, c) for p, c in baseline.items() if p[1] == width]
    for ident, (pair, counts) in enumerate(rows, 1):
        milli = (counts.vector * 1000 + counts.scalar // 2) // counts.scalar
        lines.append(
            f"PAIR {pair[0]} vlen={width} scalar={counts.scalar} vector={counts.vector} "
            f"ratio={milli // 1000}.{milli % 1000:03d} id={ident} OK"
        )
    checked = check_output(
        "\n".join(lines) + "\n<<PASS>>",
        width,
        baseline=baseline,
        exceptions=initial_exceptions(baseline),
    )
    assert checked == dict(rows)


@pytest.mark.parametrize("vector,ratio", [(101, "1.010"), (100, "1.000")])
def test_new_loss_or_tie_fails(baseline: dict, vector: int, ratio: str) -> None:
    """Reject both regressions past scalar and equality with scalar."""
    text = output().replace("vector=80 ratio=0.800", f"vector={vector} ratio={ratio}")
    with pytest.raises(ValueError, match="new slower pair: win/VLEN128"):
        check_output(
            text, 128, baseline=baseline, exceptions=initial_exceptions(baseline)
        )


def test_a_recovery_requires_removing_its_exception(baseline: dict) -> None:
    """Make recovery fail until the corresponding exception is removed."""
    text = output().replace("vector=120 ratio=1.200", "vector=99 ratio=0.990")
    known = initial_exceptions(baseline)
    with pytest.raises(ValueError, match="recovered pair must leave"):
        check_output(text, 128, baseline=baseline, exceptions=known)
    known.remove(("loss", 128))
    check_output(text, 128, baseline=baseline, exceptions=known)


def test_rounded_ratio_does_not_turn_a_strict_win_into_a_tie(baseline: dict) -> None:
    """Decide the threshold from counts when the printed ratio rounds to one."""
    text = output().replace(
        "scalar=100 vector=80 ratio=0.800", "scalar=10000 vector=9999 ratio=1.000"
    )
    rows = check_output(
        text, 128, baseline=baseline, exceptions=initial_exceptions(baseline)
    )
    assert not rows["win", 128].loses


def test_exception_is_specific_to_vector_length(baseline: dict) -> None:
    """Do not let a narrow-width exception excuse a wider-width loss."""
    with pytest.raises(ValueError, match="new slower pair: loss/VLEN256"):
        check_output(output(256), 256, baseline=baseline, exceptions={("loss", 128)})


@pytest.mark.parametrize(
    "old,new,message",
    [
        (
            "PAIR win vlen=128 scalar=100 vector=80 ratio=0.800 id=2 OK\n",
            "",
            "incomplete workload",
        ),
        ("PAIR win ", "PAIR absent ", "unknown="),
        ("vlen=128", "vlen=256", "wrong VLEN"),
        ("id=2", "id=1", "duplicate comparison"),
        ("id=2", "id=4", "consecutive"),
        ("ratio=1.200", "ratio=1.201", "ratio disagrees"),
        ("scalar=100", "scalar=0", "nonpositive"),
        (" OK", " FAIL", "incorrect vector result"),
        ("vector=120", "vector=garbage", "malformed"),
        ("<<PASS>>", "", "missing successful"),
    ],
)
def test_invalid_output_cannot_hide_a_pair(
    baseline: dict, old: str, new: str, message: str
) -> None:
    """Fail closed for missing coverage, malformed data and incorrect results."""
    with pytest.raises(ValueError, match=message):
        check_output(
            output().replace(old, new),
            128,
            baseline=baseline,
            exceptions=initial_exceptions(baseline),
        )


def test_duplicate_kernel_rows_fail_even_with_distinct_ids(baseline: dict) -> None:
    """Reject a repeated kernel even when its row identifier is different."""
    text = output() + "PAIR win vlen=128 scalar=100 vector=80 ratio=0.800 id=3 OK\n"
    with pytest.raises(ValueError, match="duplicate comparison"):
        check_output(
            text, 128, baseline=baseline, exceptions=initial_exceptions(baseline)
        )


@pytest.mark.parametrize(
    "names,message",
    [
        (["loss", "loss"], "duplicate exception"),
        (["win"], "outside the initial"),
        (["unknown"], "outside the initial"),
    ],
)
def test_exception_file_rejects_duplicates_and_unmeasured_losses(
    baseline: dict, names: list[str], message: str
) -> None:
    """Keep exception entries unique and inside the measured initial losers."""
    data = {str(w): ["loss"] for w in WIDTHS}
    data["128"] = names
    with pytest.raises(ValueError, match=message):
        read_exceptions(json.dumps(data), baseline)


def git(root: Path, *args: str) -> str:
    """Run isolated history operations with an explicit test identity."""
    return subprocess.check_output(
        [
            "git",
            "-c",
            "user.name=Regression test",
            "-c",
            "user.email=test@example.invalid",
            *args,
        ],
        cwd=root,
        text=True,
    ).strip()


def write_policy(root: Path, known: dict[str, list[str]]) -> None:
    """Write a minimal three-width policy into an isolated repository."""
    directory = root / BASELINE.parent
    directory.mkdir(parents=True, exist_ok=True)
    raw = {
        "schema_version": 3,
        "measurements_by_vlen": {
            str(w): [
                {"kernel": "loss", "scalar": 100, "vector": 120},
                {"kernel": "win", "scalar": 100, "vector": 80},
            ]
            for w in WIDTHS
        },
    }
    (root / BASELINE).write_text(json.dumps(raw))
    (root / KNOWN_SLOWER).write_text(json.dumps(known))


def commit(root: Path) -> str:
    """Checkpoint the isolated policy and return its immutable revision."""
    git(root, "add", ".")
    git(root, "commit", "--allow-empty", "-qm", "Record comparison policy")
    return git(root, "rev-parse", "HEAD")


def test_git_history_rejects_readding_a_removed_pair(tmp_path: Path) -> None:
    """Exercise a removal followed by a forbidden re-addition through Git history."""
    git(tmp_path, "init", "-q")
    known = {str(w): ["loss"] for w in WIDTHS}
    write_policy(tmp_path, known)
    original = commit(tmp_path)
    known["128"] = []
    write_policy(tmp_path, known)
    check_history(original, root=tmp_path)
    recovered = commit(tmp_path)
    known["128"] = ["loss"]
    write_policy(tmp_path, known)
    with pytest.raises(ValueError, match="only shrink; added"):
        check_history(recovered, root=tmp_path)


def test_initial_list_can_shrink_and_missing_base_is_an_error(tmp_path: Path) -> None:
    """Allow recovery before landing while requiring a resolvable base."""
    git(tmp_path, "init", "-q")
    before_gate = commit(tmp_path)
    known = {str(w): ["loss"] for w in WIDTHS}
    write_policy(tmp_path, known)
    check_history(before_gate, root=tmp_path)
    known["128"] = []
    write_policy(tmp_path, known)
    check_history(before_gate, root=tmp_path)
    known["128"] = ["win"]
    write_policy(tmp_path, known)
    with pytest.raises(ValueError, match="outside the initial slower pairs"):
        check_history(before_gate, root=tmp_path)
    known["128"] = []
    write_policy(tmp_path, known)
    with pytest.raises(ValueError, match="cannot resolve ratchet base"):
        check_history("no-such-revision", root=tmp_path)


def test_removing_benchmark_coverage_cannot_bypass_the_gate(tmp_path: Path) -> None:
    """Prevent deleting a workload from the historical roster to hide a loss."""
    git(tmp_path, "init", "-q")
    known = {str(w): ["loss"] for w in WIDTHS}
    write_policy(tmp_path, known)
    before = commit(tmp_path)
    path = tmp_path / BASELINE
    raw = json.loads(path.read_text())
    for rows in raw["measurements_by_vlen"].values():
        rows.pop()
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="workload coverage must be retained"):
        check_history(before, root=tmp_path)


def test_rewriting_initial_counts_cannot_bypass_the_gate(tmp_path: Path) -> None:
    """Keep the measured reference immutable after its first commit."""
    git(tmp_path, "init", "-q")
    write_policy(tmp_path, {str(w): ["loss"] for w in WIDTHS})
    before = commit(tmp_path)
    path = tmp_path / BASELINE
    raw = json.loads(path.read_text())
    raw["measurements_by_vlen"]["128"][0]["vector"] += 1
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="initial measurements"):
        check_history(before, root=tmp_path)


@pytest.mark.parametrize("vector", (80, 100, 120))
def test_new_workload_admission_requires_a_strict_win(
    tmp_path: Path, vector: int
) -> None:
    """Retain old counts while admitting only new winners at every width."""
    git(tmp_path, "init", "-q")
    write_policy(tmp_path, {str(w): ["loss"] for w in WIDTHS})
    before = commit(tmp_path)
    path = tmp_path / BASELINE
    raw = json.loads(path.read_text())
    for width in WIDTHS:
        raw["measurements_by_vlen"][str(width)].append(
            {"kernel": "new", "scalar": 100, "vector": vector}
        )
    path.write_text(json.dumps(raw))
    if vector < 100:
        check_history(before, root=tmp_path)
    else:
        with pytest.raises(ValueError, match="new baseline workloads must strictly"):
            check_history(before, root=tmp_path)


def test_schema_v2_base_resets_baseline_epoch_while_keeping_coverage(
    tmp_path: Path,
) -> None:
    """Allow refreshed warmed counts from schema 2 while enforcing coverage."""
    git(tmp_path, "init", "-q")
    directory = tmp_path / BASELINE.parent
    directory.mkdir(parents=True, exist_ok=True)
    v2_raw = {
        "schema_version": 2,
        "measurements_by_vlen": {
            str(w): [
                {"kernel": "loss", "scalar": 100, "vector": 120},
                {"kernel": "win", "scalar": 130, "vector": 120},
            ]
            for w in WIDTHS
        },
    }
    (tmp_path / BASELINE).write_text(json.dumps(v2_raw))
    (tmp_path / KNOWN_SLOWER).write_text(json.dumps({str(w): ["loss"] for w in WIDTHS}))
    before = commit(tmp_path)

    v3_raw = {
        "schema_version": 3,
        "measurements_by_vlen": {
            str(w): [
                {"kernel": "loss", "scalar": 100, "vector": 120},
                {"kernel": "win", "scalar": 100, "vector": 110},
            ]
            for w in WIDTHS
        },
    }
    (tmp_path / BASELINE).write_text(json.dumps(v3_raw))
    (tmp_path / KNOWN_SLOWER).write_text(
        json.dumps({str(w): ["loss", "win"] for w in WIDTHS})
    )
    check_history(before, root=tmp_path)

    # Dropped workload coverage still fails across the schema transition.
    dropped = {
        "schema_version": 3,
        "measurements_by_vlen": {
            str(w): [{"kernel": "loss", "scalar": 100, "vector": 120}] for w in WIDTHS
        },
    }
    (tmp_path / BASELINE).write_text(json.dumps(dropped))
    (tmp_path / KNOWN_SLOWER).write_text(json.dumps({str(w): ["loss"] for w in WIDTHS}))
    with pytest.raises(ValueError, match="workload coverage must be retained"):
        check_history(before, root=tmp_path)

    # New workloads introduced during the schema transition must still strictly win.
    added_loss = {
        "schema_version": 3,
        "measurements_by_vlen": {
            str(w): [
                {"kernel": "loss", "scalar": 100, "vector": 120},
                {"kernel": "win", "scalar": 100, "vector": 110},
                {"kernel": "added", "scalar": 100, "vector": 110},
            ]
            for w in WIDTHS
        },
    }
    (tmp_path / BASELINE).write_text(json.dumps(added_loss))
    (tmp_path / KNOWN_SLOWER).write_text(
        json.dumps({str(w): ["loss", "win", "added"] for w in WIDTHS})
    )
    with pytest.raises(ValueError, match="new baseline workloads must strictly"):
        check_history(before, root=tmp_path)


SHORT_STRING_KERNELS = tuple(
    f"{kernel}_{length}"
    for length in (16, 32, 64)
    for kernel in (
        "strlen",
        "strchr_miss",
        "strcpy",
        "memcmp_equal",
        "memcmp_first",
        "memcmp_last",
        "strchr_last",
        "strchr_first",
    )
)


@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("kernel", SHORT_STRING_KERNELS)
def test_short_string_regression_fails_the_gate(width: int, kernel: str) -> None:
    """Require all 24 short rows and reject a tie without granting exceptions."""
    roster = read_baseline((ROOT / BASELINE).read_text())
    known = read_exceptions((ROOT / KNOWN_SLOWER).read_text(), roster)
    short = {(name, width): roster[name, width] for name in SHORT_STRING_KERNELS}
    assert all(not counts.loses for counts in short.values())
    assert not short.keys() & known

    lines = []
    for ident, ((name, _), counts) in enumerate(short.items(), 1):
        vector = counts.scalar if name == kernel else counts.vector
        ratio = (vector * 1000 + counts.scalar // 2) // counts.scalar
        lines.append(
            f"PAIR {name} vlen={width} scalar={counts.scalar} vector={vector} "
            f"ratio={ratio // 1000}.{ratio % 1000:03} id={ident} OK"
        )
    with pytest.raises(ValueError, match=f"new slower pair: {kernel}/VLEN{width}"):
        check_output(
            "\n".join([*lines, "<<PASS>>"]), width, baseline=short, exceptions=set()
        )
    with pytest.raises(ValueError, match="incomplete workload roster"):
        check_output(
            "\n".join([*lines[1:], "<<PASS>>"]), width, baseline=short, exceptions=set()
        )


def test_checked_in_exceptions_only_shrink() -> None:
    """Check the working policy against the supplied CI or local base."""
    check_history()


@pytest.mark.parametrize("width", WIDTHS)
def test_each_width_is_collected_once_with_fixed_memory_and_seed(width: int) -> None:
    """Collect every width once with reproducible performance settings."""
    from test_run_cocotb import DDR_TIER_EXCLUDE, REAL_PROGRAM_TESTS, TEST_REGISTRY

    name = f"vec_perf_bench_v{width}"
    config = TEST_REGISTRY[name]
    assert name in REAL_PROGRAM_TESTS and name in DDR_TIER_EXCLUDE
    assert not config.rerun_after_reset
    assert {
        "-GDDR_MODEL_LATENCY=80",
        "-GDDR_MODEL_LATENCY_JITTER=0",
        "-GDDR_MODEL_REORDER=0",
    } <= set(config.verilator_extra_args)
    env = dict(config.extra_env)
    assert env["FROST_COCOTB_MEM_CONFIG"] == "ddr"
    assert env["COCOTB_RANDOM_SEED"] == "1"
    assert env["FROST_RANDOM_START_SEED"] == ""
    assert env["FROST_RANDOM_START"] == "0"
    assert env["FROST_STARTUP_SWEEP"] == "0"
    budgets = json.loads(
        (ROOT / "tests/fixtures/ci_real_program_budgets.json").read_text()
    )
    record = next(
        record
        for record in reversed(budgets["local_measurements"])
        if record["program"] == name
    )
    minimum = (record["measured_cycles"]["bram"] * 11 + 4) // 5
    assert int(env["COCOTB_MAX_CYCLES"]) == minimum


@pytest.mark.parametrize("coverage", ("0", "1"))
@pytest.mark.parametrize("width", WIDTHS)
def test_job_randomization_cannot_change_the_performance_sample(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, coverage: str, width: int
) -> None:
    """Keep archived startup conditions when a CI job requests random startup."""
    from ci_sim_models import settings
    import random_start_sweep
    from test_run_cocotb import CocotbRunner

    monkeypatch.setenv("FROST_RANDOM_START_SEED", "changing-job-seed")
    monkeypatch.setenv("FROST_RANDOM_START", "1")
    monkeypatch.setenv("FROST_STARTUP_SWEEP", "1")
    monkeypatch.setenv("FROST_DDR_MODEL_SEED", "changing-memory-seed")
    monkeypatch.setenv("FROST_COVERAGE", coverage)
    monkeypatch.delenv("FROST_SIM_MODELS", raising=False)
    checked: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        random_start_sweep, "check_built_model", lambda *args: checked.append(args)
    )
    runner = CocotbRunner.for_test(f"vec_perf_bench_v{width}")
    try:
        env = runner.setup_environment()
        assert env["FROST_RANDOM_START_SEED"] == ""
        assert env["FROST_RANDOM_START"] == "0"
        assert env["FROST_STARTUP_SWEEP"] == "0"
        assert "FROST_RANDOM_START" not in settings("frost", env)
        assert env["FROST_DDR_TIMING_ARGS"].split() == [
            "-GDDR_MODEL_LATENCY=80",
            "-GDDR_MODEL_LATENCY_JITTER=0",
            "-GDDR_MODEL_REORDER=0",
        ]
        runner._update_verilator_toplevel_marker(tmp_path)
        assert (tmp_path / ".last_toplevel").read_text() == "frost"
        assert not checked
    finally:
        runner.restore_environment()


def test_startup_planner_skips_fixed_start_comparisons(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Do not allocate a sweep for entries that explicitly opt out of the job."""
    import random_start_sweep

    monkeypatch.setenv("FROST_STARTUP_SWEEP", "1")
    monkeypatch.setenv("FROST_RANDOM_START", "1")
    monkeypatch.setenv("FROST_STARTUP_SEEDS", "1")
    monkeypatch.setattr(random_start_sweep, "__file__", str(tmp_path / "sweep.py"))
    names = [f"vec_perf_bench_v{width}" for width in WIDTHS]
    random_start_sweep.plan_startup_sweeps(names)
    plan = tmp_path / "startup_sweep" / "plan.json"
    assert not plan.exists()
    random_start_sweep.plan_startup_sweeps([*names, "hello_world"])
    assert json.loads(plan.read_text())["builds"] == 1
