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
import struct
import subprocess

import pytest

from sw.apps.vec_perf_bench.check_layout import (
    _matches_copy_driver,
    _relocate_callbacks,
)
from vector_perf import (
    ADDED_BASELINE,
    ADDED_SLOWER,
    VARIANTS,
    BASELINE,
    KNOWN_SLOWER,
    ROOT,
    WIDTHS,
    Counts,
    EARLY_EXIT_NAMES,
    CROSSOVER_NAMES,
    UNGATED_MEMORY_NAMES,
    check_history,
    combine_rosters,
    check_output,
    initial_exceptions,
    parse_output,
    read_variants,
    read_baseline,
    read_exceptions,
)


def test_vector_callback_relocation() -> None:
    """Only rewrite the vector argument at a real instruction boundary."""
    # A compressed NOP puts the AUIPC at 0x1000. Moving the target from
    # 0x800 to 0x1800 keeps the sign-extended low immediate at -2048.
    nop = b"\x01\x00"
    before = struct.pack("<II", 0x617, 0x80060613)
    after = struct.pack("<II", 0x1617, 0x80060613)
    targets = {0x800: 0x1800}
    assert _relocate_callbacks(nop + before + nop, 0xFFE, targets) == nop + after + nop

    # The same address in a1 is the scalar argument. An apparent AUIPC
    # in the upper half of a 32-bit instruction is also ineligible.
    scalar = struct.pack("<II", 0x597, 0x80058593)
    for body in (nop + scalar, b"\x13\x00" + before):
        with pytest.raises(ValueError, match="missing vector callback"):
            _relocate_callbacks(body, 0xFFE, targets)
    repeated = struct.pack("<II", 0xFFFFF617, 0x7F860613)
    with pytest.raises(ValueError, match="duplicate vector callback"):
        _relocate_callbacks(before + repeated, 0x1000, targets)


def test_copy_driver_relocation() -> None:
    """Only the word argument and the matched comparison call may change."""
    # At 0x1000 a2 points at 0x1800. At 0x1008 a1 moves from 0x808 to
    # 0x1808. At 0x1020 the JAL target moves from 0x1024 to 0x1028.
    vector = struct.pack("<II", 0x1617, 0x80060613)
    old = struct.pack("<II", 0x597, 0x80058593)
    new = struct.pack("<II", 0x1597, 0x80058593)
    operands = b"\x01\x00" * 8
    expected = vector + old + operands + struct.pack("<I", 0x4000EF) + old
    actual = vector + new + operands + struct.pack("<I", 0x8000EF) + old

    def matches(body: bytes) -> bool:
        return _matches_copy_driver(
            expected, body, 0x1000, 0x1800, 0x808, 0x1808, 0x1024, 0x1028
        )

    assert matches(actual)
    assert not matches(expected)
    for index in range(len(actual)):
        changed = bytearray(actual)
        changed[index] ^= 1
        assert not matches(bytes(changed))


def test_shared_serial_q4_accumulators() -> None:
    """The common MAC image needs all four 256-bit output registers."""
    kernels = ROOT / "sw/apps/vec_dot4_q4_bench/q4_kernels.S"

    def accumulators(*flags: str) -> list[str]:
        source = subprocess.check_output(
            ["cpp", "-P", "-x", "assembler-with-cpp", *flags, str(kernels)],
            text=True,
            timeout=30,
        )
        body = source.split("dot4_32:", 1)[1].split(".size", 1)[0]
        return [
            line.split()[1].split(",")[0]
            for line in body.splitlines()
            if line.lstrip().startswith("vfmacc.vv")
        ]

    # vec_dot_macs links this control without a width override. Its
    # 512-bit fixtures call another kernel. The Q4 benchmark sets both.
    assert accumulators() == accumulators("-DVEC_VLEN=256") == ["v4", "v5", "v6", "v7"]
    assert accumulators("-DVEC_VLEN=512") == ["v4", "v5"]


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
def test_recorded_main_roster_still_parses(width: int) -> None:
    """The frozen record retains a complete, internally consistent workload roster."""
    baseline = read_baseline((ROOT / BASELINE).read_text())
    lines = []
    rows = [(p, c) for p, c in baseline.items() if p[1] == width]
    for ident, (pair, counts) in enumerate(rows, 1):
        milli = (counts.vector * 1000 + counts.scalar // 2) // counts.scalar
        lines.append(
            f"PAIR {pair[0]} vlen={width} scalar={counts.scalar} vector={counts.vector} "
            f"ratio={milli // 1000}.{milli % 1000:03d} id={ident} OK"
        )
    checked = parse_output("\n".join(lines) + "\n<<PASS>>", width, baseline)
    assert checked == dict(rows)


@pytest.mark.parametrize("vector,ratio", [(101, "1.010"), (100, "1.000")])
def test_new_loss_or_tie_fails(baseline: dict, vector: int, ratio: str) -> None:
    """Reject both regressions past scalar and equality with scalar."""
    text = output().replace("vector=80 ratio=0.800", f"vector={vector} ratio={ratio}")
    with pytest.raises(ValueError, match="new slower pair: win/VLEN128"):
        check_output(
            text, 128, baseline=baseline, exceptions=initial_exceptions(baseline)
        )


# vt_finish writes CRLF and uart_putchar adds another carriage return, so a
# raw capture ends each line with two of them.
@pytest.mark.parametrize("newline", ["\r\r\n", "\r\n", "\n", "\r"])
@pytest.mark.parametrize("width", WIDTHS)
def test_uart_verdict_with_summary(baseline: dict, width: int, newline: str) -> None:
    """Read the firmware's summary and verdict through every line ending."""

    def check(failures: int) -> None:
        summary = f"vec_perf_bench: 13 checks, {failures} failures\n<<PASS>>"
        check_output(
            output(width).replace("<<PASS>>", summary).replace("\n", newline),
            width,
            baseline=baseline,
            exceptions=initial_exceptions(baseline),
        )

    check(0)
    for failures in (1, 10):
        with pytest.raises(ValueError, match="failed checks"):
            check(failures)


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
        ("<<PASS>>", "<<FAIL>>\r\n<<PASS>>", "single terminal"),
        ("<<PASS>>", "<<PASS>>\n<<PASS>>", "single terminal"),
        ("<<PASS>>", "bad<<PASS>>", "single terminal"),
        ("<<PASS>>", "<<PASS>>truncated", "single terminal"),
        ("<<PASS>>", "<<PASS>>\nmore output", "single terminal"),
        (
            "<<PASS>>",
            "vec_perf_bench: 13 checks, 1 failures\r\n<<PASS>>",
            "failed checks",
        ),
        (
            "<<PASS>>",
            "vec_perf_bench_shapes: 42 checks, 10 failures\n<<PASS>>",
            "failed checks",
        ),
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
    assert env["FROST_VERILATOR_THREADS"] == "4"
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


@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("name", sorted(UNGATED_MEMORY_NAMES))
@pytest.mark.parametrize("vector", (80, 132, 200))
def test_memory_probe_classification(width: int, name: str, vector: int) -> None:
    """Extra memory probes retain correctness checks without a cycle allowance."""
    counts = Counts(100, vector)
    historical = {(name, width): counts}
    assert combine_rosters({}, historical) == {}
    text = (
        f"VARIANT {name} vlen={width} scalar=100 vector={vector} "
        f"ratio={vector // 100}.{vector % 100 * 10:03d} id=1 OK\n<<PASS>>"
    )
    check_output(text, width, baseline={}, exceptions=set(), variants={name})
    if vector >= 100:
        with pytest.raises(ValueError, match="new slower pair"):
            check_output(
                text.replace("VARIANT", "PAIR"),
                width,
                baseline=historical,
                exceptions=set(),
            )


def test_early_exits_remain_strict() -> None:
    """Ordinary early exits retain strict comparisons and cannot use exceptions."""
    assert EARLY_EXIT_NAMES == {"strlen_empty", "strcpy_empty", "memcmp_first_256"}
    raw = {str(width): ["strlen_empty"] for width in WIDTHS}
    baseline = {("strlen_empty", width): Counts(100, 200) for width in WIDTHS}
    with pytest.raises(ValueError, match="early-exit pairs cannot"):
        read_exceptions(json.dumps(raw), baseline)
    text = "PAIR memcmp_first_128 vlen=128 scalar=100 vector=100 ratio=1.000 id=1 OK\n<<PASS>>"
    with pytest.raises(ValueError, match="new slower pair"):
        check_output(
            text,
            128,
            baseline={("memcmp_first_128", 128): Counts(100, 80)},
            exceptions=set(),
        )


def test_variants_require_correct_results_ratios_and_full_coverage(
    baseline: dict,
) -> None:
    """Experimental losses are visible, but malformed or missing methods fail closed."""
    text = output().replace(
        "<<PASS>>",
        "VARIANT candidate vlen=128 scalar=100 vector=200 ratio=2.000 id=3 OK\n<<PASS>>",
    )

    def check(text: str) -> None:
        check_output(
            text,
            128,
            baseline=baseline,
            exceptions=initial_exceptions(baseline),
            variants={"candidate"},
        )

    check(text)
    for old, new, message in [
        ("VARIANT candidate", "VARIANT absent", "unknown experimental"),
        ("id=3 OK", "id=3 FAIL", "incorrect vector result"),
        ("ratio=2.000", "ratio=2.001", "ratio disagrees"),
        ("VARIANT candidate", "PAIR candidate", "incomplete workload roster"),
        ("PAIR win", "VARIANT win", "unknown experimental"),
    ]:
        with pytest.raises(ValueError, match=message):
            check(text.replace(old, new))
    with pytest.raises(ValueError, match="incomplete variant roster"):
        check(output())
    with pytest.raises(ValueError, match="separate from strict pairs"):
        check_output(
            output(), 128, baseline=baseline, exceptions=set(), variants={"win"}
        )


@pytest.mark.parametrize("raw", ('["candidate", "candidate"]', "[null]", "{}"))
def test_invalid_variant_roster_fails(raw: str) -> None:
    """Do not silently merge duplicate names or accept malformed experimental coverage."""
    with pytest.raises(ValueError):
        read_variants(raw)


@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("name", sorted(EARLY_EXIT_NAMES))
@pytest.mark.parametrize("vector", (99, 100, 101))
def test_original_early_exits_keep_the_strict_main_rule(
    width: int, name: str, vector: int
) -> None:
    """Crossover allowances cannot admit a tie or a loss for an original early exit."""
    text = (
        f"PAIR {name} vlen={width} scalar=100 vector={vector} "
        f"ratio={vector // 100}.{vector % 100 * 10:03d} id=1 OK\n<<PASS>>"
    )
    baseline = {(name, width): Counts(100, 120)}
    if vector >= 100:
        with pytest.raises(ValueError, match="new slower pair"):
            check_output(text, width, baseline=baseline, exceptions=set())
    else:
        check_output(text, width, baseline=baseline, exceptions=set())


@pytest.mark.parametrize("name", sorted(EARLY_EXIT_NAMES))
def test_original_early_exits_cannot_use_a_stale_exception(name: str) -> None:
    """A forged exception cannot relax any of the original early-exit comparisons."""
    text = f"PAIR {name} vlen=128 scalar=100 vector=200 ratio=2.000 id=1 OK\n<<PASS>>"
    with pytest.raises(ValueError, match="early-exit pair cannot"):
        check_output(
            text,
            128,
            baseline={(name, 128): Counts(100, 200)},
            exceptions={(name, 128)},
        )


def add_crossover_policy(root: Path) -> None:
    """Seed measured memory coverage plus one new strictly winning method."""
    data = {
        "schema_version": 2,
        "measurements_by_vlen": {
            str(w): [
                {"kernel": "memcpy_16", "scalar": 100, "vector": 120},
                {"kernel": "grouped", "scalar": 100, "vector": 80},
            ]
            for w in WIDTHS
        },
    }
    (root / ADDED_BASELINE).write_text(json.dumps(data))
    (root / VARIANTS).write_text('["experiment", "memcpy_16"]')


def test_added_policy_cannot_create_exceptions(tmp_path: Path) -> None:
    """Even an empty additional exception file violates the baseline-only rule."""
    git(tmp_path, "init", "-q")
    write_policy(tmp_path, {str(w): ["loss"] for w in WIDTHS})
    before = commit(tmp_path)
    add_crossover_policy(tmp_path)
    check_history(before, root=tmp_path)
    (tmp_path / ADDED_SLOWER).write_text(json.dumps({str(w): [] for w in WIDTHS}))
    with pytest.raises(ValueError, match="additional known-slower lists are forbidden"):
        check_history(before, root=tmp_path)


def test_added_policy_history_freezes_measurements(tmp_path: Path) -> None:
    """Preserve new workload counts and coverage without creating exceptions."""
    git(tmp_path, "init", "-q")
    write_policy(tmp_path, {str(w): ["loss"] for w in WIDTHS})
    add_crossover_policy(tmp_path)
    before = commit(tmp_path)
    path = tmp_path / ADDED_BASELINE
    raw = json.loads(path.read_text())
    raw["measurements_by_vlen"]["128"][0]["vector"] += 1
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="measurements and coverage must be retained"):
        check_history(before, root=tmp_path)


@pytest.mark.parametrize("name", sorted(UNGATED_MEMORY_NAMES))
def test_no_ungated_memory_probe_can_be_an_ordinary_exception(name: str) -> None:
    """Measured memory probes cannot enter the strict exception list."""
    assert len(CROSSOVER_NAMES) == 30
    assert len(UNGATED_MEMORY_NAMES) == 9
    text = json.dumps({str(w): [name] for w in WIDTHS})
    baseline = {(name, w): Counts(100, 120) for w in WIDTHS}
    with pytest.raises(ValueError, match="ungated memory probes cannot"):
        read_exceptions(text, baseline)


@pytest.mark.parametrize("path", (ADDED_BASELINE, VARIANTS))
def test_added_coverage_cannot_be_deleted(tmp_path: Path, path: Path) -> None:
    """Do not let an absent file bypass the history ratchet."""
    git(tmp_path, "init", "-q")
    write_policy(tmp_path, {str(w): ["loss"] for w in WIDTHS})
    add_crossover_policy(tmp_path)
    before = commit(tmp_path)
    (tmp_path / path).unlink()
    with pytest.raises(ValueError, match="coverage must be retained"):
        check_history(before, root=tmp_path)


def test_strict_rows_cannot_become_variants(tmp_path: Path) -> None:
    """Experimental output cannot replace an original or added strict workload."""
    git(tmp_path, "init", "-q")
    write_policy(tmp_path, {str(w): ["loss"] for w in WIDTHS})
    add_crossover_policy(tmp_path)
    before = commit(tmp_path)
    (tmp_path / VARIANTS).write_text('["grouped", "experiment"]')
    with pytest.raises(ValueError, match="cannot replace strict pairs"):
        check_history(before, root=tmp_path)


@pytest.mark.parametrize(
    "name",
    (
        "dot_i8_acc2_m2_n64",
        "dot_i8_acc2_m4_n64",
        "dot_i16_acc2_m4_n64",
        "dot_i8_acc2_m8_n64",
        "dot_i16_acc2_m8_n64",
    ),
)
@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("vector", (80, 100, 120))
def test_protected_variant_requires_a_strict_win(
    baseline: dict, name: str, width: int, vector: int
) -> None:
    """Retain variant output labels while protecting measured all-width wins."""
    text = output(width).replace(
        "<<PASS>>",
        f"VARIANT {name} vlen={width} scalar=100 vector={vector} "
        f"ratio={vector // 100}.{vector % 100 * 10:03d} id=3 OK\n<<PASS>>",
    )
    if vector >= 100:
        with pytest.raises(ValueError, match=f"new slower pair: {name}/VLEN{width}"):
            check_output(
                text,
                width,
                baseline=baseline,
                exceptions=initial_exceptions(baseline),
                variants={name},
            )
    else:
        assert (
            len(
                check_output(
                    text,
                    width,
                    baseline=baseline,
                    exceptions=initial_exceptions(baseline),
                    variants={name},
                )
            )
            == 2
        )


def test_protected_variant_cannot_use_an_exception(baseline: dict) -> None:
    """An exception cannot hide a regression in a protected alternative."""
    name = "dot_i8_acc2_m2_n64"
    text = output().replace(
        "<<PASS>>",
        f"VARIANT {name} vlen=128 scalar=100 vector=120 ratio=1.200 id=3 OK\n<<PASS>>",
    )
    with pytest.raises(ValueError, match="new slower pair"):
        check_output(
            text,
            128,
            baseline=baseline,
            exceptions=initial_exceptions(baseline) | {(name, 128)},
            variants={name},
        )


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


@pytest.mark.parametrize("vector", (80, 100, 120))
def test_main_admission_keeps_overlapping_history_strict(vector: int) -> None:
    """An old added measurement cannot relax a workload admitted by main."""
    pair = ("strlen_16", 128)
    added = {pair: Counts(100, 120)}
    baseline = {pair: Counts(100, vector)}
    if vector < 100:
        assert combine_rosters(baseline, added) == baseline
        assert added[pair] == Counts(100, 120)
    else:
        with pytest.raises(
            ValueError, match="overlapping baseline workloads must strictly"
        ):
            combine_rosters(baseline, added)
