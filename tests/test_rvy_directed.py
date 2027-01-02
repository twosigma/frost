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

The lanes and time limits for both RVY configurations are checked here too.
"""

from collections.abc import Iterator
import importlib.util
import json
import lzma
import os
import re
import shutil
import sys
from pathlib import Path
from math import ceil
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest

from test_run_cocotb import (
    RVY_DIRECTED_HARDWARE_PROFILE,
    RVY_DIRECTED_PROGRAMS,
    RVY_DIRECTED_RULED_CONSOLES,
    RVY_DIRECTED_TAG_ARGS,
    RVY_DIRECTED_TAG_CACHES,
    RVY_DIRECTED_TAG_LANES,
    RVY_DIRECTED_VECTOR_ENV,
    TEST_REGISTRY,
    CocotbRunConfig,
    CocotbRunner,
    check_rvy_directed_profile,
    rvy_directed_design_profile,
    rvy_directed_expected_console,
    rvy_directed_lane,
    rvy_directed_ruled_console,
    rvy_directed_vector_args,
)

ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / "sw/apps/rvy_directed"
REFERENCES_PATH = SUITE / "expected/references.json"


@pytest.fixture(autouse=True)
def _restore_env() -> Iterator[None]:
    """Keep CocotbRunner.for_test() environment edits inside each test."""
    with patch.dict(os.environ):
        yield


def _load_validate_references() -> ModuleType:
    """Load sw/apps/rvy_directed/validate_references.py."""
    spec = importlib.util.spec_from_file_location(
        "rvy_directed_validate_references", SUITE / "validate_references.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_VR = _load_validate_references()
parse_manifest = _VR.parse_manifest
console_summary = _VR.console_summary
expected_vlen = _VR.expected_vlen
validate_reference_records = _VR.validate_all


def ruled_sources(suite: Path = SUITE) -> set[str]:
    """Return the sources the manifest marks RULED."""
    return set(parse_manifest(suite)[1])


def manifest(suite: Path = SUITE) -> dict[str, list[str]]:
    """Return the sources of tests/MANIFEST by build profile, in file order."""
    return parse_manifest(suite)[0]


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


def test_every_directed_source_runs_on_hybrid() -> None:
    """Keep every directed source runnable on the default hardware."""
    programs = RVY_DIRECTED_PROGRAMS
    assert set(programs) == {"hybridcap", "hybrid", "rvy0"}
    assert set(programs["rvy0"]) <= set(programs["hybrid"])
    assert len(set(programs["hybridcap"]) | set(programs["hybrid"])) == 98
    assert len(programs["hybridcap"]) == 52
    assert len(programs["rvy0"]) == 4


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
            # Each directed program runs by name with its matching profile.
            assert not config.include_in_pytest
            tag_lane = RVY_DIRECTED_TAG_LANES.get(source)
            assert config.verilator_extra_args == (
                rvy_directed_vector_args(source)
                if tag_lane is None
                else RVY_DIRECTED_TAG_ARGS
            )
            expected_console = rvy_directed_expected_console(profile, source)
            assert dict(config.extra_env) == {
                "RVY_DIRECTED_TEST": source,
                "RVY_DIRECTED_PROFILE": profile,
                "FROST_EXPECTED_CONSOLE": expected_console,
                **({} if tag_lane is None else dict(tag_lane.extra_env)),
                **(
                    dict(RVY_DIRECTED_VECTOR_ENV)
                    if rvy_directed_vector_args(source)
                    else {}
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
        vlen = str(expected_vlen(SUITE, source))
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
    assert set(RVY_DIRECTED_TAG_LANES) <= set(RVY_DIRECTED_PROGRAMS["hybridcap"])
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
    """A reference console exists for each lane with banner, checks and verdict."""
    for profile, sources in RVY_DIRECTED_PROGRAMS.items():
        for source in sources:
            rel = f"expected/{profile}/{Path(source).stem}.console"
            console_summary(SUITE / rel, rel)


def test_rulings_are_files_of_ruled_programs() -> None:
    """Each RULED program states its ruling; declared consoles exist and match."""
    by_profile, ruled_profiles, ruled_consoles = parse_manifest()
    ruled = {Path(source).stem for source in ruled_profiles}
    stated = {path.stem for path in (SUITE / "expected/ruled").glob("*.txt")}
    assert stated == ruled
    expected_console_stems = {Path(source).stem for source in ruled_consoles}
    actual_console_stems = {
        path.stem for path in (SUITE / "expected/ruled").glob("*.console")
    }
    assert actual_console_stems == expected_console_stems
    assert "capatomic_lowram" in actual_console_stems
    assert "h_vec_seg" in actual_console_stems
    for profile, sources in by_profile.items():
        for source in sources:
            program = Path(source).stem
            if profile not in ruled_consoles.get(source, set()):
                assert rvy_directed_ruled_console(source, profile) is None
                continue
            assert rvy_directed_ruled_console(source, profile) == (
                f"sw/apps/rvy_directed/expected/ruled/{program}.console"
            )
            console = SUITE / "expected/ruled" / f"{program}.console"
            lines = console.read_text(encoding="utf-8").splitlines()
            reference = (
                (SUITE / "expected" / profile / f"{program}.console")
                .read_text(encoding="utf-8")
                .splitlines()
            )
            assert len(lines) >= 3
            assert lines[-1] in ("<<PASS>>", "<<FAIL>>"), console
            assert lines[0] == reference[0]
            assert lines != reference
            if profile in RVY_DIRECTED_PROGRAMS:
                config = TEST_REGISTRY[rvy_directed_lane(profile, source)]
                assert dict(config.extra_env)["FROST_EXPECTED_CONSOLE"] == str(
                    console.relative_to(ROOT)
                )


def test_ruled_consoles_constant_matches_manifest(tmp_path: Path) -> None:
    """RVY_DIRECTED_RULED_CONSOLES equals MANIFEST in both directions."""
    declared = {
        source: frozenset(profiles)
        for source, profiles in parse_manifest(SUITE)[2].items()
    }
    assert RVY_DIRECTED_RULED_CONSOLES == declared

    # Planted addition, removal, and profile change in a copy are detected.
    for tag, mutator in (
        (
            "add",
            lambda text: text.replace(
                "tests/purecap/asr.S                  hybridcap",
                "tests/purecap/asr.S                  hybridcap  RULED  CONSOLE",
                1,
            ),
        ),
        (
            "remove",
            lambda text: text.replace(
                "tests/purecap/devcap.S               hybridcap  RULED  CONSOLE",
                "tests/purecap/devcap.S               hybridcap",
                1,
            ),
        ),
        (
            "profile",
            lambda text: text.replace(
                "CONSOLE=rvy0,hybrid",
                "CONSOLE=rvy0",
                1,
            ),
        ),
    ):
        copy_suite = _copy_suite(tmp_path / tag)
        manifest_path = copy_suite / "tests/MANIFEST"
        updated = mutator(manifest_path.read_text(encoding="utf-8"))
        assert updated != manifest_path.read_text(encoding="utf-8")
        manifest_path.write_text(updated, encoding="utf-8")
        mutated = {
            source: frozenset(profiles)
            for source, profiles in parse_manifest(copy_suite)[2].items()
        }
        assert RVY_DIRECTED_RULED_CONSOLES != mutated


def test_reference_records_validate() -> None:
    """expected/references.json binds inputs, configuration, counts and outputs."""
    validate_reference_records(SUITE)


def _copy_suite(tmp_path: Path) -> Path:
    dest = tmp_path / "rvy_directed"
    shutil.copytree(SUITE, dest)
    return dest


def test_reference_records_reject_truncated_swapped_missing_and_stale(
    tmp_path: Path,
) -> None:
    """Reject a one-line console, swapped hybridcap record, missing override, stale input."""
    suite = _copy_suite(tmp_path)
    (suite / "expected/hybridcap/capmem.console").write_text(
        "<<PASS>>\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="capmem.console: expected at least 3 lines"):
        validate_reference_records(suite)

    suite = _copy_suite(tmp_path / "swap")
    records = json.loads(
        (suite / "expected/references.json").read_text(encoding="utf-8")
    )
    records["entries"]["hybridcap:tests/purecap/devcap.S"] = records["entries"][
        "hybridcap:tests/purecap/capmem.S"
    ]
    (suite / "expected/references.json").write_text(
        json.dumps(records, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="profile/source record mismatch"):
        validate_reference_records(suite)

    suite = _copy_suite(tmp_path / "missing_ruled")
    (suite / "expected/ruled/h_vec_seg.console").unlink()
    assert (
        rvy_directed_expected_console("hybrid", "tests/vector/h_vec_seg.S")
        == "sw/apps/rvy_directed/expected/ruled/h_vec_seg.console"
    )
    with pytest.raises(
        ValueError,
        match="missing required ruled console expected/ruled/h_vec_seg.console",
    ):
        validate_reference_records(suite)

    suite = _copy_suite(tmp_path / "stale_source")
    src = suite / "tests/purecap/capmem.S"
    src.write_text(src.read_text(encoding="utf-8") + "\n// stale\n", encoding="utf-8")
    with pytest.raises(ValueError, match="stale source_sha256"):
        validate_reference_records(suite)

    suite = _copy_suite(tmp_path / "stale_linker")
    ld = suite / "link_rvy_directed.ld"
    ld.write_text(
        ld.read_text(encoding="utf-8") + "\n/* changed */\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="stale linker_script_sha256"):
        validate_reference_records(suite)

    suite = _copy_suite(tmp_path / "stale_flags")
    mk = suite / "Makefile"
    mk.write_text(
        mk.read_text(encoding="utf-8").replace("ABI  := l64pc128", "ABI  := lp64", 1),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="stale makefile_sha256"):
        validate_reference_records(suite)


def test_runner_validates_reference_and_drops_it_for_custom_flags(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Runner rejects mismatched/stale records and drops reference on custom flags."""
    # A reference from the wrong profile is refused.
    with pytest.raises(ValueError, match="does not match"):
        _VR.validate_record(
            SUITE,
            "hybridcap",
            "tests/purecap/capmem.S",
            expected_hw_profile="hybrid",
            expected_console_path="sw/apps/rvy_directed/expected/hybrid/capmem.console",
        )
    assert (
        compare_console().main(
            [
                "--profile",
                "hybrid",
                str(SUITE / "expected/hybridcap/capmem.console"),
                str(SUITE / "expected/hybridcap/capmem.console"),
            ]
        )
        == 2
    )

    # Valid purecap lane sets FROST_EXPECTED_CONSOLE after offline validation.
    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
    monkeypatch.delenv("RVY_DIRECTED_ASFLAGS", raising=False)
    monkeypatch.delenv("EXTRA_CFLAGS", raising=False)
    runner = CocotbRunner.for_test("rvy_directed_hybridcap_tagsoak")
    env = runner.setup_environment()
    assert (
        env["FROST_EXPECTED_CONSOLE"]
        == "sw/apps/rvy_directed/expected/hybridcap/tagsoak.console"
    )

    # Custom RVY_DIRECTED_ASFLAGS or EXTRA_CFLAGS drops FROST_EXPECTED_CONSOLE once.
    for var, val in (
        ("RVY_DIRECTED_ASFLAGS", "-Wa,-defsym,TS_ITERS=1"),
        ("EXTRA_CFLAGS", "-DTS_ITERS=1"),
    ):
        monkeypatch.setenv(var, val)
        env = runner.setup_environment()
        notices = [
            line
            for line in capsys.readouterr().out.splitlines()
            if line.startswith("rvy_directed:")
        ]
        assert "FROST_EXPECTED_CONSOLE" not in env
        assert len(notices) == 1
        assert "without FROST_EXPECTED_CONSOLE" in notices[0]
        monkeypatch.delenv(var, raising=False)

    # Stale linker script stops the live runner before compiling.
    fake_repo = tmp_path / "repo"
    suite_copy = fake_repo / "sw/apps/rvy_directed"
    shutil.copytree(SUITE, suite_copy)
    ld = suite_copy / "link_rvy_directed.ld"
    ld.write_text(
        ld.read_text(encoding="utf-8") + "\n/* changed */\n", encoding="utf-8"
    )
    runner.repository_root_directory = fake_repo
    with pytest.raises(ValueError, match="stale linker_script_sha256"):
        runner._check_rvy_directed_build()

    # Altered build_flags record is rejected even when Makefile is untouched.
    suite_flags = _copy_suite(tmp_path / "altered_flags")
    recs = json.loads(
        (suite_flags / "expected/references.json").read_text(encoding="utf-8")
    )
    recs["entries"]["hybridcap:tests/purecap/capmem.S"]["build_flags"]["abi"] = "lp64"
    (suite_flags / "expected/references.json").write_text(
        json.dumps(recs, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="stale build_flags"):
        _VR.validate_record(suite_flags, "hybridcap", "tests/purecap/capmem.S")

    # A missing ruled console still fails on both custom-flag paths.
    ruled_repo = tmp_path / "ruled_repo"
    ruled_suite = ruled_repo / "sw/apps/rvy_directed"
    shutil.copytree(SUITE, ruled_suite)
    (ruled_suite / "expected/ruled/h_vec_seg.console").unlink()
    ruled_runner = CocotbRunner.for_test("rvy_directed_hybrid_h_vec_seg")
    ruled_runner.repository_root_directory = ruled_repo
    monkeypatch.setenv(
        "FROST_VERILATOR_EXTRA_ARGS",
        "+define+FROST_RVY=1 +define+FROST_RVY_HYBRID=1 -GVECTOR=1 -GVLEN=256 -GVECTOR_ADVERTISE=1",
    )
    for var, val in (
        ("RVY_DIRECTED_ASFLAGS", "-Wa,-defsym,X=1"),
        ("EXTRA_CFLAGS", "-DX=1"),
    ):
        monkeypatch.setenv(var, val)
        with pytest.raises(
            ValueError,
            match="missing required ruled console sw/apps/rvy_directed/expected/ruled/h_vec_seg.console",
        ):
            ruled_runner.setup_environment()
        monkeypatch.delenv(var, raising=False)


def test_registry_loads_with_only_software_registry_in_sw(tmp_path: Path) -> None:
    """Loading test_run_cocotb needs only sw/apps/software_registry.py under sw/."""
    import subprocess

    fake = tmp_path / "repo"
    fake.mkdir()
    for entry in ROOT.iterdir():
        if entry.name == "sw":
            continue
        if entry.name == "tests":
            shutil.copytree(
                entry,
                fake / "tests",
                ignore=shutil.ignore_patterns("__pycache__", "sim_build*"),
            )
        else:
            (fake / entry.name).symlink_to(entry)
    sw_apps = fake / "sw/apps"
    sw_apps.mkdir(parents=True)
    shutil.copy2(
        ROOT / "sw/apps/software_registry.py", sw_apps / "software_registry.py"
    )
    res = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; sys.path.insert(0, 'tests'); "
                "import test_run_cocotb as rc; "
                "assert 'validate_references' not in sys.modules; "
                "ds = [k for k in rc.TEST_REGISTRY if k.startswith('rvy_directed_')]; "
                "assert len(ds) == 102"
            ),
        ],
        cwd=fake,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr


def test_captured_check_for_failures_ignores_only_accepted_transcript(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expected FAIL lines in capatomic_lowram pass; any FAIL outside still fails."""
    import subprocess

    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
    monkeypatch.delenv("RVY_DIRECTED_ASFLAGS", raising=False)
    monkeypatch.delenv("EXTRA_CFLAGS", raising=False)
    runner = CocotbRunner.for_test("rvy_directed_hybridcap_capatomic_lowram")
    ruled = (SUITE / "expected/ruled/capatomic_lowram.console").read_text(
        encoding="utf-8"
    )
    boot1 = ruled.rstrip("\n") + " 1000.00ns INFO     test    Run 1 PASSED: ok\n"
    boot2 = ruled.rstrip("\n") + " 2000.00ns INFO     test    Run 2 PASSED: ok\n"
    good = subprocess.CompletedProcess([], 0, stdout=boot1 + boot2, stderr="")
    assert runner.check_for_failures(good) is False

    extra_fail = subprocess.CompletedProcess(
        [], 0, stdout=boot1 + boot2 + "  FAIL: unexpected\n", stderr=""
    )
    assert runner.check_for_failures(extra_fail) is True

    bad_boot2 = boot2.replace(
        "PASS: ly in low RAM: value", "FAIL: ly in low RAM: value"
    )
    corrupt = subprocess.CompletedProcess([], 0, stdout=boot1 + bad_boot2, stderr="")
    assert runner.check_for_failures(corrupt) is True

    # Interleaved benign INFO inside a ruled transcript passes; stray markers
    # or extra FAIL lines in between still fail.
    ruled_lines = ruled.splitlines(keepends=True)
    verbose_info = (
        "1500.00ns INFO test test_real_program.py:6293 in run_until_complete "
    )
    for info_line in (
        " 1500.00ns INFO     test    progress\n",
        verbose_info + "progress\n",
    ):
        interleaved_ok = (
            "".join([ruled_lines[0], info_line, *ruled_lines[1:]]).rstrip("\n")
            + " 2000.00ns INFO     test    Run 1 PASSED: ok\n"
        )
        assert (
            runner.check_for_failures(
                subprocess.CompletedProcess(
                    [], 0, stdout=interleaved_ok + boot2, stderr=""
                )
            )
            is False
        )
    for marker in ("<<PASS>>", "<<FAIL>>"):
        interleaved_bad = (
            "".join(
                [
                    ruled_lines[0],
                    f" 1500.00ns INFO     test    saw {marker}\n",
                    *ruled_lines[1:],
                ]
            ).rstrip("\n")
            + " 2000.00ns INFO     test    Run 1 PASSED: ok\n"
        )
        assert (
            runner.check_for_failures(
                subprocess.CompletedProcess(
                    [], 0, stdout=interleaved_bad + boot2, stderr=""
                )
            )
            is True
        )
    for fail_line in (
        "  FAIL: unexpected\n",
        "FAIL\n",
        "1500.00ns INFO     test    FAIL: unexpected\n",
        verbose_info + "FAIL: unexpected\n",
    ):
        interleaved_fail = (
            "".join([ruled_lines[0], fail_line, *ruled_lines[1:]]).rstrip("\n")
            + " 2000.00ns INFO     test    Run 1 PASSED: ok\n"
        )
        assert (
            runner.check_for_failures(
                subprocess.CompletedProcess(
                    [], 0, stdout=interleaved_fail + boot2, stderr=""
                )
            )
            is True
        )

    # Any <<PASS>> or <<FAIL>> outside the accepted transcript fails.
    for marker in ("<<PASS>>", "<<FAIL>>"):
        before = subprocess.CompletedProcess(
            [], 0, stdout=f"{marker}\n" + boot1 + boot2, stderr=""
        )
        inside_sim = subprocess.CompletedProcess(
            [],
            0,
            stdout=boot1 + f" 1500.00ns INFO     test    saw {marker}\n" + boot2,
            stderr="",
        )
        after_line = subprocess.CompletedProcess(
            [], 0, stdout=boot1 + boot2 + f"{marker}\n", stderr=""
        )
        glued_after = subprocess.CompletedProcess(
            [], 0, stdout=boot1 + ruled.rstrip("\n") + marker + "\n", stderr=""
        )
        for case in (before, inside_sim, after_line, glued_after):
            assert runner.check_for_failures(case) is True


@pytest.mark.parametrize(
    ("program_profile", "args", "valid"),
    [
        ("rvy0", (), True),
        ("rvy0", ("+define+FROST_RVY=1",), False),
        ("rvy0", ("+define+FROST_RVY=1", "+define+FROST_RVY_HYBRID=1"), False),
        ("purecap", (), False),
        ("purecap", ("+define+FROST_RVY=1",), False),
        ("purecap", ("+define+FROST_RVY=1", "+define+FROST_RVY_HYBRID=1"), False),
        ("hybrid", (), False),
        ("hybrid", ("+define+FROST_RVY=1",), False),
        ("hybrid", ("+define+FROST_RVY=1", "+define+FROST_RVY_HYBRID=1"), True),
        ("hybridcap", (), False),
        ("hybridcap", ("+define+FROST_RVY=1",), False),
        ("hybridcap", ("+define+FROST_RVY=1", "+define+FROST_RVY_HYBRID=1"), True),
    ],
)
def test_directed_profile_pairing(
    program_profile: str, args: tuple[str, ...], valid: bool
) -> None:
    """Only the three matching (program profile, hardware build) pairs pass."""
    if valid:
        assert (
            check_rvy_directed_profile(program_profile, args)
            == RVY_DIRECTED_HARDWARE_PROFILE[program_profile]
        )
    else:
        with pytest.raises(
            ValueError,
            match="requires hardware build|unknown RVY directed program|needs FROST_RVY_HYBRID",
        ):
            check_rvy_directed_profile(program_profile, args)


def test_runner_rejects_mismatched_directed_profile_before_compile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CocotbRunner rejects rvy0 csr_pmm on hybrid without needing FROST_RVY_LLVM."""
    monkeypatch.setenv(
        "FROST_VERILATOR_EXTRA_ARGS", "+define+FROST_RVY=1 +define+FROST_RVY_HYBRID=1"
    )
    monkeypatch.delenv("FROST_RVY_LLVM", raising=False)
    runner = CocotbRunner.for_test("rvy_directed_rvy0_csr_pmm")
    with pytest.raises(
        ValueError,
        match="RVY directed profile 'rvy0' requires hardware build 'rvy0', got 'hybrid'",
    ):
        runner._compile_app()


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ((), "rvy0"),
        (("-GVECTOR=1", "-GVLEN=256", "--assert"), "rvy0"),
        ("-GVLEN=32'd256 -GBOOT_ADDR=64'h1000", "rvy0"),
        ("--threads 2", "rvy0"),
        (("--threads", "2"), "rvy0"),
        (("--threads", "02"), "rvy0"),
        (
            (
                "--assert",
                "--timing",
                "--no-public-flat-rw",
                "-fico-change-detect",
                "-fno-split",
                "-Wno-UNOPTFLAT",
                "-Wno-MODDUP",
                "-Wno-UNOPTTHREADS",
                "-Wno-fatal",
            ),
            "rvy0",
        ),
        (("+define+FROST_RVY=1", "+define+FROST_RVY_HYBRID=1"), "hybrid"),
        (("-DFROST_RVY=1", "-DFROST_RVY_HYBRID=1"), "hybrid"),
        (("+define+FROST_RVY=1", "-DFROST_RVY_HYBRID=1"), "hybrid"),
        (
            (
                "+define+FROST_RVY=1",
                "+define+FROST_RVY_HYBRID=1",
                "+define+FROST_RVY_EXTERNAL_TAGS=1",
            ),
            "hybrid",
        ),
    ],
)
def test_rvy_directed_design_profile_accepts_repo_spellings(
    args: str | tuple[str, ...], expected: str
) -> None:
    """Directed lanes accept only the repository's own RVY option spellings."""
    assert rvy_directed_design_profile(args, env={"MAKEFLAGS": "-j4"}) == expected


@pytest.mark.parametrize(
    ("args", "bad_token"),
    [
        (("--DFROST_RVY=1", "--DFROST_RVY_HYBRID=1"), "--DFROST_RVY=1"),
        (("-f", "opts.vc"), "-f"),
        (("-fopts.vc",), "-fopts.vc"),
        (("-F", "opts.vc"), "-F"),
        (("-file", "opts.vc"), "-file"),
        (("--file", "opts.vc"), "--file"),
        (("--file=opts.vc",), "--file=opts.vc"),
        (("-I", "inc"), "-I"),
        (("-Iinc",), "-Iinc"),
        (("+incdir+inc",), "+incdir+inc"),
        (("-DFROST_RVY=1", "-UFROST_RVY"), "-UFROST_RVY"),
        (("-U", "FROST_RVY"), "-U"),
        (("--undefine", "FROST_RVY"), "--undefine"),
        (("+define+A=2+FROST_RVY=1",), "+define+A=2+FROST_RVY=1"),
        (
            ("+define+FROST_RVY=1+FROST_RVY_HYBRID=1",),
            "+define+FROST_RVY=1+FROST_RVY_HYBRID=1",
        ),
        (("+define+FROST_RVY",), "+define+FROST_RVY"),
        (("+define+FROST_RVY=0",), "+define+FROST_RVY=0"),
        (("-DFROST_RVY_HYBRID=0",), "-DFROST_RVY_HYBRID=0"),
        (("-DFROST_RVY_PURECAP=1",), "-DFROST_RVY_PURECAP=1"),
        (("-D", "FROST_RVY=1"), "-D"),
        (("--threads",), "--threads"),
        (("--threads", "0"), "--threads"),
        (("--threads", "00"), "--threads"),
        (("--threads", "\u0662"), "--threads"),
        (("--threads", "abc"), "--threads"),
        (("--threads", "-f"), "--threads"),
        (("--threads=2",), "--threads=2"),
        (("--threads=0",), "--threads=0"),
        ("$(FROST_REVIEW_PROFILE)", "FROST_VERILATOR_EXTRA_ARGS"),
        ("`echo -DFROST_RVY=1`", "FROST_VERILATOR_EXTRA_ARGS"),
    ],
)
def test_rvy_directed_design_profile_refuses_unusual_options(
    args: str | tuple[str, ...], bad_token: str
) -> None:
    """Unusual tokens, files, includes, undefines and expansions fail naming them."""
    with pytest.raises(ValueError) as exc_info:
        rvy_directed_design_profile(args)
    msg = str(exc_info.value)
    assert bad_token in msg
    if bad_token == "--threads":
        assert (
            "Accept --threads followed by a positive decimal count written with digits 0 through 9."
            in msg
        )


@pytest.mark.parametrize(
    ("env_var", "value"),
    [
        ("FROST_VERILATOR_EXTRA_ARGS", "$(FROST_REVIEW_PROFILE)"),
        ("FROST_VERILATOR_EXTRA_ARGS", "`echo -DFROST_RVY=1`"),
        ("EXTRA_ARGS", "-DFROST_RVY_HYBRID=1"),
        ("COMPILE_ARGS", "-f hybrid.vc"),
        ("SIM_ARGS", "-UFROST_RVY"),
        ("PLUSARGS", "$(X)"),
        ("COCOTB_PLUSARGS", "`id`"),
        ("BUILD_ARGS", "FROST_RVY=1"),
        ("FROST_CPU_CONFIG", '"hybrid.svh"'),
        ("MAKEFILES", "override.mk"),
        ("MAKEFLAGS", "PROFILE=hybridcap"),
        ("MFLAGS", "PROFILE=hybridcap"),
        ("GNUMAKEFLAGS", "FROST_VERILATOR_EXTRA_ARGS=-DFROST_RVY=1"),
        ("MAKEOVERRIDES", "PROFILE=hybridcap"),
        ("PROFILE", "hybridcap"),
        ("TEST", "tests/csr/csr_pmm.S"),
        ("ARCH", "rv64ymac"),
        ("ABI", "lp64"),
        ("PDEF", "-DRVY_PROFILE_HYBRID"),
        ("ASFLAGS", "-O0"),
        ("CFLAGS", "-O0"),
        ("LDFLAGS", "-Tother.ld"),
        ("MEM_CONFIG", "ddr"),
        ("FROST_PURECAP", "1"),
    ],
)
def test_runner_refuses_make_header_and_profile_indirections(
    monkeypatch: pytest.MonkeyPatch, env_var: str, value: str
) -> None:
    """Refuse indirect build/profile inputs before compiling and name the variable."""
    monkeypatch.delenv("FROST_RVY_LLVM", raising=False)
    monkeypatch.setenv(env_var, value)
    runner = CocotbRunner.for_test("rvy_directed_rvy0_csr_pmm")
    with pytest.raises(ValueError) as exc_info:
        runner._compile_app()
    assert env_var in str(exc_info.value)


@pytest.mark.parametrize(
    "env_var",
    [
        "FROST_VERILATOR_EXTRA_ARGS",
        "EXTRA_ARGS",
        "COMPILE_ARGS",
        "SIM_ARGS",
        "PLUSARGS",
        "COCOTB_PLUSARGS",
        "BUILD_ARGS",
        "FROST_DDR_TIMING_ARGS",
        "FROST_DDR_PROFILE_ARGS",
    ],
)
def test_runner_refuses_frost_cpu_config_macro_in_all_arg_vars(
    monkeypatch: pytest.MonkeyPatch, env_var: str
) -> None:
    """Refuse FROST_CPU_CONFIG (-D, +define+, -U, quoted or not) in every arg var."""
    monkeypatch.delenv("FROST_RVY_LLVM", raising=False)
    for spelling in (
        "-DFROST_CPU_CONFIG=hybrid.svh",
        '-DFROST_CPU_CONFIG="hybrid.svh"',
        "'-DFROST_CPU_CONFIG=\"hybrid.svh\"'",
        "+define+FROST_CPU_CONFIG=hybrid.svh",
        "'+define+FROST_CPU_CONFIG=\"hybrid.svh\"'",
        "-UFROST_CPU_CONFIG",
    ):
        monkeypatch.setenv(env_var, spelling)
        runner = CocotbRunner.for_test("rvy_directed_rvy0_csr_pmm")
        with pytest.raises(ValueError) as exc_info:
            runner._compile_app()
        msg = str(exc_info.value)
        assert env_var in msg and "FROST_CPU_CONFIG" in msg, (env_var, spelling, msg)


def test_ci_static_args_and_directed_registry_entries_are_accepted() -> None:
    """Every static CI extra-args line and every directed registry entry passes."""
    import yaml  # type: ignore[import-untyped]

    wf = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, val in node.items():
                if (
                    str(key) in ("FROST_VERILATOR_EXTRA_ARGS", "verilator_extra_args")
                    and isinstance(val, str)
                    and "${{" not in val
                ):
                    rvy_directed_design_profile(val)
                walk(val)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(wf)
    for name, cfg in TEST_REGISTRY.items():
        if name.startswith("rvy_directed_"):
            rvy_directed_design_profile(cfg.verilator_extra_args)


@pytest.mark.parametrize(
    ("extra_args", "bad_token"),
    [
        ("--DFROST_RVY=1 --DFROST_RVY_HYBRID=1", "--DFROST_RVY=1"),
        ("-f opts.vc", "-f"),
        ("-DFROST_RVY=1 -UFROST_RVY", "-UFROST_RVY"),
    ],
)
def test_runner_refuses_unusual_options_on_all_directed_callers(
    monkeypatch: pytest.MonkeyPatch, extra_args: str, bad_token: str
) -> None:
    """All directed runner helpers reject double-dash defines, -f and -U."""
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", extra_args)
    monkeypatch.delenv("FROST_RVY_LLVM", raising=False)
    monkeypatch.delenv("FROST_PURECAP", raising=False)
    runner = CocotbRunner.for_test("rvy_directed_rvy0_csr_pmm")
    for call in (
        runner._compile_app,
        runner._verilator_extra_args_string,
        runner._purecap_app_build,
        runner._hybrid_app_build,
    ):
        with pytest.raises(ValueError) as exc_info:
            call()
        assert bad_token in str(exc_info.value)


def test_makefile_takes_the_lane_variables() -> None:
    """The lane's environment names reach the build."""
    makefile = (SUITE / "Makefile").read_text(encoding="utf-8")
    assert "TEST := $(RVY_DIRECTED_TEST)" in makefile
    assert "PROFILE := $(RVY_DIRECTED_PROFILE)" in makefile


EXPECTED = "demo: a program\n  PASS: first\n  PASS: second\n<<PASS>>\n"


@pytest.mark.parametrize("compressed", [False, True])
def test_compare_console_accepts_one_equal_console(
    tmp_path: Path, compressed: bool
) -> None:
    """One clean console file equal to the reference returns 0."""
    expected = tmp_path / "demo.console"
    expected.write_text(EXPECTED, encoding="utf-8")
    console = tmp_path / ("run.console.xz" if compressed else "run.console")
    data = EXPECTED.encode()
    console.write_bytes(lzma.compress(data) if compressed else data)
    assert compare_console().main([str(expected), str(console)]) == 0


@pytest.mark.parametrize(
    ("content", "status"),
    [
        # A check fails instead of passing.
        ("demo: a program\n  PASS: first\n  FAIL: second\n<<FAIL>>\n", 1),
        # A check is missing although the verdict is a pass.
        ("demo: a program\n  PASS: second\n<<PASS>>\n", 1),
        # Missing verdict marker.
        ("demo: a program\n  PASS: first\n  PASS: second\n", 1),
        # Damaged banner line.
        ("another program\n  PASS: first\n  PASS: second\n<<PASS>>\n", 1),
        # Extra lines or a second boot after the first verdict cannot be compared.
        (EXPECTED + EXPECTED, 2),
        # Empty console file cannot be compared.
        ("", 2),
        # Three consoles with an "All 2" summary line cannot be compared.
        (
            EXPECTED
            + EXPECTED
            + EXPECTED
            + "=== All 2 run(s) completed successfully ===\n",
            2,
        ),
        # Simulator log lines interleaved inside a check line cannot be compared.
        (
            "demo: a program\n"
            "  PASS: fi 1234.00ns INFO     test    progress\n"
            "rst\n"
            "  PASS: second\n"
            "<<PASS>>\n",
            2,
        ),
        # Multi-boot log with two consoles and only one boot report cannot be compared.
        (
            EXPECTED
            + " 1000.00ns INFO     test    Run 1 completed after 100 cycles\n"
            + EXPECTED,
            2,
        ),
    ],
)
def test_compare_console_rejects_bad_or_logged_inputs(
    tmp_path: Path, content: str, status: int, capsys: pytest.CaptureFixture[str]
) -> None:
    """Mismatched or multi-boot inputs fail; simulator logs exit 2 cannot compare."""
    expected = tmp_path / "demo.console"
    expected.write_text(EXPECTED, encoding="utf-8")
    console = tmp_path / "run.console"
    console.write_text(content, encoding="utf-8")
    assert compare_console().main([str(expected), str(console)]) == status
    if status == 2:
        assert "cannot compare" in capsys.readouterr().err


@pytest.mark.parametrize(
    "ref_text",
    [
        "<<PASS>>\n",
        "demo: a program\n<<PASS>>\n",
        "demo: a program\n  PASS: first\n",
    ],
)
def test_compare_console_rejects_incomplete_reference(
    tmp_path: Path, ref_text: str
) -> None:
    """One-line, two-line banner/verdict, and unterminated references exit 2."""
    ref = tmp_path / "bad.console"
    ref.write_text(ref_text, encoding="utf-8")
    console = tmp_path / "run.console"
    console.write_text(ref_text, encoding="utf-8")
    assert compare_console().main([str(ref), str(console)]) == 2


def test_compare_console_catches_damaged_second_capmem_boot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Doubled capmem.console with lines 1 and 16 deleted from boot 2 fails."""
    ref = SUITE / "expected/hybridcap/capmem.console"
    lines = ref.read_text(encoding="utf-8").splitlines()
    boot2 = [line for idx, line in enumerate(lines, 1) if idx not in (1, 16)]
    console = tmp_path / "capmem_two_boots.console"
    console.write_text("\n".join(lines + boot2) + "\n", encoding="utf-8")
    assert compare_console().main([str(ref), str(console)]) == 2
    out = capsys.readouterr().err
    assert "cannot compare" in out


def test_compare_console_rejects_two_equal_two_verdict_files(tmp_path: Path) -> None:
    """Two equal transcripts that each contain two verdicts are refused."""
    doubled = tmp_path / "doubled.console"
    doubled.write_text(EXPECTED + EXPECTED, encoding="utf-8")
    assert compare_console().main([str(doubled), str(doubled)]) == 2


def test_gitattributes_pins_lf_for_recorded_inputs() -> None:
    """Recorded directed and Sail inputs are pinned to LF line endings."""
    attrs = (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
    assert "sw/apps/rvy_directed/** text eol=lf" in attrs
    assert "formal/sailref/** text eol=lf" in attrs


WORKFLOW = ROOT / ".github/workflows/ci.yml"
# The sharded RVY job, its budget fixture and the Verilator defines of its
# build (tests/test_run_cocotb.py, rvy_design_profile).
RVY_CI_JOBS = {
    "test-rvy-hybrid": (
        ROOT / "tests/fixtures/ci_rvy_hybrid_budgets.json",
        "+define+FROST_RVY=1 +define+FROST_RVY_HYBRID=1",
    ),
}


def rvy_ci_shards(job: str) -> list[dict[str, Any]]:
    """Return the shards of one of the workflow's RVY build jobs."""
    import yaml

    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    assert "test-rvy" not in jobs
    test = jobs[job]
    assert test["env"]["FROST_VERILATOR_EXTRA_ARGS"] == RVY_CI_JOBS[job][1]
    return list(test["strategy"]["matrix"]["shard"])


# Program lanes allowed in the sharded RVY job (compiled with stock GCC).
RVY_CI_PROGRAM_LANES = {
    "test-rvy-hybrid": frozenset({"memerr_test", "rvy_inva_jump"}),
}


@pytest.mark.parametrize("job", sorted(RVY_CI_JOBS))
def test_rvy_ci_job_runs_registered_benches_on_the_rvy_build(job: str) -> None:
    """Each RVY job lints once and runs registered lanes once each."""
    shards = rvy_ci_shards(job)
    lanes = [lane for shard in shards for lane in shard["tests"].split()]
    assert len(lanes) == len(set(lanes)), "a lane is in two shards"
    assert set(lanes) <= set(TEST_REGISTRY), set(lanes) - set(TEST_REGISTRY)
    program_lanes = {lane for lane in lanes if TEST_REGISTRY[lane].app_name is not None}
    assert program_lanes == RVY_CI_PROGRAM_LANES[job]
    for lane in program_lanes:
        assert ("FROST_PURECAP", "0") in TEST_REGISTRY[lane].extra_env, lane
    assert [shard["lint"] for shard in shards].count(True) == 1


def test_rvy_ci_lint_steps_build_their_profile() -> None:
    """Each RVY job's lint step defines exactly its build's macros."""
    import yaml

    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    assert "test-rvy" not in jobs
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


def test_expected_console_rejects_trailing_uart_after_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_until_complete rejects extra UART text or markers printed in the drain."""
    import asyncio
    from unittest.mock import MagicMock

    verif_dir = str(ROOT / "verif")
    sys.path.insert(0, verif_dir)
    try:
        from cocotb_tests import test_real_program as bench
    finally:
        sys.path.remove(verif_dir)

    expected = tmp_path / "demo.console"
    expected.write_text("demo: banner\n<<PASS>>\n", encoding="utf-8")
    monkeypatch.setenv("FROST_EXPECTED_CONSOLE", str(expected))
    monkeypatch.setattr(bench, "UART_DRAIN_CYCLES", 1)
    log = MagicMock()
    monkeypatch.setattr(bench.cocotb, "log", log, raising=False)
    monkeypatch.setattr(bench, "cpu_clock", lambda _dut: object())

    dut = MagicMock()
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    cpu.rst_self.value = cpu.trap_taken.value = cpu.mret_taken.value = 0
    cpu.u_tomasulo.u_rob.serial_state.value = 0

    for suffix, should_fail in (
        ("\r\n", False),
        ("extra", True),
        ("\r\n<<FAIL>>", True),
        ("\v", True),
        ("\r\n<<PASS>>", True),
    ):
        log.info.reset_mock()
        uart = bench.UartMonitor(dut)
        uart.output_buffer = "demo: banner\r\n<<PASS>>"

        calls = 0

        class FakeEdge:
            def __await__(self, s: str = suffix) -> Any:
                nonlocal calls
                calls += 1
                if calls == 2:
                    uart.output_buffer += s
                return iter(())

        monkeypatch.setattr(bench, "RisingEdge", lambda _sig, cls=FakeEdge: cls())
        if should_fail:
            with pytest.raises(AssertionError, match="console differs"):
                asyncio.run(
                    bench.run_until_complete(
                        dut, uart, bench.PASS_MARKER, None, True, 1, 1
                    )
                )
            assert not any(
                "PASSED: console equals" in str(call)
                for call in log.info.call_args_list
            )
        else:
            asyncio.run(
                bench.run_until_complete(dut, uart, bench.PASS_MARKER, None, True, 1, 1)
            )


def test_rvy_llvm_skipped_build_count_is_pinned() -> None:
    """Count compiler-gated builds and directed programs in all profiles."""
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
    assert sum(len(sources) for sources in RVY_DIRECTED_PROGRAMS.values()) == 102


_INTERNAL_TAG_TOPLEVELS = frozenset(
    {
        "frost",
        "platform_top",
        "cpu_top",
        "frost_rvfi_dii",
        "frost_rvfi_platform",
        "x3_frost",
        "vcu118_frost",
    }
)
_DDR_CAPACITY_INTERNAL_TAG_MIN = 19  # 512 KiB
_DDR_CAPACITY_INTERNAL_TAG_MAX = 31  # 2 GiB
_TAG_TABLE_REFUSAL_RE = re.compile(
    r"#\s*if(?:def)?\b[^\n]*\bFROST_RVY_TAG_TABLE\b[\s\S]{0,200}?#\s*error\b"
)


def _rtl_defines_in_order(verilator_extra_args: tuple[str, ...]) -> dict[str, str]:
    """Resolve final Verilator macro definitions strictly from RTL args in order.

    Supports +define+A[=V]+B[=V], -DNAME[=VAL], and --DNAME[=VAL] with
    last-definition-wins semantics, independent of software environment vars.
    """
    defines: dict[str, str] = {}
    for arg in verilator_extra_args:
        if arg.startswith("+define+"):
            entries = arg[8:].split("+")
        elif arg.startswith("--D"):
            entries = [arg[3:]]
        elif arg.startswith("-D"):
            entries = [arg[2:]]
        else:
            continue
        for entry in entries:
            if not entry:
                continue
            name, sep, value = entry.partition("=")
            defines[name] = value if sep else "1"
    return defines


def _rtl_external_tags_enabled(defines: dict[str, str]) -> bool:
    """Match riscv_pkg::RvyExternalTags (`FROST_RVY_EXTERNAL_TAGS != 0)."""
    if "FROST_RVY_EXTERNAL_TAGS" not in defines:
        return False
    raw = defines["FROST_RVY_EXTERNAL_TAGS"].strip()
    if not raw:
        return False
    try:
        return int(raw, 0) != 0
    except ValueError:
        raise AssertionError(f"Unsupported FROST_RVY_EXTERNAL_TAGS value {raw!r}")


def _apps_refusing_tag_table() -> frozenset[str]:
    """Return sw/apps names whose sources #error under FROST_RVY_TAG_TABLE."""
    refusing: set[str] = set()
    apps_dir = ROOT / "sw" / "apps"
    for main_c in apps_dir.glob("*/main.c"):
        if _TAG_TABLE_REFUSAL_RE.search(main_c.read_text(encoding="utf-8")):
            refusing.add(main_c.parent.name)
    return frozenset(refusing)


def _hybrid_incompatibility_kinds(
    cfg: CocotbRunConfig, tag_table_apps: frozenset[str]
) -> set[str]:
    """Return incompatibility classes derived strictly from cfg's own parameters."""
    kinds: set[str] = set()
    env = dict(cfg.extra_env)
    rtl_defines = _rtl_defines_in_order(cfg.verilator_extra_args)
    external_tags = _rtl_external_tags_enabled(rtl_defines)

    if cfg.hdl_toplevel_module in _INTERNAL_TAG_TOPLEVELS and not external_tags:
        cap_raw = rtl_defines.get("FROST_DDR_CAPACITY_LOG2_BYTES")
        if cap_raw is not None:
            cap_bits = int(cap_raw, 0)
            if not (
                _DDR_CAPACITY_INTERNAL_TAG_MIN
                <= cap_bits
                <= _DDR_CAPACITY_INTERNAL_TAG_MAX
            ):
                kinds.add("ddr_capacity_outside_tag_table_limits")

    if cfg.app_name in tag_table_apps and not external_tags:
        cflags = env.get("EXTRA_CFLAGS", "")
        if cfg.app_name == "ddr_walk" and "-DDDR_WALK_SIM" in cflags:
            pass
        else:
            kinds.add("app_refuses_tag_table")

    if "opensbi_entry_and_sysreset" in cfg.required_cases and not external_tags:
        kinds.add("reboot_marker_in_tag_table")

    directed_profile = env.get("RVY_DIRECTED_PROFILE", "").strip()
    if directed_profile:
        hw_profile = RVY_DIRECTED_HARDWARE_PROFILE.get(directed_profile)
        if hw_profile != "hybrid":
            kinds.add(f"directed_{directed_profile}")

    if cfg.python_test_module == "cocotb_tests.debug.test_debug_rvy":
        if env.get("FROST_PURECAP") != "1":
            kinds.add("purecap_startup")
    elif cfg.app_name == "cap_test" or (
        env.get("FROST_PURECAP") == "1" and env.get("FROST_PURECAP_HYBRID") != "1"
    ):
        kinds.add("purecap_only_program")

    return kinds


def _audit_hybrid_registry(registry: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Return (missing_reason_names, unexpected_reason_names) for a registry mapping."""
    tag_table_apps = _apps_refusing_tag_table()
    missing: list[str] = []
    unexpected: list[str] = []
    for name, cfg in sorted(registry.items()):
        kinds = _hybrid_incompatibility_kinds(cfg, tag_table_apps)
        has_reason = bool(cfg.hybrid_incompatible_reason.strip())
        if kinds and not has_reason:
            missing.append(f"{name} ({', '.join(sorted(kinds))})")
        elif has_reason and not kinds:
            unexpected.append(name)
    return missing, unexpected


def test_hybrid_incompatible_registry_matches_parameters_and_workflow() -> None:
    """Check reason presence for the recognized patterns and exclude marked names from hybrid CI."""
    missing, unexpected = _audit_hybrid_registry(TEST_REGISTRY)
    assert not missing, f"missing hybrid_incompatible_reason: {missing}"
    assert not unexpected, f"unexpected hybrid_incompatible_reason: {unexpected}"

    # Verify the audit catches unmarked additions across every incompatibility class,
    # resolves final hardware defines independently of software env, and accepts
    # valid --DFROST_RVY_EXTERNAL_TAGS=1.
    from dataclasses import replace

    probes = {
        "new_wide_ddr": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="ddr_test",
            verilator_extra_args=("-DFROST_DDR_CAPACITY_LOG2_BYTES=32",),
        ),
        "wide_ddr_sw_only_ext_tags": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="ddr_test",
            verilator_extra_args=("-DFROST_DDR_CAPACITY_LOG2_BYTES=32",),
            extra_env=(("FROST_RVY_EXTERNAL_TAGS", "1"),),
        ),
        "wide_ddr_rtl_ext_tags_overridden_to_0": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="ddr_test",
            verilator_extra_args=(
                "-DFROST_DDR_CAPACITY_LOG2_BYTES=32",
                "+define+FROST_RVY_EXTERNAL_TAGS=1",
                "+define+FROST_RVY_EXTERNAL_TAGS=0",
            ),
        ),
        "new_small_ddr": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="cpu_top",
            verilator_extra_args=("-DFROST_DDR_CAPACITY_LOG2_BYTES=18",),
        ),
        "new_tag_probe": replace(
            TEST_REGISTRY["fetch_prefetch_physical_limit_carry"],
            verilator_extra_args=(),
            hybrid_incompatible_reason="",
        ),
        "new_reboot_marker": replace(
            TEST_REGISTRY["vcu118_boot_chain"],
            verilator_extra_args=(),
            hybrid_incompatible_reason="",
        ),
        "new_full_ddr_walk": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="ddr_walk",
        ),
        "new_purecap_directed": replace(
            TEST_REGISTRY["rvy_directed_hybridcap_yhi"],
            extra_env=(("RVY_DIRECTED_PROFILE", "purecap"),),
            hybrid_incompatible_reason="",
        ),
        "new_rvy0_directed": replace(
            TEST_REGISTRY["rvy_directed_rvy0_csr_pmm"], hybrid_incompatible_reason=""
        ),
        "new_debug_rvy": replace(
            TEST_REGISTRY["debug_rvy_test"], extra_env=(), hybrid_incompatible_reason=""
        ),
    }
    probe_missing, probe_unexpected = _audit_hybrid_registry(probes)
    assert len(probe_missing) == len(probes), probe_missing
    assert not probe_unexpected

    # Valid --DFROST_RVY_EXTERNAL_TAGS=1 allows wide DDR without internal tags.
    ext_tags_ok = {
        "wide_ddr_double_dash_ext_tags": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="ddr_test",
            verilator_extra_args=(
                "-DFROST_DDR_CAPACITY_LOG2_BYTES=32",
                "--DFROST_RVY_EXTERNAL_TAGS=1",
            ),
        )
    }
    assert _audit_hybrid_registry(ext_tags_ok) == ([], [])

    # Non-integer FROST_RVY_EXTERNAL_TAGS expressions must not be treated as external.
    ext_tags_expr = {
        "wide_ddr_expr_ext_tags": CocotbRunConfig(
            python_test_module="cocotb_tests.test_real_program",
            hdl_toplevel_module="frost",
            app_name="ddr_test",
            verilator_extra_args=(
                "-DFROST_DDR_CAPACITY_LOG2_BYTES=32",
                "-DFROST_RVY_EXTERNAL_TAGS=1-1",
            ),
        )
    }
    with pytest.raises(AssertionError, match="Unsupported FROST_RVY_EXTERNAL_TAGS"):
        _audit_hybrid_registry(ext_tags_expr)

    # No entry marked hybrid-incompatible may be scheduled in test-rvy-hybrid.
    hybrid_lanes = {
        lane
        for shard in rvy_ci_shards("test-rvy-hybrid")
        for lane in shard["tests"].split()
    }
    marked = {
        name
        for name, cfg in TEST_REGISTRY.items()
        if cfg.hybrid_incompatible_reason.strip()
    }
    assert hybrid_lanes.isdisjoint(marked), sorted(hybrid_lanes & marked)


def test_rvy_off_job() -> None:
    """Run the two tops, lint, generic synthesis read and ten benches in one job."""
    import yaml

    job = yaml.safe_load(WORKFLOW.read_text())["jobs"]["test-rvy-off"]
    assert job["permissions"] == {"contents": "read", "actions": "read"}
    assert job["runs-on"] == "ubuntu-26.04"
    assert "strategy" not in job
    assert job["env"] == {
        "FROST_SKIP_SUBMODULE_INIT": "1",
        "FROST_RVY": "0",
        "FROST_COCOTB_MEM_CONFIG": "bram",
        "FROST_VERILATOR_THREADS": "1",
    }
    checkout, load, check = job["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert load["uses"] == "./.github/actions/load-image"
    assert load["with"] == {
        "image_sha256": "${{ needs.build-docker.outputs.image_sha256 }}",
        "image_bytes": "${{ needs.build-docker.outputs.image_bytes }}",
    }
    assert (
        check["run"]
        == "./scripts/frost.py --image frost-dev:latest run bash tests/ci_rvy_off.sh"
    )
    for step in job["steps"]:
        assert not {"if", "continue-on-error", "env"} & step.keys()

    script = (ROOT / "tests/ci_rvy_off.sh").read_text()
    assert "set -euo pipefail" in script and 'test "${FROST_RVY:-}" = 0' in script
    assert "define+FROST_RVY" not in script and "-DFROST_RVY" not in script
    assert "step clean make -C tests clean" in script
    for top in ("frost", "cpu_top"):
        assert (
            f"step slang-{top} python3 -B tests/slang_frontend.py --top {top}\n"
            in script
        )
    assert (
        "step lint verilator --lint-only -Wno-UNOPTFLAT -Wno-MODDUP --top-module frost -f hw/rtl/frost.f\n"
        in script
    )
    assert "step yosys python3 -B -" in script
    assert (
        'YosysRunner().run_synthesis(synth_command="synth -run begin:begin", capture_output=False).check_returncode()'
        in script
    )
    assert 'make clean\n    ./test_run_cocotb.py "$1"' in script
    assert (
        'for name in "${benches[@]}"; do\n    step "$name" bench "$name"\ndone'
        in script
    )
    benches = script.split("benches=(\n", 1)[1].split(")", 1)[0].split()
    expected = ["clean", "slang-frost", "slang-cpu_top", "lint", "yosys", *benches]
    budgets = json.loads((ROOT / "tests/fixtures/ci_rvy_off_budgets.json").read_text())
    measured = budgets["measured_seconds"]
    assert len(set(expected)) == len(expected) == 15
    assert set(measured) == set(expected)
    assert all(type(t) is int and t > 0 for t in measured.values())
    assert (
        budgets["allowance_multiplier"] >= 2.2
        and budgets["job_overhead_seconds"] >= 600
    )
    planned = budgets["job_overhead_seconds"] + sum(
        ceil(t * budgets["allowance_multiplier"]) for t in measured.values()
    )
    assert planned < job["timeout-minutes"] * 60 * 80 // 100


def test_rvy_off_script_stops_on_failure(tmp_path: Path) -> None:
    """A failing simulation must stop the job even when later tests would pass."""
    import subprocess

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for tool in ("mktemp", "rm"):
        binary = shutil.which(tool)
        assert binary
        (fake_bin / tool).symlink_to(binary)
    for tool in ("clang", "verilator", "git", "python3", "make"):
        (fake_bin / tool).symlink_to("/bin/true")
    tests = tmp_path / "tests"
    tests.mkdir()
    runner = tests / "test_run_cocotb.py"
    runner.write_text(
        "#!/bin/bash\n"
        "[[ $FROST_RVY == 0 && -d $FROST_COCOTB_LOCAL_CACHE ]] || exit 2\n"
        "[[ -z ${FROST_SIM_MODELS+x} && -z ${FROST_SIM_IMPORT+x} ]] || exit 3\n"
        'echo "ran $1"\n'
        "if [[ $1 == id_stage ]]; then exit 71; fi\n"
    )
    runner.chmod(0o755)
    run = subprocess.run(
        ["/bin/bash", str(ROOT / "tests/ci_rvy_off.sh")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={
            "PATH": str(fake_bin),
            "FROST_RVY": "0",
            "FROST_RVY_LLVM": str(tmp_path),
            "FROST_SIM_MODELS": "1",
            "FROST_SIM_IMPORT": "/nonexistent",
        },
    )
    assert run.returncode == 71, run.stderr
    assert re.findall("^ran (.*)$", run.stdout, re.MULTILINE) == [
        "hello_world",
        "csr_test",
        "id_stage",
    ]
    assert not list(tests.glob(".rvy-off-*"))
