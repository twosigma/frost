# Copyright (c) 2026 John Goodacre.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Keep the RVY directed lanes equal to the suite's manifest and references.

The RVY CI jobs' lanes and time limits (test-rvy on the purecap build and
test-rvy-hybrid on the Zyhybrid build) are checked here as well.
"""

import importlib.util
import json
import lzma
import sys
from math import ceil
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from test_run_cocotb import (
    RVY_DIRECTED_PROGRAMS,
    RVY_DIRECTED_TAG_ARGS,
    RVY_DIRECTED_TAG_CACHES,
    RVY_DIRECTED_TAG_LANES,
    RVY_DIRECTED_VECTOR_ENV,
    TEST_REGISTRY,
    rvy_directed_lane,
    rvy_directed_ruled_console,
    rvy_directed_vector_args,
)

ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / "sw/apps/rvy_directed"


def ruled_sources() -> set[str]:
    """Return the sources the manifest marks RULED."""
    ruled = set()
    for line in (SUITE / "tests/MANIFEST").read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if fields and not fields[0].startswith("#") and fields[2:] == ["RULED"]:
            ruled.add(fields[0])
    return ruled


def manifest() -> dict[str, list[str]]:
    """Return the sources of tests/MANIFEST by build profile, in file order."""
    by_profile: dict[str, list[str]] = {}
    for line in (SUITE / "tests/MANIFEST").read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        assert len(fields) in (2, 3), line
        assert fields[2:] in ([], ["RULED"]), line
        for profile in fields[1].split(","):
            by_profile.setdefault(profile, []).append(fields[0])
    return by_profile


def compare_console() -> ModuleType:
    """Load sw/apps/rvy_directed/compare_console.py."""
    spec = importlib.util.spec_from_file_location(
        "rvy_directed_compare_console", SUITE / "compare_console.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_manifest_program_of_a_built_profile_has_a_lane() -> None:
    """The lanes are the manifest's programs, every profile included."""
    listed = manifest()
    assert set(listed) == set(RVY_DIRECTED_PROGRAMS)
    for profile, sources in RVY_DIRECTED_PROGRAMS.items():
        assert sorted(sources) == sorted(listed[profile]), profile
        assert len(set(sources)) == len(sources), profile


def test_lanes_name_their_program_and_stay_out_of_pytest() -> None:
    """Each lane builds its own source and profile and is run by name only."""
    lanes = set()
    for profile, sources in RVY_DIRECTED_PROGRAMS.items():
        for source in sources:
            lane = rvy_directed_lane(profile, source)
            assert lane not in lanes
            lanes.add(lane)
            config = TEST_REGISTRY[lane]
            assert config.app_name == "rvy_directed"
            assert config.hdl_toplevel_module == "frost"
            assert config.python_test_module == "cocotb_tests.test_real_program"
            # CI has no RVY compiler.
            assert not config.include_in_pytest
            # The build setting is the caller's, as for every other lane; the
            # tag round-trip lanes add only their cache sizes and the sparse DDR
            # model, and the vector lanes the vector unit and its VLEN.
            tag_lane = (
                RVY_DIRECTED_TAG_LANES.get(source) if profile == "purecap" else None
            )
            assert config.verilator_extra_args == (
                rvy_directed_vector_args(source)
                if tag_lane is None
                else RVY_DIRECTED_TAG_ARGS
            )
            ruled_console = rvy_directed_ruled_console(source)
            assert dict(config.extra_env) == {
                "RVY_DIRECTED_TEST": source,
                "RVY_DIRECTED_PROFILE": profile,
                **({} if tag_lane is None else dict(tag_lane.extra_env)),
                **(
                    dict(RVY_DIRECTED_VECTOR_ENV)
                    if rvy_directed_vector_args(source)
                    else {}
                ),
                **(
                    {}
                    if ruled_console is None
                    else {"FROST_EXPECTED_CONSOLE": ruled_console}
                ),
                **(
                    {"FROST_CAP_DEVICE_WATCH": "1"}
                    if Path(source).stem == "devcap"
                    else {}
                ),
            }
            assert config.rerun_after_reset == (
                True if tag_lane is None else tag_lane.rerun_after_reset
            )
            assert (SUITE / source).is_file(), source
    registered = {name for name in TEST_REGISTRY if name.startswith("rvy_directed_")}
    assert registered == lanes


def test_vector_lanes_build_the_vector_length_of_their_program() -> None:
    """A vector lane's design has the VLEN its program is written for."""
    lengths = set()
    for source in {s for sources in RVY_DIRECTED_PROGRAMS.values() for s in sources}:
        args = rvy_directed_vector_args(source)
        text = (SUITE / source).read_text(encoding="utf-8")
        if not source.startswith("tests/vector/"):
            assert args == (), source
            assert "vec.inc" not in text, source
            continue
        defined = [
            line.split()[2]
            for line in text.splitlines()
            if line.startswith("#define VEC_VLEN ")
        ]
        vlen = defined[0] if defined else "256"
        assert args == ("-GVECTOR=1", f"-GVLEN={vlen}", "-GVECTOR_ADVERTISE=1"), source
        lengths.add(vlen)
    assert lengths == {"128", "256"}


def assembler_defaults(source: Path) -> dict[str, int]:
    """Return the default of each `.ifndef NAME / .set NAME, value` symbol."""
    defaults: dict[str, int] = {}
    lines = source.read_text(encoding="utf-8").splitlines()
    for line, following in zip(lines, lines[1:]):
        fields = line.split()
        if fields[:1] == [".ifndef"] and following.split()[:1] == [".set"]:
            name, _, value = following.split(None, 1)[1].partition(",")
            assert name.strip() == fields[1], line
            defaults[fields[1]] = int(value.strip(), 0)
    return defaults


def test_tag_round_trip_regions_exceed_twice_the_lane_caches() -> None:
    """The tag lanes' programs flush at least twice their L1D plus L2."""
    sizes = dict(argument[2:].split("=") for argument in RVY_DIRECTED_TAG_CACHES)
    caches = int(sizes["L1_CACHE_BYTES"]) + int(sizes["L2_CACHE_BYTES"])
    assert set(RVY_DIRECTED_TAG_LANES) <= set(RVY_DIRECTED_PROGRAMS["purecap"])
    tagrt = assembler_defaults(SUITE / "tests/purecap/tagrt.S")
    assert tagrt["TR_DENSE_BYTES"] >= 2 * caches
    assert tagrt["TR_FLUSH_BYTES"] >= 2 * caches
    soak = assembler_defaults(SUITE / "tests/purecap/tagsoak.S")
    assert soak["TS_FLUSH_BYTES"] >= 2 * caches
    assert soak["TS_CHUNKS"] * soak["TS_CHUNK_BYTES"] >= 2 * caches
    # Every chunk's tag lines in one set of the controller's tag-line cache
    # (512 sets of one tag line per 8 KiB of memory).
    assert soak["TS_CHUNK_STRIDE"] % (512 * 8192) == 0


def test_tag_round_trip_minima_name_watch_events() -> None:
    """The minima a tag lane asks for are counts the watch keeps."""
    sys.path.insert(0, str(ROOT / "verif"))
    try:
        from cocotb_tests.cache import tag_controller_watch as watch
    finally:
        sys.path.remove(str(ROOT / "verif"))
    for config in RVY_DIRECTED_TAG_LANES.values():
        env = dict(config.extra_env)
        assert env["FROST_TAG_CONTROLLER_WATCH"] == "1"
        assert set(watch._minima(env["FROST_TAG_CONTROLLER_MIN"])) <= {
            *watch.EVENTS,
            watch.HELD_ANY,
            *watch.HELD,
        }
        assert set(watch._minima(env["FROST_TAG_EXTERNAL_MIN"])) <= {
            "tagged_writes",
            "tagged_reads",
        }


def test_every_lane_has_a_reference_console() -> None:
    """A reference console exists for each lane and ends in a verdict."""
    for profile, sources in RVY_DIRECTED_PROGRAMS.items():
        for source in sources:
            console = SUITE / "expected" / profile / f"{Path(source).stem}.console"
            lines = console.read_text(encoding="utf-8").splitlines()
            assert lines[-1] in ("<<PASS>>", "<<FAIL>>"), console


def test_rulings_are_files_of_ruled_programs() -> None:
    """Each RULED program states its ruling; nothing else has one.

    A ruled console is FROST's console under the ruling: it differs from the
    reference model's, ends in a verdict, and its lanes compare against it.
    """
    ruled = {Path(source).stem for source in ruled_sources()}
    stated = {path.stem for path in (SUITE / "expected/ruled").glob("*.txt")}
    assert stated == ruled
    consoles = {path.stem for path in (SUITE / "expected/ruled").glob("*.console")}
    assert consoles <= ruled
    assert "capatomic_lowram" in consoles
    for profile, sources in manifest().items():
        for source in sources:
            program = Path(source).stem
            if program not in consoles:
                continue
            console = SUITE / "expected/ruled" / f"{program}.console"
            lines = console.read_text(encoding="utf-8").splitlines()
            reference = SUITE / "expected" / profile / f"{program}.console"
            assert lines[-1] in ("<<PASS>>", "<<FAIL>>"), console
            assert lines[0] == reference.read_text(encoding="utf-8").splitlines()[0]
            assert lines != reference.read_text(encoding="utf-8").splitlines()
            if profile in RVY_DIRECTED_PROGRAMS:
                config = TEST_REGISTRY[rvy_directed_lane(profile, source)]
                assert dict(config.extra_env)["FROST_EXPECTED_CONSOLE"] == str(
                    console.relative_to(ROOT)
                )


def test_makefile_takes_the_lane_variables() -> None:
    """The lane's environment names reach the build."""
    makefile = (SUITE / "Makefile").read_text(encoding="utf-8")
    assert "TEST := $(RVY_DIRECTED_TEST)" in makefile
    assert "PROFILE := $(RVY_DIRECTED_PROFILE)" in makefile


LOG = """\
     0.00ns INFO     test    Expected behavior: success_marker=<<PASS>>
demo: a program
  PASS: first
  PASS: second
<<PASS>> 70380.00ns INFO     test    Run 1 PASSED: Program printed success marker
 70380.00ns INFO     test    Run 1 completed after 23441 cycles
demo: a program
  PASS: first
  PASS: second
<<PASS>>140757.00ns INFO     test    Run 2 PASSED: Program printed success marker
"""
EXPECTED = "demo: a program\n  PASS: first\n  PASS: second\n<<PASS>>\n"


@pytest.mark.parametrize("compressed", [False, True])
def test_compare_console_accepts_equal_runs(tmp_path: Path, compressed: bool) -> None:
    """Both runs of a log equal the reference, plain or compressed."""
    expected = tmp_path / "demo.console"
    expected.write_text(EXPECTED, encoding="utf-8")
    log = tmp_path / ("lane.log.xz" if compressed else "lane.log")
    data = LOG.encode()
    log.write_bytes(lzma.compress(data) if compressed else data)
    assert compare_console().main([str(expected), str(log)]) == 0


@pytest.mark.parametrize(
    ("original", "changed", "status"),
    [
        # A check that passes in the reference fails.
        ("  PASS: second\n<<PASS>>140757", "  FAIL: second\n<<FAIL>>140757", 1),
        # A check is missing although the verdict is a pass.
        (
            "  PASS: first\n  PASS: second\n<<PASS>>140757",
            "  PASS: second\n<<PASS>>140757",
            1,
        ),
        # The second run never reaches a verdict.
        ("<<PASS>>140757.00ns", "140757.00ns", 1),
        # The log holds no run at all.
        ("demo: a program", "another program", 2),
    ],
)
def test_compare_console_rejects_a_different_run(
    tmp_path: Path, original: str, changed: str, status: int
) -> None:
    """A run that differs from the reference, or no run, is not a pass."""
    expected = tmp_path / "demo.console"
    expected.write_text(EXPECTED, encoding="utf-8")
    assert original in LOG
    log = tmp_path / "lane.log"
    log.write_text(LOG.replace(original, changed), encoding="utf-8")
    assert compare_console().main([str(expected), str(log)]) == status


WORKFLOW = ROOT / ".github/workflows/ci.yml"
# Each RVY build job: its budget fixture and the Verilator defines of its
# build (tests/test_run_cocotb.py, rvy_design_profile).
RVY_CI_JOBS = {
    "test-rvy": (ROOT / "tests/fixtures/ci_rvy_budgets.json", "+define+FROST_RVY=1"),
    "test-rvy-hybrid": (
        ROOT / "tests/fixtures/ci_rvy_hybrid_budgets.json",
        "+define+FROST_RVY=1 +define+FROST_RVY_HYBRID=1",
    ),
}


def rvy_ci_shards(job: str) -> list[dict[str, Any]]:
    """Return the shards of one of the workflow's RVY build jobs."""
    import yaml  # type: ignore[import-untyped]

    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    test = jobs[job]
    assert test["env"]["FROST_VERILATOR_EXTRA_ARGS"] == RVY_CI_JOBS[job][1]
    return list(test["strategy"]["matrix"]["shard"])


@pytest.mark.parametrize("job", sorted(RVY_CI_JOBS))
def test_rvy_ci_job_runs_registered_benches_on_the_rvy_build(job: str) -> None:
    """Each RVY job lints once and runs registered unit benches once each."""
    shards = rvy_ci_shards(job)
    lanes = [lane for shard in shards for lane in shard["tests"].split()]
    assert len(lanes) == len(set(lanes)), "a lane is in two shards"
    assert set(lanes) <= set(TEST_REGISTRY), set(lanes) - set(TEST_REGISTRY)
    # Unit benches only: no lane builds a program.
    assert all(TEST_REGISTRY[lane].app_name is None for lane in lanes)
    assert [shard["lint"] for shard in shards].count(True) == 1


def test_rvy_ci_lint_steps_build_their_profile() -> None:
    """Each RVY job's lint step defines exactly its build's macros."""
    import yaml

    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    for job, (_, defines) in RVY_CI_JOBS.items():
        steps = jobs[job]["steps"]
        lint = [step for step in steps if step.get("if") == "${{ matrix.shard.lint }}"]
        assert len(lint) == 1, job
        script = lint[0]["run"]
        for define in defines.split():
            assert define in script, (job, define)
        assert ("FROST_RVY_HYBRID" in script) == ("FROST_RVY_HYBRID" in defines), job


@pytest.mark.parametrize("job", sorted(RVY_CI_JOBS))
def test_rvy_ci_shards_fit_their_limits(job: str) -> None:
    """Measured steps, with their allowance and setup, stay below 80% of the limit."""
    budgets = json.loads(RVY_CI_JOBS[job][0].read_text(encoding="utf-8"))
    measured = budgets["measured_seconds"]
    multiplier = budgets["allowance_multiplier"]
    overhead = budgets["job_overhead_seconds"]
    assert multiplier >= 2.2 and type(overhead) is int and overhead > 0
    assert all(type(seconds) is int and seconds > 0 for seconds in measured.values())
    steps = []
    for shard in rvy_ci_shards(job):
        names = (["lint"] if shard["lint"] else []) + shard["tests"].split()
        steps.extend(names)
        planned = overhead + sum(ceil(multiplier * measured[name]) for name in names)
        limit = shard["timeout_minutes"] * 60
        assert planned < limit * 80 // 100, (shard["name"], planned, limit)
    assert set(measured) == set(steps), f"update {RVY_CI_JOBS[job][0].name}"


def test_rvy_llvm_skipped_build_count_is_pinned() -> None:
    """Pin the tests skipped in CI while FROST_RVY_LLVM is absent from the image."""
    import ast

    source = (ROOT / "tests/test_fpga_rvy_build.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    programs: list[str] | None = None
    skip_reasons: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "PURECAP_PROGRAMS":
                    programs = [
                        sub.value
                        for sub in ast.walk(node.value)
                        if isinstance(sub, ast.Constant) and isinstance(sub.value, str)
                    ]
        elif (
            isinstance(node, ast.FunctionDef)
            and node.name == "test_purecap_programs_compile"
        ):
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call):
                    for kw in dec.keywords:
                        if kw.arg == "reason":
                            skip_reasons.append(ast.literal_eval(kw.value))
    assert programs is not None
    assert len(programs) == 25, f"PURECAP_PROGRAMS grew to {len(programs)}"
    assert skip_reasons == ["FROST_RVY_LLVM is not set"]
    assert sum(len(sources) for sources in RVY_DIRECTED_PROGRAMS.values()) == 147
