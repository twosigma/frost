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

import hashlib
import importlib.util
import json
import lzma
import re
import shutil
import sys
from math import ceil
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from test_run_cocotb import (
    RVY_DIRECTED_HARDWARE_PROFILE,
    RVY_DIRECTED_PROGRAMS,
    RVY_DIRECTED_TAG_ARGS,
    RVY_DIRECTED_TAG_CACHES,
    RVY_DIRECTED_TAG_LANES,
    RVY_DIRECTED_VECTOR_ENV,
    TEST_REGISTRY,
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
INCLUDE_RE = re.compile(r'^\s*#include\s+"([^"]+)"', re.M)
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
CHECK_PREFIXES = ("  PASS: ", "  FAIL: ")
PROGRAM_CHECKS_ONLY = frozenset(
    {"tests/vector/vec_tile.S", "tests/vector/h_vec_tile.S"}
)
SOURCE_DERIVED_REFS = frozenset(
    {
        "tests/vector/h_vec_seg.S",
        "tests/vector/vec_seg.S",
        "tests/purecap/capmem.S",
        "tests/purecap/traps.S",
    }
)
SOURCE_DERIVED_RULED = frozenset(
    {"tests/csr/csr_pmm.S", "tests/vector/h_vec_seg.S", "tests/vector/vec_seg.S"}
)


def parse_manifest(
    suite: Path = SUITE,
) -> tuple[dict[str, list[str]], dict[str, set[str]], dict[str, set[str]]]:
    """Return (by_profile, ruled_profiles, ruled_console_profiles) from MANIFEST."""
    by_profile: dict[str, list[str]] = {}
    ruled_profiles: dict[str, set[str]] = {}
    ruled_consoles: dict[str, set[str]] = {}
    for line in (suite / "tests/MANIFEST").read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        assert len(fields) in (2, 4), line
        profiles = fields[1].split(",")
        for profile in profiles:
            by_profile.setdefault(profile, []).append(fields[0])
        if len(fields) == 4:
            assert fields[2] == "RULED", line
            ruled_profiles[fields[0]] = set(profiles)
            if fields[3] == "CONSOLE":
                ruled_consoles[fields[0]] = set(profiles)
            elif fields[3].startswith("CONSOLE="):
                named = set(fields[3].split("=", 1)[1].split(","))
                assert named and named <= set(profiles), line
                ruled_consoles[fields[0]] = named
            else:
                raise AssertionError(f"bad ruling declaration: {line}")
    return by_profile, ruled_profiles, ruled_consoles


def ruled_sources(suite: Path = SUITE) -> set[str]:
    """Return the sources the manifest marks RULED."""
    return set(parse_manifest(suite)[1])


def manifest(suite: Path = SUITE) -> dict[str, list[str]]:
    """Return the sources of tests/MANIFEST by build profile, in file order."""
    return parse_manifest(suite)[0]


def sha256_file(path: Path) -> str:
    """Return lowercase hex SHA-256 of a file."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def collect_program_inputs(suite: Path, source: str) -> list[str]:
    """Return sorted companion input files (includes and sibling .c) of source."""
    seen: set[Path] = set()
    source_path = (suite / source).resolve()
    stack = [source_path]
    suite_resolved = suite.resolve()
    while stack:
        current = stack.pop()
        text = current.read_text(encoding="utf-8")
        for inc in INCLUDE_RE.findall(text):
            candidates = [current.parent / inc, suite_resolved / inc]
            target = next((c.resolve() for c in candidates if c.is_file()), None)
            if target is None:
                raise ValueError(f"{source}: missing included file {inc}")
            if target == source_path or target in seen:
                continue
            target.relative_to(suite_resolved)
            seen.add(target)
            stack.append(target)
    sibling_c = source_path.with_suffix(".c")
    if sibling_c.is_file():
        seen.add(sibling_c.resolve())
    return sorted(str(p.relative_to(suite_resolved)) for p in seen)


def reference_provenance(source: str) -> str:
    """Return provenance for expected/<profile>/<program>.console."""
    if source in PROGRAM_CHECKS_ONLY:
        return "program_checks"
    if source in SOURCE_DERIVED_REFS:
        return "source_derived"
    return "reference_model"


def ruled_provenance(source: str) -> str:
    """Return provenance for expected/ruled/<program>.console."""
    return "source_derived" if source in SOURCE_DERIVED_RULED else "ruled_console"


def console_summary(
    path: Path, rel_path: str, *, provenance: str | None = None
) -> dict[str, Any]:
    """Return digest, structure and verdict metadata for one console file."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if len(lines) < 3:
        raise ValueError(f"{rel_path}: expected at least 3 lines, got {len(lines)}")
    checks = sum(1 for line in lines[1:-1] if line.startswith(CHECK_PREFIXES))
    if checks < 1:
        raise ValueError(f"{rel_path}: reference console has no check lines")
    if lines[-1] not in ("<<PASS>>", "<<FAIL>>"):
        raise ValueError(f"{rel_path}: invalid verdict {lines[-1]!r}")
    summary: dict[str, Any] = {
        "path": rel_path,
        "sha256": sha256_file(path),
        "lines": len(lines),
        "checks": checks,
        "banner": lines[0],
        "verdict": lines[-1],
    }
    if provenance is not None:
        summary["provenance"] = provenance
    return summary


def expected_vlen(suite: Path, source: str) -> int | None:
    """Return the VLEN a program targets, or None for non-vector programs."""
    if not source.startswith("tests/vector/"):
        return None
    text = (suite / source).read_text(encoding="utf-8")
    defined = [
        int(line.split()[2])
        for line in text.splitlines()
        if line.startswith("#define VEC_VLEN ")
    ]
    return defined[0] if defined else 256


def build_reference_records(suite: Path = SUITE) -> dict[str, Any]:
    """Build expected/references.json records from the current suite tree."""
    by_profile, _, ruled_consoles = parse_manifest(suite)
    entries: dict[str, Any] = {}
    for profile, sources in sorted(by_profile.items()):
        for source in sorted(sources):
            stem = Path(source).stem
            ref_rel = f"expected/{profile}/{stem}.console"
            ruled_rel: str | None = None
            if profile in ruled_consoles.get(source, set()):
                ruled_rel = f"expected/ruled/{stem}.console"
            entries[f"{profile}:{source}"] = {
                "profile": profile,
                "hardware_profile": RVY_DIRECTED_HARDWARE_PROFILE[profile],
                "source": source,
                "source_sha256": sha256_file(suite / source),
                "includes_sha256": {
                    rel: sha256_file(suite / rel)
                    for rel in collect_program_inputs(suite, source)
                },
                "vlen": expected_vlen(suite, source),
                "provenance": reference_provenance(source),
                "elf_sha256": None,
                "model_rev": None,
                "instruction_count": None,
                "reference": console_summary(
                    suite / ref_rel, ref_rel, provenance=reference_provenance(source)
                ),
                "ruled_console": (
                    None
                    if ruled_rel is None
                    else console_summary(
                        suite / ruled_rel,
                        ruled_rel,
                        provenance=ruled_provenance(source),
                    )
                ),
            }
    return {"schema": 1, "entries": entries}


def validate_reference_records(suite: Path = SUITE) -> None:
    """Validate expected/references.json against MANIFEST, sources and consoles."""
    records = json.loads(
        (suite / "expected/references.json").read_text(encoding="utf-8")
    )
    if records.get("schema") != 1:
        raise ValueError(f"unsupported references schema: {records.get('schema')!r}")
    entries = records.get("entries")
    if not isinstance(entries, dict):
        raise ValueError("references.json entries must be an object")

    by_profile, ruled_profiles, ruled_consoles = parse_manifest(suite)
    expected_keys = {
        f"{profile}:{source}"
        for profile, sources in by_profile.items()
        for source in sources
    }
    if set(entries) != expected_keys:
        missing = sorted(expected_keys - set(entries))
        extra = sorted(set(entries) - expected_keys)
        raise ValueError(
            f"references.json key mismatch: missing={missing[:3]} extra={extra[:3]}"
        )

    for source in ruled_profiles:
        txt = suite / f"expected/ruled/{Path(source).stem}.txt"
        if not txt.is_file():
            raise ValueError(f"missing ruling text: {txt.relative_to(suite)}")

    for key, rec in sorted(entries.items()):
        profile, source = key.split(":", 1)
        if rec.get("profile") != profile or rec.get("source") != source:
            raise ValueError(f"{key}: profile/source record mismatch")
        if rec.get("hardware_profile") != RVY_DIRECTED_HARDWARE_PROFILE[profile]:
            raise ValueError(f"{key}: hardware_profile mismatch")
        if rec.get("vlen") != expected_vlen(suite, source):
            raise ValueError(f"{key}: vlen mismatch")
        want_prov = reference_provenance(source)
        if rec.get("provenance") != want_prov:
            raise ValueError(f"{key}: provenance mismatch")
        elf_sha = rec.get("elf_sha256")
        if elf_sha is not None and not (
            isinstance(elf_sha, str) and HEX64_RE.match(elf_sha)
        ):
            raise ValueError(f"{key}: invalid elf_sha256")
        model_rev = rec.get("model_rev")
        if model_rev is not None and not (isinstance(model_rev, str) and model_rev):
            raise ValueError(f"{key}: invalid model_rev")
        insn_count = rec.get("instruction_count")
        if insn_count is not None and not (type(insn_count) is int and insn_count > 0):
            raise ValueError(f"{key}: invalid instruction_count")
        actual_source_sha = sha256_file(suite / source)
        if rec.get("source_sha256") != actual_source_sha:
            raise ValueError(f"{key}: stale source_sha256")
        actual_includes = {
            rel: sha256_file(suite / rel)
            for rel in collect_program_inputs(suite, source)
        }
        if rec.get("includes_sha256") != actual_includes:
            raise ValueError(f"{key}: stale includes_sha256")

        stem = Path(source).stem
        ref_rel = f"expected/{profile}/{stem}.console"
        ref_path = suite / ref_rel
        if not ref_path.is_file():
            raise ValueError(f"{key}: missing reference console {ref_rel}")
        actual_ref = console_summary(ref_path, ref_rel, provenance=want_prov)
        if rec.get("reference") != actual_ref:
            raise ValueError(f"{key}: reference console record mismatch for {ref_rel}")

        wants_ruled = profile in ruled_consoles.get(source, set())
        if wants_ruled:
            ruled_rel = f"expected/ruled/{stem}.console"
            ruled_path = suite / ruled_rel
            if not ruled_path.is_file():
                raise ValueError(f"{key}: missing required ruled console {ruled_rel}")
            actual_ruled = console_summary(
                ruled_path, ruled_rel, provenance=ruled_provenance(source)
            )
            if rec.get("ruled_console") != actual_ruled:
                raise ValueError(
                    f"{key}: ruled console record mismatch for {ruled_rel}"
                )
            if actual_ruled["banner"] != actual_ref["banner"]:
                raise ValueError(f"{key}: ruled banner differs from reference banner")
            if (
                ruled_path.read_text(encoding="utf-8").splitlines()
                == ref_path.read_text(encoding="utf-8").splitlines()
            ):
                raise ValueError(f"{key}: ruled console equals reference console")
        elif rec.get("ruled_console") is not None:
            raise ValueError(f"{key}: unexpected ruled_console record")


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
            tag_lane = (
                RVY_DIRECTED_TAG_LANES.get(source) if profile == "purecap" else None
            )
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
    (suite / "expected/purecap/capmem.console").write_text(
        "<<PASS>>\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="capmem.console: expected at least 3 lines"):
        validate_reference_records(suite)

    suite = _copy_suite(tmp_path / "swap")
    records = json.loads(
        (suite / "expected/references.json").read_text(encoding="utf-8")
    )
    records["entries"]["hybridcap:tests/purecap/devcap.S"] = records["entries"][
        "purecap:tests/purecap/devcap.S"
    ]
    (suite / "expected/references.json").write_text(
        json.dumps(records, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="profile/source record mismatch"):
        validate_reference_records(suite)

    suite = _copy_suite(tmp_path / "missing_ruled")
    (suite / "expected/ruled/h_vec_seg.console").unlink()
    assert (
        rvy_directed_expected_console(
            "hybrid", "tests/vector/h_vec_seg.S", suite_root=suite
        )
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


@pytest.mark.parametrize(
    ("program_profile", "args", "valid"),
    [
        ("rvy0", (), True),
        ("rvy0", ("+define+FROST_RVY=1",), False),
        ("rvy0", ("+define+FROST_RVY=1", "+define+FROST_RVY_HYBRID=1"), False),
        ("purecap", (), False),
        ("purecap", ("+define+FROST_RVY=1",), True),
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
    """Only the four matching (program profile, hardware build) pairs pass."""
    if valid:
        assert (
            check_rvy_directed_profile(program_profile, args)
            == RVY_DIRECTED_HARDWARE_PROFILE[program_profile]
        )
    else:
        with pytest.raises(ValueError, match="requires hardware build"):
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
        (("+define+FROST_RVY=1",), "purecap"),
        (("-DFROST_RVY=1",), "purecap"),
        (("+define+FROST_RVY=1", "+define+FROST_RVY_EXTERNAL_TAGS=1"), "purecap"),
        (("-DFROST_RVY=1", "-DFROST_RVY_EXTERNAL_TAGS=0"), "purecap"),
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
    args: tuple[str, ...], expected: str
) -> None:
    """Directed lanes accept only the repository's own RVY option spellings."""
    assert rvy_directed_design_profile(args) == expected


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
    ],
)
def test_rvy_directed_design_profile_refuses_unusual_options(
    args: tuple[str, ...], bad_token: str
) -> None:
    """Unusual FROST_RVY tokens, undefines and option files fail naming the token."""
    with pytest.raises(ValueError) as exc_info:
        rvy_directed_design_profile(args)
    assert bad_token in str(exc_info.value)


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
    assert (
        compare_console().main(["--expected-runs", "2", str(expected), str(log)]) == 0
    )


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
        # Damaged banner lines still expose the check lines and verdict.
        ("demo: a program", "another program", 1),
    ],
)
def test_compare_console_rejects_a_different_run(
    tmp_path: Path, original: str, changed: str, status: int
) -> None:
    """A run that differs from the reference, including a damaged banner, fails."""
    expected = tmp_path / "demo.console"
    expected.write_text(EXPECTED, encoding="utf-8")
    assert original in LOG
    log = tmp_path / "lane.log"
    log.write_text(LOG.replace(original, changed), encoding="utf-8")
    assert compare_console().main([str(expected), str(log)]) == status


def test_compare_console_rejects_empty_log_and_short_reference(tmp_path: Path) -> None:
    """A log with no program output or a one-line reference returns exit 2."""
    expected = tmp_path / "demo.console"
    expected.write_text(EXPECTED, encoding="utf-8")
    empty_log = tmp_path / "empty.log"
    empty_log.write_text(
        "     0.00ns INFO     test    unrelated line\n", encoding="utf-8"
    )
    assert compare_console().main([str(expected), str(empty_log)]) == 2
    short_ref = tmp_path / "short.console"
    short_ref.write_text("<<PASS>>\n", encoding="utf-8")
    log = tmp_path / "lane.log"
    log.write_text(LOG, encoding="utf-8")
    assert compare_console().main([str(short_ref), str(log)]) == 2


def test_compare_console_catches_missing_banner_and_missing_boot_on_capmem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Deleting lines 1 and 16 of boot 2 fails instead of hiding boot 2."""
    ref = SUITE / "expected/purecap/capmem.console"
    lines = ref.read_text(encoding="utf-8").splitlines()
    boot1 = lines[:-1] + [lines[-1] + " 1000.00ns INFO     test    Run 1 PASSED: ok"]
    boot2 = [line for idx, line in enumerate(lines, 1) if idx not in (1, 16)]
    boot2[-1] = boot2[-1] + " 2000.00ns INFO     test    Run 2 PASSED: ok"
    log = tmp_path / "capmem.log"
    log.write_text(
        "\n".join(
            boot1
            + [" 1000.00ns INFO     test    Run 1 completed after 100 cycles"]
            + boot2
        )
        + "\n",
        encoding="utf-8",
    )
    assert compare_console().main(["--expected-runs", "2", str(ref), str(log)]) == 1
    out = capsys.readouterr().out
    assert "run 2: differs" in out
    assert f"-{lines[0]}" in out
    assert f"-{lines[15]}" in out

    # Deleting boot 2 entirely is caught both by --expected-runs and by log lines.
    one_boot = tmp_path / "one_boot.log"
    one_boot.write_text("\n".join(boot1) + "\n", encoding="utf-8")
    assert (
        compare_console().main(["--expected-runs", "2", str(ref), str(one_boot)]) == 1
    )
    reported_two = tmp_path / "reported_two.log"
    reported_two.write_text(
        "\n".join(
            boot1
            + [
                " 2000.00ns INFO     test    Run 2 PASSED: Program printed success marker"
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert compare_console().main([str(ref), str(reported_two)]) == 1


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
