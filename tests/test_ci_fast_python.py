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

"""Unit tests for the Fast Python parallel runner and planner fast paths."""

from __future__ import annotations

from collections import Counter
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from _pytest.mark.expression import Expression
import pytest

import ci_fast_python
from ci_matrix import workflow, workflow_jobs
import ci_sim_plan
from ci_verilator import job_matrix
from subprocess_workers import INNER_WORKERS_ENV, bounded_subprocess_workers


@pytest.mark.parametrize(
    ("slots", "cap", "cpus", "limit", "expected"),
    [
        (" 3 ", "1", 1, 4, 3),
        ("8", "16", 16, 2, 2),
        (None, "6", 2, 4, 2),
        ("0", " 2 ", 8, 4, 2),
        ("bad", None, 8, 4, 4),
        ("²", "2", 8, 4, 2),
        ("٢", "3", 8, 4, 3),
        (None, "٢", 8, 4, 4),
        (None, "²", 2, 4, 2),
        ("3", None, 8, 0, 1),
        (None, "3", 8, 0, 1),
        (None, "0", None, 3, 1),
    ],
)
def test_subprocess_worker_limits(
    monkeypatch: pytest.MonkeyPatch,
    slots: str | None,
    cap: str | None,
    cpus: int | None,
    limit: int,
    expected: int,
) -> None:
    """Use the runner's allocation first, otherwise cap the host CPU count."""
    for name, value in (
        (INNER_WORKERS_ENV, slots),
        ("NUMBER_OF_CPU_CORES", cap),
    ):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.setattr(os, "cpu_count", lambda: cpus)
    assert bounded_subprocess_workers(limit) == expected


def test_runner_ignores_nondecimal_cpu_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Invalid environment settings fall back to the process's available CPUs."""
    monkeypatch.setenv("NUMBER_OF_CPU_CORES", "²")
    monkeypatch.setattr(os, "process_cpu_count", lambda: 3, raising=False)
    assert ci_fast_python.available_cpus() == 3


def test_extract_and_split_pytest_args() -> None:
    """Accept pytest, python3 -m pytest, and raw flags while splitting targets."""
    assert ci_fast_python.extract_pytest_args(
        ["--", "pytest", "tests", "-m", "not slow", "-v"]
    ) == ["tests", "-m", "not slow", "-v"]
    assert ci_fast_python.extract_pytest_args(
        ["python3", "-m", "pytest", "tests/a.py", "-k", "foo"]
    ) == ["tests/a.py", "-k", "foo"]
    assert ci_fast_python.extract_pytest_args(["tests", "-q"]) == ["tests", "-q"]
    with pytest.raises(ValueError, match="missing pytest command"):
        ci_fast_python.extract_pytest_args(["--"])

    opts, targets = ci_fast_python.split_pytest_args(
        ["tests", "-m", "not slow", "-v", "--rootdir", "/tmp/x", "tests/b.py"]
    )
    assert opts == ["-m", "not slow", "-v", "--rootdir", "/tmp/x"]
    assert targets == ["tests", "tests/b.py"]
    opts, targets = ci_fast_python.split_pytest_args(
        ["-r", "a", "tests", "--log-level", "INFO", "--junit-prefix", "worker"]
    )
    assert opts == ["-r", "a", "--log-level", "INFO", "--junit-prefix", "worker"]
    assert targets == ["tests"]


def test_option_operands() -> None:
    """Keep pytest option operands distinct from options and test paths."""
    opts = ["--capture", "fd", "--import-mode", "importlib", "--log-cli-level", "INFO"]
    assert ci_fast_python.split_pytest_args([*opts, "suite"]) == (opts, ["suite"])
    assert ci_fast_python.split_pytest_args(["-k", "--rootdir", "sub"]) == (
        ["-k", "--rootdir"],
        ["sub"],
    )
    assert ci_fast_python._strip_reporting_flags(["-k", "-v", "-v"]) == ["-k", "-v"]


@pytest.mark.parametrize("rootdir", [("--rootdir", "suite"), ("--rootdir=suite",)])
def test_runner_relative_rootdir(tmp_path: Path, rootdir: tuple[str, ...]) -> None:
    """Collection and worker file paths resolve from the same subprocess cwd."""
    suite = tmp_path / "suite"
    suite.mkdir()
    (tmp_path / "test_relative.py").write_text("def test_wrong(): assert False\n")
    (suite / "test_relative.py").write_text("def test_ok():\n    pass\n")
    assert (
        ci_fast_python.run_fast_python_parallel(
            1, [*rootdir, "suite", "-r", "a", "--log-level", "INFO"], cwd=tmp_path
        )
        == 0
    )


def test_split_pytest_logging_capture_and_import_options() -> None:
    """Preserve separate logging, capture and import-mode option values."""
    args = [
        "--config-file",
        "pytest.ini",
        "--show-capture",
        "no",
        "--pdbcls",
        "debugger:Debugger",
        "--junitprefix",
        "tests",
        "--lfnf",
        "all",
        "--last-failed-no-failures",
        "none",
        "--log-disable",
        "example",
        "--log-cli-level",
        "INFO",
        "--capture",
        "sys",
        "--import-mode",
        "importlib",
    ]
    assert ci_fast_python.split_pytest_args([*args, "tests"]) == (args, ["tests"])


@pytest.mark.parametrize(
    "root_option", [(), ("--rootdir", "suite"), ("--rootdir=suite",)]
)
def test_worker_uses_the_collected_root(
    tmp_path: Path, root_option: tuple[str, ...]
) -> None:
    """Execute the collected file when an identically named file exists in cwd."""
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (suite / "test_same.py").write_text("def test_in_suite(): pass\n", encoding="utf-8")
    (tmp_path / "test_same.py").write_text(
        "def test_in_cwd(): raise AssertionError('wrong test file')\n", encoding="utf-8"
    )

    rc = ci_fast_python.run_fast_python_parallel(
        1, [*root_option, "suite/test_same.py"], cwd=tmp_path
    )
    assert rc == 0


def test_worker_runs_bare_target_outside_rootdir(tmp_path: Path) -> None:
    """An empty node path must not select the suite's same-named file."""
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_same.py").write_text(
        "def test_suite(): assert False\n", encoding="utf-8"
    )
    (tmp_path / "test_same.py").write_text("def test_cwd(): pass\n", encoding="utf-8")
    rc = ci_fast_python.run_fast_python_parallel(
        2, ["--rootdir", "suite", "--show-capture", "no", "test_same.py"], cwd=tmp_path
    )
    assert rc == 0


def test_plan_work_units_slots_sharding_and_batching(tmp_path: Path) -> None:
    """Schedule multi-slot files first, shard only safe large files, and batch tiny ones."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_big_plain.py").write_text(
        "def test_ok():\n    pass\n", encoding="utf-8"
    )
    (tmp_path / "tests/test_big_modfix.py").write_text(
        "import pytest\n@pytest.fixture(scope='module')\ndef heavy():\n    return 1\n",
        encoding="utf-8",
    )
    (tmp_path / "tests/test_declared_multi.py").write_text(
        "FAST_PYTHON_CPU_SLOTS = 3\nFAST_PYTHON_WEIGHT = 250.0\ndef test_ok():\n    pass\n",
        encoding="utf-8",
    )
    (tmp_path / "tests/test_declared_shardable.py").write_text(
        "import pytest\nFAST_PYTHON_SHARDABLE = True\n"
        "@pytest.fixture(scope='module')\ndef cheap():\n    return 1\n",
        encoding="utf-8",
    )
    for name in ("test_small_a.py", "test_small_b.py", "test_small_c.py"):
        (tmp_path / "tests" / name).write_text(
            "def test_ok():\n    pass\n", encoding="utf-8"
        )

    nodes = [
        "tests/test_slang_frontend.py::test_slang_reads_the_rtl",
        "tests/test_declared_multi.py::test_ok",
        "tests/test_asic_macro_placement.py::test_a",
        *[f"tests/test_big_plain.py::test_case[{i}]" for i in range(12)],
        *[f"tests/test_big_modfix.py::test_case[{i}]" for i in range(12)],
        *[f"tests/test_declared_shardable.py::test_case[{i}]" for i in range(12)],
        "tests/test_small_a.py::test_ok",
        "tests/test_small_b.py::test_ok",
        "tests/test_small_c.py::test_ok",
    ]
    units = ci_fast_python.plan_work_units(
        nodes, workers=4, root=tmp_path, shard_threshold=8
    )

    # Every node is assigned to exactly one unit.
    assigned = [node for unit in units for node in unit.nodes]
    assert Counter(assigned) == Counter(nodes)

    # Multi-slot files come first and cap slots to workers.
    assert units[0].label == "tests/test_slang_frontend.py"
    assert units[0].slots == 4
    assert units[1].label == "tests/test_declared_multi.py"
    assert units[1].slots == 3
    assert units[2].label == "tests/test_asic_macro_placement.py"
    assert units[2].slots == 2

    # Plain large file and AST-declared shardable module-fixture file are sharded;
    # undeclared module-fixture file remains whole.
    plain_units = [u for u in units if u.files == ("tests/test_big_plain.py",)]
    declared_shard_units = [
        u for u in units if u.files == ("tests/test_declared_shardable.py",)
    ]
    modfix_units = [u for u in units if u.files == ("tests/test_big_modfix.py",)]
    assert len(plain_units) >= 2 and all(u.shard_only for u in plain_units)
    assert len(declared_shard_units) >= 2 and all(
        u.shard_only for u in declared_shard_units
    )
    assert len(modfix_units) == 1 and not modfix_units[0].shard_only

    # Tiny files are batched into one invocation.
    batch_units = [u for u in units if "tests/test_small_a.py" in u.files]
    assert len(batch_units) == 1
    assert set(batch_units[0].files) == {
        "tests/test_small_a.py",
        "tests/test_small_b.py",
        "tests/test_small_c.py",
    }

    # Disabling sharding keeps every file intact.
    unsharded = ci_fast_python.plan_work_units(
        nodes, workers=4, root=tmp_path, shard_threshold=0
    )
    assert not any(u.shard_only for u in unsharded)
    assert Counter(node for u in unsharded for node in u.nodes) == Counter(nodes)

    # When many files already saturate all outer workers, multi-slot files run
    # on 1 slot (INNER_WORKERS=1) and only heavy files above the full-suite
    # threshold are sharded to avoid idle-tail and startup overhead.
    many_nodes = [
        "tests/test_slang_frontend.py::test_slang_reads_the_rtl",
        *[f"tests/test_big_plain.py::test_case[{i}]" for i in range(12)],
        *[f"tests/test_run_formal.py::test_case[{i}]" for i in range(12)],
        *[f"tests/test_extra_{i:02d}.py::test_ok" for i in range(16)],
    ]
    for i in range(16):
        (tmp_path / f"tests/test_extra_{i:02d}.py").write_text(
            "def test_ok():\n    pass\n", encoding="utf-8"
        )
    (tmp_path / "tests/test_run_formal.py").write_text(
        "def test_ok():\n    pass\n", encoding="utf-8"
    )
    saturated = ci_fast_python.plan_work_units(
        many_nodes, workers=4, root=tmp_path, shard_threshold=8
    )
    assert Counter(node for u in saturated for node in u.nodes) == Counter(many_nodes)
    assert all(u.slots == 1 for u in saturated)
    assert len([u for u in saturated if u.files == ("tests/test_big_plain.py",)]) == 1
    assert len([u for u in saturated if u.files == ("tests/test_run_formal.py",)]) >= 2


@pytest.mark.parametrize("workers", [4, 5, 6])
def test_zvvm_shards_bound_selected_elaborations(workers: int) -> None:
    """Balance costly flag vectors, even in an interleaved or filtered selection."""
    path = "tests/test_zvvm.py"
    guard = f"{path}::test_cpu_ooo_zvvm_elaboration_guards"
    # An ordinary round-robin split would assign all guards to even shards.
    mixed = [
        node
        for i in range(32)
        for node in (f"{guard}[flags{i}-True-]", f"{path}::test_other[{i}]")
    ]
    extra = [f"tests/test_extra_{i}.py::test_ok" for i in range(4 * workers)]
    for nodes in (mixed + extra, mixed[::2][:9]):
        units = ci_fast_python.plan_work_units(nodes, workers)
        assert Counter(node for u in units for node in u.nodes) == Counter(nodes)
        shards = [u for u in units if path in u.files]
        assert len(shards) == (8 if extra[0] in nodes else 3)
        for shard in shards:
            assert shard.files == (path,) and shard.shard_only and shard.slots == 1
            assert 1 <= sum(n.startswith(guard) for n in shard.nodes) <= 4

    for threshold in (0, len(mixed) + 1):
        (whole,) = ci_fast_python.plan_work_units(
            mixed, workers, shard_threshold=threshold
        )
        assert not whole.shard_only and whole.nodes == tuple(mixed)
    (serial,) = ci_fast_python.plan_work_units(mixed, 1)
    assert serial.slots == 1 and serial.nodes == tuple(mixed)
    (small,) = ci_fast_python.plan_work_units(mixed[:8], workers)
    assert small.slots == 4 and not small.shard_only


def test_runner_executes_all_nodes_isolates_tmp_and_forwards_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parallel execution preserves markers, env vars, isolation, and special IDs."""
    suite = tmp_path / "suite"
    suite.mkdir()
    records = tmp_path / "env_log.jsonl"
    (suite / "test_alpha.py").write_text(
        "import fcntl, json, os, pytest\n"
        f"LOG = {str(records)!r}\n"
        "@pytest.mark.parametrize('idx', range(6))\n"
        "def test_sharded(idx: int) -> None:\n"
        "    entry = {\n"
        "        'idx': idx,\n"
        "        'tmp': os.environ['TMPDIR'],\n"
        "        'home': os.environ['HOME'],\n"
        "        'base': os.environ.get('FROST_VEC_PERF_BASE', ''),\n"
        "        'userbase': os.environ['PYTHONUSERBASE'],\n"
        "        'no_submodules': os.environ['FROST_SKIP_SUBMODULE_INIT'],\n"
        "        'cache': os.environ['XDG_CACHE_HOME'],\n"
        "    }\n"
        "    with open(LOG, 'a', encoding='utf-8') as f:\n"
        "        fcntl.flock(f.fileno(), fcntl.LOCK_EX)\n"
        "        f.write(json.dumps(entry) + '\\n')\n"
        "        fcntl.flock(f.fileno(), fcntl.LOCK_UN)\n\n"
        "@pytest.mark.parametrize('code', ['a = [1]\\nb = 2', 'x[0]'])\n"
        "def test_special_ids(code: str) -> None:\n"
        "    assert code\n",
        encoding="utf-8",
    )
    (suite / "test_beta.py").write_text(
        "import pytest\n"
        "def test_ok() -> None:\n"
        "    assert True\n"
        "def test_skipped() -> None:\n"
        "    pytest.skip('expected skip')\n"
        "@pytest.mark.slow\n"
        "def test_excluded_slow() -> None:\n"
        "    raise AssertionError('slow test must be deselected')\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("FROST_VEC_PERF_BASE", "deadbeef1234")
    monkeypatch.setenv("PYTHONUSERBASE", str(tmp_path / "userbase"))
    monkeypatch.setenv("FROST_SKIP_SUBMODULE_INIT", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "ambient_cache"))
    report = tmp_path / "report.json"
    rc = ci_fast_python.main(
        [
            "--workers",
            "3",
            "--shard-threshold",
            "4",
            "--no-batch-small-files",
            "--report-json",
            str(report),
            "--",
            "pytest",
            "--rootdir",
            str(suite),
            str(suite),
            "-m",
            "not slow",
            "-v",
        ]
    )
    assert rc == 0
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["collected"] == 10
    assert data["counts"] == {"passed": 9, "skipped": 1}
    assert data["missing"] == []
    assert data["extra"] == []

    logged = [
        json.loads(line) for line in records.read_text(encoding="utf-8").splitlines()
    ]
    assert sorted(entry["idx"] for entry in logged) == list(range(6))
    assert all(entry["base"] == "deadbeef1234" for entry in logged)
    assert {entry["userbase"] for entry in logged} == {str(tmp_path / "userbase")}
    assert {entry["no_submodules"] for entry in logged} == {"1"}
    assert all(Path(entry["cache"]) == Path(entry["tmp"]) / "cache" for entry in logged)
    # Sharded alpha ran across multiple isolated TMPDIR/HOME directories.
    assert len({entry["tmp"] for entry in logged}) >= 2
    assert len({entry["home"] for entry in logged}) >= 2


def test_runner_propagates_failure_and_detects_worker_crash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Test failures and hard worker exits fail closed with accurate reports."""
    suite = tmp_path / "fail_suite"
    suite.mkdir()
    (suite / "test_fail.py").write_text(
        "def test_pass() -> None:\n"
        "    assert 1 == 1\n"
        "def test_boom() -> None:\n"
        "    assert 1 == 2, 'deliberate mismatch'\n",
        encoding="utf-8",
    )
    fail_report = tmp_path / "fail.json"
    rc = ci_fast_python.main(
        [
            "-j",
            "2",
            "--report-json",
            str(fail_report),
            "--",
            "pytest",
            "--rootdir",
            str(suite),
            str(suite),
        ]
    )
    out = capsys.readouterr().out
    assert rc == 1
    assert "deliberate mismatch" in out
    fail_data = json.loads(fail_report.read_text(encoding="utf-8"))
    assert fail_data["counts"] == {"passed": 1, "failed": 1}
    assert fail_data["missing"] == []

    crash_suite = tmp_path / "crash_suite"
    crash_suite.mkdir()
    (crash_suite / "test_crash.py").write_text(
        "import os\n"
        "def test_ok() -> None:\n"
        "    pass\n"
        "def test_hard_exit() -> None:\n"
        "    os._exit(137)\n",
        encoding="utf-8",
    )
    crash_report = tmp_path / "crash.json"
    crash_rc = ci_fast_python.main(
        [
            "-j",
            "2",
            "--report-json",
            str(crash_report),
            "--",
            "pytest",
            "--rootdir",
            str(crash_suite),
            str(crash_suite),
        ]
    )
    assert crash_rc == 1
    crash_data = json.loads(crash_report.read_text(encoding="utf-8"))
    assert any(node.endswith("::test_hard_exit") for node in crash_data["missing"])


def test_session_finish_does_not_credit_incomplete_tests(tmp_path: Path) -> None:
    """A session that stops after setup has no passing verdict for that node."""
    path = tmp_path / "outcomes.jsonl"
    recorder = ci_fast_python._FastPythonResultRecorder(path)
    recorder.pytest_runtest_logreport(
        SimpleNamespace(
            nodeid="test_example.py::test_interrupted",
            when="setup",
            failed=False,
            skipped=False,
            duration=0.1,
        )
    )
    recorder.pytest_sessionfinish(None)
    assert json.loads(path.read_text()) == {
        "nodeid": "test_example.py::test_interrupted",
        "outcome": "error",
        "seconds": 0.1,
    }


def test_runner_rejects_duplicate_completions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two reported passes for the same collected test cannot satisfy parity."""
    test = tmp_path / "test_duplicate.py"
    test.write_text("def test_ok():\n    pass\n")
    nodeid = f"{test.name}::test_ok"

    def double_report(
        _index: int, unit: ci_fast_python.WorkUnit, *_: Any
    ) -> dict[str, Any]:
        return {
            "label": unit.label,
            "files": list(unit.files),
            "slots": unit.slots,
            "expected_nodes": 1,
            "returncode": 0,
            "seconds": 0.0,
            "records": [{"nodeid": nodeid, "outcome": "passed", "seconds": 0.0}] * 2,
            "parse_errors": [],
        }

    monkeypatch.setattr(ci_fast_python, "_run_unit", double_report)
    report = tmp_path / "report.json"
    rc = ci_fast_python.run_fast_python_parallel(
        1, [test.name], report_json=str(report), cwd=tmp_path
    )
    assert rc == 1
    data = json.loads(report.read_text())
    assert data["missing"] == []
    assert data["extra"] == [nodeid]


def test_runner_returns_exit_5_when_no_tests_collected(tmp_path: Path) -> None:
    """An empty pytest selection returns exit code 5 just like pytest."""
    suite = tmp_path / "empty_suite"
    suite.mkdir()
    (suite / "test_one.py").write_text("def test_alpha() -> None:\n    pass\n")
    rc = ci_fast_python.main(
        [
            "--workers",
            "2",
            "--",
            "pytest",
            "--rootdir",
            str(suite),
            str(suite),
            "-k",
            "does_not_match_anything",
        ]
    )
    assert rc == 5


def test_ci_workflow_fast_python_step_wires_parallel_runner() -> None:
    """Fast Python Tests runs ci_fast_python.py with non-root UID and full markers."""
    job = workflow_jobs()["test-python"]
    (step,) = (
        s
        for s in job["steps"]
        if s.get("name") == "Run fast Python tests as the host user"
    )
    run = " ".join(step["run"].replace("\\\n", " ").split())
    assert '--user "$(id -u):$(id -g)"' in run
    assert "--env FROST_SKIP_SUBMODULE_INIT=1" in run
    assert "--env FROST_VEC_PERF_BASE" in run
    assert "python3 tests/ci_fast_python.py --workers 4 --" in run
    assert (
        'pytest tests fpga/ooc/tests -m "not cocotb and not synthesis and not formal and not slow" -v'
        in run
    )


def test_compiled_keyword_matcher_matches_pytest_expression_on_all_ci_filters() -> None:
    """Fast keyword matcher agrees 100% with pytest Expression across all CI shards."""
    node_texts = [entry[3] for entry in ci_sim_plan._default_param_entries()]
    filters: set[str] = set()
    for coverage_only in (False, True):
        for row in job_matrix(coverage_only=coverage_only)["include"]:
            filters.add(ci_sim_plan.shard_filter(row["shard"], row["mem_config"]))
    assert len(filters) >= 20
    for expr in sorted(filters):
        fast = ci_sim_plan.compile_keyword_matcher(expr)
        ref = Expression.compile(expr)
        for text in node_texts:
            expected = ref.evaluate(
                lambda k, /, _t=text, **kw: not kw and k.casefold() in _t
            )
            assert fast(text) is expected, (expr, text)

    # Edge cases: empty expression, kwargs fallback, and malformed syntax error.
    assert ci_sim_plan.compile_keyword_matcher("")("anything") is False
    assert ci_sim_plan.compile_keyword_matcher("alpha(flag=True)")("alpha") is False
    with pytest.raises(SyntaxError):
        ci_sim_plan.compile_keyword_matcher("(unclosed")
    for malformed in ("a\nor\nb", "a\ror b", "a\vor b"):
        with pytest.raises(SyntaxError):
            Expression.compile(malformed)
        with pytest.raises(SyntaxError):
            ci_sim_plan.compile_keyword_matcher(malformed)


def test_workflow_cache_returns_isolated_copies() -> None:
    """Mutating the dict returned by ci_matrix.workflow() never pollutes the cache."""
    first = workflow()
    first["jobs"]["test-python"]["name"] = "mutated"
    second = workflow()
    assert second["jobs"]["test-python"]["name"] == "Fast Python Tests"


def test_workflow_cache_rereads_a_same_size_edit(tmp_path: Path) -> None:
    """A workflow can change even when a copy preserves its modification time."""
    path = tmp_path / "ci.yml"
    path.write_text("jobs: {old: {}}\n")
    original = path.stat()
    assert workflow_jobs(path) == {"old": {}}

    path.write_text("jobs: {new: {}}\n")
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert workflow_jobs(path) == {"new": {}}
