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

"""Guard the declared architecture and distinguish coverage from configuration."""

import importlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))
target = importlib.import_module("rva23")


@pytest.fixture(autouse=True)
def default_dot4_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ignore the caller's switch; the inventory describes the default build."""
    monkeypatch.delenv("FROST_VECTOR_DOT4", raising=False)
    monkeypatch.delenv("FROST_LINUX_ZVVM", raising=False)
    for key in ("STATE", "TILE", "INT", "BF16"):
        monkeypatch.delenv("FROST_VECTOR_ZVVM_" + key, raising=False)


def test_target_agrees_with_build_and_verification() -> None:
    """The inventory, build, DT, PMAs and both runners describe one architecture."""
    assert target.check() == []


@pytest.mark.parametrize("address", [0x10A, 0x60A, 0x60C, 0x60D, 0x60E, 0x60F])
def test_non_h_csr_boundary(monkeypatch: pytest.MonkeyPatch, address: int) -> None:
    """Detect either losing senvcfg or adding guest controls to the non-H target."""
    addresses = target.csr_existence_addresses()
    monkeypatch.setattr(
        target, "csr_existence_addresses", lambda root: addresses ^ {address}
    )
    expected = "Ssnpm senvcfg" if address == 0x10A else "non-H henvcfg and hstateen"
    assert any(expected in error for error in target.check())


def test_wrapper_values_follow_parameter_defaults() -> None:
    """A board top may bind its own parameters, which may name one another."""
    source = (
        "/* module decoy #(\n"
        "     parameter int unsigned VLEN = 64\n"
        "   ) (); */\n"
        "module top #(\n"
        "    parameter bit VECTOR = 1'b1,\n"
        "    // parameter int unsigned VLEN = 128,\n"
        "    /*\n"
        "    parameter int unsigned VLEN = 512,\n"
        "    */\n"
        "    parameter int unsigned VLEN = 256,\n"
        "    parameter bit VECTOR_ADVERTISE = VECTOR\n"
        ") ();\n"
        "  xilinx_frost_subsystem #(\n"
        "      // .VLEN(128),\n"
        "      .VECTOR(VECTOR), /* .VECTOR(1'b0), */\n"
        "      .VLEN(VLEN),\n"
        "      .MISALIGNED_HW(1'b1),\n"
        "      .VECTOR_ADVERTISE(VECTOR_ADVERTISE)\n"
        "  ) subsystem ();\n"
    )
    for name, value in (
        ("VECTOR", 1),
        ("VLEN", 256),
        ("VECTOR_ADVERTISE", 1),
        ("MISALIGNED_HW", 1),
        ("ABSENT", None),
    ):
        assert target.wrapper_value(source, name) == value, name


@pytest.mark.parametrize(
    ("old", "new", "diagnostic"),
    [
        (
            "VLEN = 256,",
            "VLEN = 256 / 2,",
            "default X3 VLEN: cannot resolve '256 / 2'",
        ),
        (
            "VECTOR = 1'b1,",
            "VECTOR = 1'b1 & 1'b0,",
            "default X3 VECTOR: cannot resolve \"1'b1 & 1'b0\"",
        ),
        (
            "VECTOR = 1'b1,",
            "VECTOR = 1'b1 & 1'b0,",
            "default X3 VECTOR_ADVERTISE: cannot resolve \"1'b1 & 1'b0\"",
        ),
        (
            "VECTOR = 1'b1,",
            "VECTOR = VECTOR_ADVERTISE,",
            "default X3 VECTOR: parameter defaults form a cycle at 'VECTOR'",
        ),
        (
            "VLEN = 256,",
            "VLEN = VectorBits,",
            "default X3 VLEN: cannot resolve 'VectorBits'",
        ),
        (
            ".ENABLE_CACHED_TIER(1),",
            ".ENABLE_CACHED_TIER(1-1),",
            "default X3 ENABLE_CACHED_TIER: cannot resolve '1-1'",
        ),
        (
            ".ENABLE_CACHED_TIER(1),",
            "",
            "default X3 ENABLE_CACHED_TIER: found 0; expected 1",
        ),
        (
            ".MISALIGNED_HW(1'b1),",
            "// .MISALIGNED_HW(1'b1),",
            "default X3 MISALIGNED_HW: found None; expected 1",
        ),
    ],
)
def test_wrapper_drift_is_reported(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    old: str,
    new: str,
    diagnostic: str,
) -> None:
    """A wrapper value that is not provably the target's fails the check."""
    errors = check_edited_wrapper(monkeypatch, tmp_path, (old, new))
    assert any(diagnostic in error for error in errors)


def check_edited_wrapper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *edits: tuple[str, str]
) -> list[str]:
    """Run the target check on the X3 wrapper with each (old, new) edit made."""
    manifest = target.load_json(target.ROOT / target.MANIFEST)
    source = (target.ROOT / manifest["build"]["source"]).read_text()
    for old, new in edits:
        assert source.count(old) == 1
        source = source.replace(old, new)
    wrapper = tmp_path / "x3_frost.sv"
    wrapper.write_text(source)
    original = target.load_json

    def changed(filename: Path) -> dict[str, Any]:
        result = original(filename)
        if filename == target.ROOT / target.MANIFEST:
            result["build"]["source"] = str(wrapper)
        return result

    monkeypatch.setattr(target, "load_json", changed)
    return target.check()


# A body localparam, which the reader does not follow, named like a number.
BODY_NAME = (
    "  xilinx_frost_subsystem #(",
    "  localparam int unsigned _256 = 128;\n  xilinx_frost_subsystem #(",
)


@pytest.mark.parametrize(
    ("edits", "expression"),
    [
        ([("VLEN = 256,", "VLEN = _256,")], "_256"),
        ([BODY_NAME, (".VLEN(VLEN),", ".VLEN(_256),")], "_256"),
        ([BODY_NAME, (".VLEN(VLEN),", ".VLEN(+_256),")], "+_256"),
    ],
)
def test_wrapper_names_are_not_read_as_numbers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    edits: list[tuple[str, str]],
    expression: str,
) -> None:
    """``_256`` is a name in SystemVerilog, so it may hold any value."""
    errors = check_edited_wrapper(monkeypatch, tmp_path, *edits)
    assert f"default X3 VLEN: cannot resolve {expression!r} to a number" in errors


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("VLEN = 256,", "VLEN = 2_56,"),
        (".VLEN(VLEN),", ".VLEN(32'h01_00),"),
        (".VLEN(VLEN),", ".VLEN(0x_100),"),
        (".VLEN(VLEN),", ".VLEN(0b_1_0000_0000),"),
        ("VLEN = 256,", "VLEN = 0o_400,"),
    ],
)
def test_wrapper_digit_separators_are_accepted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, old: str, new: str
) -> None:
    """A legal digit separator does not change a wrapper value."""
    assert check_edited_wrapper(monkeypatch, tmp_path, (old, new)) == []


@pytest.mark.parametrize("number", ["0x100_", "0x1__00", "0b1__0000_0000", "0o400_"])
def test_wrapper_malformed_prefixed_numbers_are_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, number: str
) -> None:
    """Python refuses these, though each would be 256 with every "_" removed."""
    errors = check_edited_wrapper(
        monkeypatch, tmp_path, (".VLEN(VLEN),", f".VLEN({number}),")
    )
    assert f"default X3 VLEN: cannot resolve {number!r} to a number" in errors


def test_number_parser_underscore_rules() -> None:
    """The parser the check uses follows SystemVerilog's and Python's "_" rules."""
    parse = target.sv_parsers(target.ROOT)._parse_sv_int
    for text, value in (
        ("1_024", 1024),
        ("256_000", 256000),
        ("256_", 256),
        ("2__56", 256),
        ("16'h00_ff", 255),
        ("16'h00__ff", 255),
        ("8'b1010_0101_", 165),
        ("32'h0001_0000", 65536),
        ("32_'d256", 256),
        ("+256", 256),
        ("-1", -1),
        ("0x100", 256),
        ("0x_100", 256),
        ("0x1_00", 256),
        ("0b_101", 5),
        ("0o_400", 256),
        ("+0x_10", 16),
        ("-0x10", -16),
    ):
        assert parse(text) == value, text
    for text in (
        # Names, and "_" where SystemVerilog allows none.
        "_256",
        "+_256",
        "-_256",
        "_8'd5",
        "8'h_ff",
        "8'd_5",
        "_0x10",
        "0_x10",
        # Python takes one "_" at a time and none at the end.
        "0x100_",
        "0x1__00",
        "0b1__0",
        "0o400_",
        "0x__100",
        "0x_",
        # int() reads this fullwidth digit as 1; the parser takes ASCII only.
        "0x\uff11",
    ):
        with pytest.raises(ValueError):
            parse(text)


def test_directed_profile_cases_use_the_declared_architecture() -> None:
    """Profile-property evidence must run on the declared architectural build."""
    runner = importlib.import_module("test_run_cocotb")
    config = target.load_json(target.ROOT / target.TEST_CONFIG)
    manifest = target.load_json(target.ROOT / target.MANIFEST)
    covered: set[str] = set()
    for case in config["directed_profile_tests"]:
        entry = runner.TEST_REGISTRY[case["test"]]
        assert entry.include_in_pytest
        assert entry.hdl_toplevel_module == "frost"
        assert case["source"] == f"sw/apps/{entry.app_name}/main.c"
        assert (target.ROOT / case["source"]).is_file()
        assert case["memory_configs"] == ["bram", "ddr"]
        assert case["test"] not in runner.DDR_TIER_EXCLUDE
        assert case["expected_outcomes"]
        assert set(case["routes"]) <= {"T4", "T6", "T7", "T8"}
        for parameter, value in manifest["build"]["parameters"].items():
            assert f"-G{parameter}={value}" in entry.verilator_extra_args
        covered.update(case["requirements"])
    assert covered == {
        "Ssccptr",
        "Sstvecd",
        "Sstvala",
        "Ssu64xl",
        "Svade",
        "Svinval",
        "Sscounterenw",
    }


@pytest.mark.parametrize(
    "name",
    [
        "rva23_priv_test",
        "rva23_vm_test",
        "rva23_u_exec",
        "rva23_u_state",
        "rva23_u_mem",
        "rva23_u_edge",
        "walk_epoch_cross",
        "parcel_publish_16_32",
        "rva23_dma_progress",
        "operand_retirement",
    ],
)
@pytest.mark.parametrize("seed", ["rva23-profile-job-1", "rva23-profile-job-2"])
def test_profile_programs_use_the_ci_jobs_ddr_seed(
    monkeypatch: pytest.MonkeyPatch, name: str, seed: str
) -> None:
    """Qualification pins must not replace the DDR draw in ordinary CI jobs."""
    runner = importlib.import_module("test_run_cocotb")
    matrix = importlib.import_module("ci_matrix")
    jobs = matrix.workflow_jobs()
    job_env = next(
        step["env"]
        for step in jobs["test-verilator"]["steps"]
        if "PYTEST_MARK" in step.get("env", {})
    )
    assert "matrix.shard.name" in job_env["FROST_DDR_MODEL_SEED"]
    monkeypatch.setenv("FROST_COCOTB_MEM_CONFIG", "ddr")
    monkeypatch.setenv("FROST_DDR_MODEL_SEED", seed)
    for key in (
        "DDR_MODEL_LATENCY",
        "DDR_MODEL_LATENCY_JITTER",
        "DDR_MODEL_REORDER",
        "FROST_VERILATOR_EXTRA_ARGS",
        "FROST_SIM_MODELS",
    ):
        monkeypatch.delenv(key, raising=False)
    case = runner.CocotbRunner.for_test(name)
    try:
        environment = case.setup_environment()
        if name.startswith("rva23_u_") or name in target.SYSTEM_PROGRAMS:
            from cocotb_tests import rva23_common

            args = environment["FROST_VERILATOR_EXTRA_ARGS"].split()
            rva23_common.check_profile(args)
            for arg in ["-GVLEN=256", "--assert"]:
                with pytest.raises(AssertionError, match="missing setting"):
                    rva23_common.check_profile([a for a in args if a != arg])
            with pytest.raises(AssertionError, match="backing"):
                rva23_common.check_profile([*args, "-GDDR_MODEL_BYTES=1073741824"])
        actual = {
            arg.removeprefix("-G").split("=", 1)[0]: int(arg.split("=", 1)[1])
            for arg in environment["FROST_DDR_TIMING_ARGS"].split()
        }
        assert actual == runner.ddr_model_timing(seed)
        assert case.mem_config == "ddr"
    finally:
        case.restore_environment()


def test_profile_measurements_cover_the_matrix_and_ci_allowances() -> None:
    """Published measurements retain the complete matrix and measured headroom."""
    import hashlib
    import math

    runner = importlib.import_module("test_run_cocotb")
    limits = importlib.import_module("real_program_limits")
    config = target.load_json(target.ROOT / target.TEST_CONFIG)
    qualification = config["directed_profile_qualification"]
    assert qualification["status"] == "passed"
    factor = qualification["minimum_allowance_factor"]
    assert factor >= 2.2
    measurements = qualification["measurements"]
    programs = {entry["test"] for entry in config["directed_profile_tests"]}
    pinned = [entry for entry in measurements if entry["ddr_seed"] is None]
    assert len(pinned) == 20
    assert {
        (
            entry["program"],
            entry["memory_config"],
            entry["ddr_parameters"]["DDR_MODEL_LATENCY"],
        )
        for entry in pinned
    } == {
        (program, tier, latency)
        for program in programs
        for tier in ("bram", "ddr")
        for latency in (38, 40, 44, 80, 160)
    }
    for entry in pinned:
        assert entry["ddr_parameters"]["DDR_MODEL_LATENCY_JITTER"] == 31
        assert entry["ddr_parameters"]["DDR_MODEL_REORDER"] == 1
    assert {
        (entry["program"], entry["ddr_seed"])
        for entry in measurements
        if entry["ddr_seed"] is not None
    } == {(program, f"rva23-profile-job-{i}") for program in programs for i in (1, 2)}
    budgets = target.load_json(
        target.ROOT / "tests/fixtures/ci_real_program_budgets.json"
    )
    replay = qualification["original_failure_replay"]
    assert replay["ddr_parameters"] == {
        "DDR_MODEL_LATENCY": 160,
        "DDR_MODEL_LATENCY_JITTER": 0,
        "DDR_MODEL_REORDER": 0,
    }
    assert qualification["completed_runs"] == 35
    for entry in [*measurements, replay]:
        case = runner.TEST_REGISTRY[entry["program"]]
        cycle_limit = limits.real_program_cycle_limit(
            case.app_name, dict(case.extra_env)
        )
        assert len(entry["cycles_per_run"]) == (
            2 if entry["memory_config"] == "bram" else 1
        )
        assert cycle_limit >= math.ceil(factor * max(entry["cycles_per_run"]))
        wall = entry["elapsed_seconds"] + max(
            qualification["model_build_seconds"].values()
        )
        assert budgets["case_seconds"][entry["memory_config"]][
            entry["program"]
        ] >= math.ceil(factor * wall)
        assert entry["runtime_arguments"] == [
            f"-G{name}={value}" for name, value in entry["ddr_parameters"].items()
        ]
        if entry["ddr_seed"] is not None:
            assert entry["ddr_parameters"] == runner.ddr_model_timing(entry["ddr_seed"])
            assert entry["memory_config"] == "ddr"
    for source, digest in qualification["program_sha256"].items():
        assert hashlib.sha256((target.ROOT / source).read_bytes()).hexdigest() == digest


@pytest.mark.parametrize(
    ("file", "path", "value", "diagnostic"),
    [
        (
            "tests",
            "userspace_companions.rva23_u_exec.requirements.0",
            "H",
            "userspace inventory",
        ),
        (
            "tests",
            "userspace_companions.rva23_u_exec.requirements.1",
            "A",
            "userspace inventory",
        ),
        (
            "tests",
            "userspace_companions.rva23_u_exec.selection.backing_bytes",
            1 << 30,
            "userspace backing",
        ),
        (
            "manifest",
            "extensions.5.advertisement.isa_tokens",
            ["zba", "zbb"],
            "B subset tokens",
        ),
        (
            "tests",
            "userspace_companions.rva23_u_edge.bindings.Zfhmin.additional.1",
            "rv64uzfh/fsqrt.S",
            "missing riscv-tests companion",
        ),
        (
            "tests",
            "system_companions.parcel_publish_16_32.roles.primary.1",
            "Sstvala",
            "parcel_publish_16_32 primary roles",
        ),
        (
            "tests",
            "system_companions.parcel_publish_16_32.roles.primary.0",
            "Svadu",
            "primary role outside the supervisor inventory",
        ),
        (
            "tests",
            "system_companions.parcel_publish_16_32.roles.inherited.0",
            "H",
            "inherited role outside the user inventory",
        ),
        (
            "tests",
            "system_companions.parcel_publish_16_32.requirements.6",
            "Sv39",
            "parcel_publish_16_32 requirements",
        ),
        (
            "tests",
            "system_companions.parcel_publish_16_32.roles.support",
            ["Svpbmt"],
            "support row used as a requirement",
        ),
        (
            "tests",
            "system_companions.parcel_publish_16_32.negative_controls",
            {},
            "parcel_publish_16_32 missing negative_controls",
        ),
        (
            "tests",
            "system_companions.parcel_publish_16_32.checker",
            "verif/cocotb_tests/rva23_u_mem.py",
            "parcel_publish_16_32 missing checker",
        ),
        (
            "tests",
            "system_companions.parcel_publish_16_32.local_only.rva23_alias_device"
            ".required_cases",
            ["rva23_parcel_edges"],
            "incomplete local-only key rva23_alias_device",
        ),
        (
            "tests",
            "system_companions.parcel_publish_16_32.memory_configs",
            ["bram"],
            "parcel_publish_16_32 tiers",
        ),
        ("manifest", "extensions.0.name", "MissingM", "profile inventory"),
        ("manifest", "build.parameters.VLEN", 128, "default X3 VLEN"),
        (
            "manifest",
            "build.defines.FROST_DDR_CAPACITY_LOG2_BYTES",
            31,
            "default FROST_DDR",
        ),
        ("manifest", "device_tree.isa", "rv64i", "DT ISA string"),
        (
            "manifest",
            "device_tree.memory_size",
            1 << 30,
            "DT DDR bytes below the tag table",
        ),
        ("manifest", "limitations", [], "tracked qualification gaps"),
        ("tests", "commands.testrig.3", "128", "TestRIG command"),
        (
            "tests",
            "arch_test.vector_target_usable",
            True,
            "ACT vector reference target",
        ),
        ("tests", "sail.harness_disabled_profile_flags", [], "harness PMA exceptions"),
        (
            "base",
            "memory.regions.4.attributes.misaligned_exceptions.vector",
            {"Some": "AlignmentException"},
            "harness DDR vector",
        ),
        (
            "production",
            "extensions.Ziccamoa.supported",
            False,
            "production PMA Ziccamoa",
        ),
        ("production", "extensions.Ssccptr.supported", False, "production PMA Ssccptr"),
        (
            "production",
            "memory.regions.0.attributes.coherent",
            True,
            "qualifying PMA 0x0",
        ),
        (
            "production",
            "memory.regions.2.attributes.cacheable",
            True,
            "PMA 0x40000000 cacheable",
        ),
        (
            "production",
            "memory.regions.7.attributes.reservability",
            "RsrvNone",
            "PMA 0x80000000 reservability",
        ),
        (
            "production",
            "memory.regions.7.size.value",
            "0x80000000",
            "production DDR size",
        ),
        ("vector", "extensions.V.vlen_exp", 7, "Sail VLEN"),
        ("base", "base.xlen", 32, "Sail scalar XLEN"),
        ("base", "extensions.V.elen_exp", 5, "Sail scalar ELEN"),
        (
            "base",
            "base.privileged_isa_version",
            "Privileged_ISA_1_12",
            "Sail scalar privileged version",
        ),
        ("vector", "base.xlen", 32, "Sail vlen256 XLEN"),
        ("vector", "extensions.V.elen_exp", 5, "Sail vlen256 ELEN"),
        (
            "vector",
            "base.privileged_isa_version",
            "Privileged_ISA_1_12",
            "Sail vlen256 privileged version",
        ),
        *[
            (file, path, value, f"Sail {label} {field}")
            for file, label in (
                ("v128", "vlen128"),
                ("v512", "vlen512"),
                ("wfi", "wfi"),
            )
            for path, value, field in (
                ("base.xlen", 32, "XLEN"),
                ("extensions.V.elen_exp", 5, "ELEN"),
                (
                    "base.privileged_isa_version",
                    "Privileged_ISA_1_12",
                    "privileged version",
                ),
            )
        ],
    ],
)
def test_drift_is_reported(
    monkeypatch: pytest.MonkeyPatch,
    file: str,
    path: str,
    value: Any,
    diagnostic: str,
) -> None:
    """Realistic independent edits cannot silently change the claimed target."""
    filenames = {
        "manifest": target.MANIFEST,
        "tests": target.TEST_CONFIG,
        "base": Path("verif/testrig/sail_frost.json"),
        "vector": Path("verif/testrig/sail_frost_vlen256.json"),
        "v128": Path("verif/testrig/sail_frost_vlen128.json"),
        "v512": Path("verif/testrig/sail_frost_vlen512.json"),
        "wfi": Path("verif/testrig/sail_frost_wfi.json"),
        "production": Path("verif/targets/sail_x3_pma.json"),
    }
    original = target.load_json

    def changed(filename: Path) -> dict[str, Any]:
        result = original(filename)
        if filename == target.ROOT / filenames[file]:
            current: Any = result
            parts = path.split(".")
            for part in parts[:-1]:
                current = (
                    current[int(part)]
                    if isinstance(current, list)
                    else current.setdefault(part, {})
                )
            key: Any = int(parts[-1]) if isinstance(current, list) else parts[-1]
            current[key] = value
        return result

    monkeypatch.setattr(target, "load_json", changed)
    assert any(diagnostic in error for error in target.check())


def test_pending_state_is_not_advertised(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pending implementation cannot silently become an advertised claim."""
    original = target.load_json

    def changed(filename: Path) -> dict[str, Any]:
        result = original(filename)
        if filename == target.ROOT / target.MANIFEST:
            entry = next(e for e in result["extensions"] if e["name"] == "Ssstateen")
            entry["status"] = "pending"
            entry["advertisement"]["isa_tokens"] = ["ssstateen"]
        return result

    monkeypatch.setattr(target, "load_json", changed)
    assert any("Ssstateen unclaimed advertisement" in error for error in target.check())


@pytest.mark.parametrize(
    ("addresses", "expected"),
    [
        (set(), "pending"),
        ({0x10C}, "partial"),
        (set(range(0x10C, 0x110)), "implemented"),
    ],
)
def test_ssstateen_status_follows_csr_existence(
    monkeypatch: pytest.MonkeyPatch,
    addresses: set[int],
    expected: str,
) -> None:
    """Adding the supervisor controls requires data updates rather than checker edits."""
    original = target.load_json

    def changed(filename: Path) -> dict[str, Any]:
        result = original(filename)
        if filename == target.ROOT / target.MANIFEST:
            entry = next(e for e in result["extensions"] if e["name"] == "Ssstateen")
            entry["status"] = "excluded"
            entry["advertisement"]["isa_tokens"] = []
            entry["sail"]["value"] = False
        return result

    monkeypatch.setattr(target, "load_json", changed)
    monkeypatch.setattr(
        target, "csr_existence_addresses", lambda root: addresses | {0x10A}
    )
    errors = target.check()
    assert f"Ssstateen status: found 'excluded'; expected {expected!r}" in errors
    assert any("Ssstateen CSR advertisement" in error for error in errors) == (
        expected == "implemented"
    )
    assert any("Ssstateen CSR model" in error for error in errors) == (
        expected == "implemented"
    )


@pytest.mark.parametrize("text", ("_256", "4'd256", "-1"))
def test_unsigned_sv_evidence_requires_a_representable_literal(text: str) -> None:
    """Names, overflow and negative values cannot supply an unsigned CSR or PMA."""
    with pytest.raises(ValueError):
        target.sv_integer(text)


def test_unsigned_sv_evidence_reads_leading_zero_as_decimal() -> None:
    """A leading zero does not change the base of an unsized SV decimal."""
    assert target.sv_integer("00_256") == 256


def test_csr_map_ignores_unimplemented_names(tmp_path: Path) -> None:
    """A named constant or a comment does not establish a legal CSR address."""
    package = tmp_path / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv"
    reorder = (
        tmp_path / "hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/reorder_buffer.sv"
    )
    package.parent.mkdir(parents=True)
    reorder.parent.mkdir(parents=True)
    package.write_text("localparam bit [11:0] CsrSstateen0 = 12'h10C;\n")
    reorder.write_text(
        "function automatic logic csr_addr_exists(input logic [11:0] addr);\n"
        "case (addr)\n// riscv_pkg::CsrSstateen0, 12'h10D,\n"
        "12'h300: csr_addr_exists = 1'b1;\n"
        "default: csr_addr_exists = 1'b0;\nendcase\nendfunction\n"
    )
    assert target.csr_existence_addresses(tmp_path) == {0x300}
    reorder.write_text(
        reorder.read_text().replace("12'h300:", "riscv_pkg::CsrSstateen0:")
    )
    assert target.csr_existence_addresses(tmp_path) == {0x10C}


def test_production_sail_configuration_is_accepted(tmp_path: Path) -> None:
    """The pinned model validates the composed production PMAs and vector settings."""
    configuration = target.load_json(target.ROOT / target.TEST_CONFIG)
    version = subprocess.check_output(
        ["sail_riscv_sim", "--version"], text=True, timeout=30
    ).strip()
    assert version == configuration["sail"]["version"]
    path = tmp_path / "sail.json"
    path.write_text(json.dumps(target.sail_config()))
    result = subprocess.run(
        ["sail_riscv_sim", "--config-override", str(path), "--validate-config"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_runner_uses_production_pmas(tmp_path: Path) -> None:
    """The selected runner consumes the same projection that the checker validates."""
    runner = importlib.import_module("test_testrig")
    config = target.load_json(target.ROOT / target.TEST_CONFIG)
    args = runner.parse_arguments(config["commands"]["testrig"][2:])
    assert args.production_pma
    path = runner.write_sail_config(
        args.ddr_capacity_log2_bytes,
        tmp_path,
        vlen=args.vlen,
        production_pma=args.production_pma,
    )
    assert target.load_json(path) == target.sail_config()
    for options in (
        ["--production-pma", "--vlen", "128"],
        ["--production-pma", "--ddr-capacity-log2-bytes", "31"],
    ):
        with pytest.raises(SystemExit):
            runner.parse_arguments(options)


def test_consistency_does_not_claim_conformance(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Strict qualification reports the unresolved harness and acceptance gaps."""
    assert target.main(["--strict"]) == 1
    output = capsys.readouterr().out
    assert "GAP harness-pma:" in output
    assert "GAP act-coverage:" in output
    assert "ERROR:" not in output


def test_target_launches_with_matching_parameters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The command wrapper cleans first and selects the full target in the simulator."""
    calls = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(target, "check", lambda: [])
    monkeypatch.setattr(target.subprocess, "run", run)
    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
    assert target.main(["--run", "testrig", "--vector-ext"]) == 0
    assert calls[0][0] == ["make", "-C", "tests", "clean"]
    command, options = calls[1]
    assert command[-1] == "--vector-ext"
    assert command[command.index("--vlen") + 1] == "256"
    arguments = options["env"]["FROST_VERILATOR_EXTRA_ARGS"].split()
    assert "-GVECTOR=1" in arguments
    assert "-GVLEN=256" in arguments
    assert "-GVECTOR_ADVERTISE=1" in arguments
    assert "-GMISALIGNED_HW=1" in arguments
    assert "-GENABLE_CACHED_TIER=1" in arguments
    assert "-DFROST_DDR_CAPACITY_LOG2_BYTES=30" in arguments
    assert "-GDDR_MODEL_BYTES=1073741824" in arguments
    assert "-DFROST_WIDE_DDR_TEST" in arguments


def test_userspace_selection() -> None:
    """The independent probe selection must cover exactly the U inventory."""
    from cocotb_tests import rva23_common, rva23_u_exec as suite

    config = target.load_json(target.ROOT / target.TEST_CONFIG)
    entry = config["userspace_companions"]["rva23_u_exec"]
    assert entry["requirements"] == suite.NAMES
    assert len(set(suite.NAMES)) == 34
    assert entry["negative_controls"] == {str(k): v for k, v in suite.CONTROLS.items()}
    assert entry["remaining_gaps"] and set(entry["expected_outcomes"]) == {
        "execution",
        "external",
        "linux",
    }
    selection = entry["selection"]
    assert selection["slice"] == 0
    assert selection["records"] == len(suite.LAYOUT) == len(selection["ordered_inputs"])
    assert selection["bytes"] == rva23_common.total_bytes(suite.LAYOUT)
    assert selection["ordered_inputs"] == [
        [
            t.case,
            t.phase,
            t.op,
            t.operand,
            {0: 1 << 62, 2: 1 << 50, 3: 1 << 50}.get(t.phase, 0) if t.case == 33 else 0,
            t.cause,
            t.layout.size,
        ]
        for t in suite.TRIALS
    ]
    inv = target.load_json(target.ROOT / target.MANIFEST)
    for e in inv["extensions"]:
        if e["category"] == "u-mandatory":
            assert e["tests"]["gap"]
            assert entry["checker"] in e["tests"]["existing"]


@pytest.mark.parametrize(
    "name",
    [
        "rva23_u_exec",
        "rva23_u_state",
        "rva23_u_mem",
        "rva23_u_edge",
        "walk_epoch_cross",
        "parcel_publish_16_32",
        "rva23_dma_progress",
        "operand_retirement",
    ],
)
def test_userspace_report_requires_one_event(tmp_path: Path, name: str) -> None:
    """A lost, duplicated, skipped or failing result cannot satisfy this app."""
    runner = importlib.import_module("test_run_cocotb")
    case = runner.TEST_REGISTRY[name]
    assert case.required_cases == ("test_real_program",)
    path = tmp_path / "results.xml"
    ok = '<testcase name="test_real_program"/>'
    for body in (
        "",
        ok * 2,
        ok + '<testcase name="extra"/>',
        ok + '<testcase name="extra"><skipped/></testcase>',
        ok.replace("/>", "><skipped/></testcase>"),
        ok.replace("/>", "><failure/></testcase>"),
    ):
        path.write_text(f"<testsuite>{body}</testsuite>")
        with pytest.raises(RuntimeError):
            runner.check_simulation_report(path, case.required_cases)


def test_ordered_contracts() -> None:
    """Pin schema, routes, width, ordered rows and the ordinary model floors."""
    from cocotb_tests.rva23_plan import PLANS, selection
    from cocotb_tests import rva23_common

    config = target.load_json(target.ROOT / target.TEST_CONFIG)
    assert not set(config["userspace_companions"]) & set(config["system_companions"])
    registry = {**config["userspace_companions"], **config["system_companions"]}
    floors = target.load_json(target.ROOT / "tests/fixtures/ci_startup_samples.json")[
        "floors"
    ]["ordinary"]
    assert set(registry) == set(rva23_common.SUITES)
    assert set(config["system_companions"]) == set(target.SYSTEM_PROGRAMS)
    for name, (number, routes, requirements, *_) in PLANS.items():
        rows = registry[name]
        assert rows["routes"] == ["T" + i for i in routes]
        assert rows["requirements"] == requirements.split()
        assert rows["selection"] == selection(name)
        assert number == rva23_common.SUITES[name]
        assert all(floors[t][name] == 62 for t in ("bram", "ddr"))
    args = "-GVECTOR=1 -GVLEN=256 -GVECTOR_ADVERTISE=1 -GMISALIGNED_HW=1 -GENABLE_CACHED_TIER=1 --assert".split()
    for extra in (
        "--assert",
        "-GVLEN=256",
        "-GVLEN=128",
        "--noassert",
        "-DFROST_DDR_CAPACITY_LOG2_BYTES=31",
    ):
        with pytest.raises(AssertionError):
            rva23_common.check_profile([extra, *args])


# Required primary-owner counts for the 16 mandatory supervisor requirements.
SUPERVISOR_COUNTS = {
    "parcel_publish_16_32": 2,
    "rva23_dma_progress": 1,
    "walk_epoch_cross": 11,
    "operand_retirement": 2,
}


def supervisor_requirements() -> set[str]:
    """Derive the mandatory supervisor names from the inventory, without Sha."""
    manifest = target.load_json(target.ROOT / target.MANIFEST)
    return {
        e["name"] for e in manifest["extensions"] if e["category"] == "s-mandatory"
    } - {"Sha"}


def inherited_requirements() -> set[str]:
    """Derive the base row and mandatory user names that a program may inherit."""
    manifest = target.load_json(target.ROOT / target.MANIFEST)
    return {"RV64I"} | {
        e["name"] for e in manifest["extensions"] if e["category"] == "u-mandatory"
    }


def partition_errors(owners: dict[str, list[str]], universe: set[str]) -> list[str]:
    """List every way the primary rows fail to partition the requirements."""
    errors = []
    claims = [name for row in owners.values() for name in row]
    for name in sorted(set(claims)):
        if claims.count(name) > 1:
            errors.append(f"{name} has more than one primary owner")
    errors += [f"{n} is not a mandatory item" for n in sorted(set(claims) - universe)]
    errors += [f"{n} has no primary owner" for n in sorted(universe - set(claims))]
    for owner, count in SUPERVISOR_COUNTS.items():
        found = len(owners.get(owner, []))
        if found != count:
            errors.append(f"{owner} owns {found} items; expected {count}")
    return errors


def test_supervisor_requirements_have_one_primary_owner() -> None:
    """Each mandatory supervisor name has one owner; support rows add no credit."""
    items = supervisor_requirements()
    assert len(items) == 16
    assert items == set(target.PROFILE_INVENTORY["s-mandatory"].split()) - {"Sha"}
    owners = {name: row.split() for name, row in target.S_ITEM_OWNERS.items()}
    assert partition_errors(owners, items) == []
    assert {name: len(row) for name, row in owners.items()} == SUPERVISOR_COUNTS
    config = target.load_json(target.ROOT / target.TEST_CONFIG)
    systems = config["system_companions"]
    # Owners whose program has not landed stay named here until it does.
    pending: set[str] = set()
    assert set(owners) - set(systems) == pending
    inherited = inherited_requirements()
    assert len(inherited) == 34 and "RV64I" in inherited
    landed_primary = set()
    for name, entry in systems.items():
        roles = entry["roles"]
        assert roles["primary"] == owners[name]
        assert entry["requirements"] == roles["primary"] + roles["inherited"]
        assert set(roles["primary"]) <= items
        assert set(roles["inherited"]) <= inherited
        assert len(set(entry["requirements"])) == len(entry["requirements"])
        assert not set(roles["support"]) & set(entry["requirements"])
        landed_primary.update(roles["primary"])
    for name in pending:
        assert not set(owners[name]) & landed_primary


@pytest.mark.parametrize(
    ("owner", "edit", "diagnostic"),
    [
        (
            "operand_retirement",
            lambda row: [*row, "Sstvala"],
            "Sstvala has more than one primary owner",
        ),
        (
            "walk_epoch_cross",
            lambda row: ["Svadu" if name == "Svade" else name for name in row],
            "Svadu is not a mandatory item",
        ),
        (
            "walk_epoch_cross",
            lambda row: ["Svadu" if name == "Svade" else name for name in row],
            "Svade has no primary owner",
        ),
        (
            "walk_epoch_cross",
            lambda row: [name for name in row if name != "Ssnpm"],
            "Ssnpm has no primary owner",
        ),
        (
            "operand_retirement",
            lambda row: [*row, "Ssstateen"],
            "Ssstateen is not a mandatory item",
        ),
        (
            "parcel_publish_16_32",
            lambda row: [*row, "Sv39"],
            "Sv39 has more than one primary owner",
        ),
        (
            "parcel_publish_16_32",
            lambda row: [*row, "Sv39"],
            "parcel_publish_16_32 owns 3 items; expected 2",
        ),
        (
            "rva23_dma_progress",
            lambda row: [],
            "rva23_dma_progress owns 0 items; expected 1",
        ),
    ],
)
def test_supervisor_partition_rejects_a_changed_owner(
    owner: str, edit: Any, diagnostic: str
) -> None:
    """A duplicate, swap, drop, extra name or filled count is reported."""
    owners = {name: row.split() for name, row in target.S_ITEM_OWNERS.items()}
    owners[owner] = edit(owners[owner])
    assert diagnostic in partition_errors(owners, supervisor_requirements())


def test_inherited_rows_need_the_base_integer_row() -> None:
    """Losing RV64I leaves 33 rows and rejects the program that inherits it."""
    inherited = inherited_requirements()
    lost = inherited - {"RV64I"}
    assert len(lost) == 33 and len(inherited) == 34
    config = target.load_json(target.ROOT / target.TEST_CONFIG)
    full = config["userspace_companions"]["rva23_u_exec"]["requirements"]
    assert set(full) == inherited
    assert not set(full) <= lost
    for entry in config["system_companions"].values():
        assert set(entry["roles"]["inherited"]) <= lost


def test_system_companions_match_the_runner_registry() -> None:
    """The ordinary key and the local-only keys keep their separate contracts."""
    from cocotb_tests import rva23_common

    runner = importlib.import_module("test_run_cocotb")
    config = target.load_json(target.ROOT / target.TEST_CONFIG)
    manifest = target.load_json(target.ROOT / target.MANIFEST)
    for name, entry in config["system_companions"].items():
        case = runner.TEST_REGISTRY[name]
        assert set(entry["slices"]) == set(rva23_common.SLICES[name])
        assert entry["memory_configs"] == ["bram", "ddr"]
        assert case.include_in_pytest and case.app_name == name
        assert case.hdl_toplevel_module == "frost"
        assert case.python_test_module == "cocotb_tests.test_real_program"
        assert case.required_cases == ("test_real_program",)
        assert name not in runner.DDR_TIER_EXCLUDE
        environment = dict(case.extra_env)
        assert environment["FROST_RVA23_SUITE"] == name
        assert "FROST_RVA23_SLICE" not in environment
        for parameter, value in manifest["build"]["parameters"].items():
            assert f"-G{parameter}={value}" in case.verilator_extra_args
        assert set(entry["local_only"]) == LOCAL_ONLY[name]
        for key, local in entry["local_only"].items():
            bench = runner.TEST_REGISTRY[key]
            assert local["test"] == key and local["required_cases"] == [key]
            assert (target.ROOT / local["source"]).is_file()
            assert bench.python_test_module == "cocotb_tests.integration." + (
                Path(local["source"]).stem
            )
            assert bench.hdl_toplevel_module == local["toplevel"]
            assert bench.required_cases == (key,)
            assert not bench.include_in_pytest and bench.app_name is None
            assert "FROST_RVA23_SLICE" not in dict(bench.extra_env)


LOCAL_ONLY = {
    "walk_epoch_cross": {"rva23_walk_edges"},
    "parcel_publish_16_32": {"rva23_parcel_edges", "rva23_alias_device"},
    "rva23_dma_progress": {"rva23_atomic_edges"},
    "operand_retirement": set(),
}


def test_ordinary_ci_never_selects_a_positive_slice() -> None:
    """Only a manual build or run names a slice; no registry entry or job does."""
    runner = importlib.import_module("test_run_cocotb")
    for name, case in runner.TEST_REGISTRY.items():
        assert "FROST_RVA23_SLICE" not in dict(case.extra_env), name
    for workflow in (target.ROOT / ".github" / "workflows").glob("*.y*ml"):
        assert "FROST_RVA23_SLICE" not in workflow.read_text(), workflow.name


def test_slice_selection_is_bounded_to_the_system_programs() -> None:
    """Slices 0 to 3 exist for the three system programs and slice 0 for the others."""
    from cocotb_tests import rva23_common as common

    for key in ("parcel_publish_16_32", "rva23_dma_progress", "walk_epoch_cross"):
        for slice_id in ("0", "1", "2", "3"):
            assert common.select_suite(key, key, slice_id)
        for slice_id in ("4", "-1", "00", "", "x"):
            with pytest.raises(AssertionError, match="slice"):
                common.select_suite(key, key, slice_id)
        for app, selector in (
            (key, "rva23_u_edge"),
            ("rva23_u_edge", key),
            ("hello_world", key),
            (None, key),
        ):
            with pytest.raises(AssertionError):
                common.select_suite(app, selector, "0")
    for other in ("rva23_u_exec", "rva23_u_state", "rva23_u_mem", "rva23_u_edge"):
        assert common.select_suite(other, other, "0")
        with pytest.raises(AssertionError, match="slice"):
            common.select_suite(other, other, "1")
    assert not common.select_suite("hello_world", None, "0")


def test_readmes_quote_the_ordered_signatures() -> None:
    """Documented counts are the independent plans, with no placeholder left."""
    from cocotb_tests.rva23_plan import PLANS

    tests_readme = (target.ROOT / "tests/README.md").read_text()
    verif_readme = (target.ROOT / "verif/README.md").read_text()
    sw_readme = (target.ROOT / "sw/README.md").read_text()
    for text in (tests_readme, verif_readme, sw_readme):
        assert "@@" not in text
    table = tests_readme.split("| Ordered signature |")[1].split("\n\n")[0]
    rows = {
        match[1]: tuple(int(value.replace(",", "")) for value in match.groups()[1:])
        for match in re.finditer(
            r"^\| (\w+) \| ([\d,]+) \| ([\d,]+) \| ([\d,]+) \| ([\d,]+) \|$",
            table,
            re.MULTILINE,
        )
    }
    assert set(rows) == set(PLANS)
    for name, (_, _, _, records, size, spike, _, watchdog) in PLANS.items():
        assert rows[name] == (records, size, watchdog, spike), name
    counts = dict(
        re.findall(
            r"\[(\w+)\]\(cocotb_tests/\w+\.py\) checks (\d+) records", verif_readme
        )
    )
    assert {name: int(count) for name, count in counts.items()} == {
        name: plan[3] for name, plan in PLANS.items()
    }
    for name in PLANS:
        assert f"| {name}/ |" in sw_readme or f"| `{name}/` |" in sw_readme


def test_bound_companions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cross-check the separate vector, sparse, scalar and ACT routes."""
    from cocotb_tests.vector import arch_signature as arch

    runner = importlib.import_module("test_run_cocotb")
    registry = runner.TEST_REGISTRY
    inventory = target.load_json(target.ROOT / target.TEST_CONFIG)
    bindings = inventory["userspace_companions"]["rva23_u_edge"]["bindings"]
    for family, binding in bindings.items():
        for name in binding["companions"]:
            case = registry[name]
            if name.endswith("_v256"):
                args = case.verilator_extra_args
                assert [x for x in args if x.startswith("-GVLEN=")] == ["-GVLEN=256"], (
                    family
                )
                if case.hdl_toplevel_module == "frost":
                    assert "-GVECTOR=1" in args
    profile = registry["vec_arch_test_v256"]
    assert "vec_arch_test_v256" in runner.DDR_TIER_EXCLUDE
    assert dict(profile.extra_env)["FROST_COCOTB_MEM_CONFIG"] == "bram"
    assert {
        "-GVECTOR_ADVERTISE=1",
        "-GMISALIGNED_HW=1",
        "-GENABLE_CACHED_TIER=1",
        "-GDDR_MODEL_BYTES=1073741824",
        "-DFROST_DDR_CAPACITY_LOG2_BYTES=30",
        "-DFROST_WIDE_DDR_TEST",
    } <= set(profile.verilator_extra_args)
    assert arch.MINIMA == (32, 64, 128, 256, 512)
    results = arch.expected_results()
    assert (
        list(results)
        == (
            "AES SHA256-MS SHA256-CH SHA256-CL ANDN ROR CLMUL CLMULH "
            "GHASH GMUL restart-MS restart-CH restart-CL SHA512-MS SHA512-CH SHA512-CL"
        ).split()
    )
    assert arch.WITNESSES["Zvknc"] - arch.WITNESSES["Zvkn"] == {"CLMUL", "CLMULH"}
    assert arch.WITNESSES["Zvkng"] - arch.WITNESSES["Zvkn"] == {"GHASH", "GMUL"}
    # The vector fixture advertises both V and Y in misa.
    words = [0x134112F, 0x80000000, 32, 0, 32, 0, 16, 0, 8, 0, 4, 0, 12, 0, 16, 0]
    for value in results.values():
        words.extend((value >> shift) & 0xFFFFFFFF for shift in range(0, 256, 32))
    monkeypatch.setattr(arch, "RVY", False)
    arch.verify([words[0] ^ (1 << 24), *words[1:]], 256)
    with pytest.raises(AssertionError, match="misa"):
        arch.verify(words, 256)
    monkeypatch.setattr(arch, "RVY", True)
    arch.verify(words, 256)
    for idx in (0, 2, 4, 12, 14, *range(16, len(words), 8)):
        broken = words.copy()
        broken[idx] ^= 1 << 21 if idx == 0 else 1
        with pytest.raises(AssertionError):
            arch.verify(broken, 256)
    prefix = "vec_crypto_irq_test_v256"
    assert not registry[prefix].include_in_pytest
    whole = 0
    for suffix, mask in (("_sha512", 0x038), ("_aes_sha256", 0x1C7)):
        case = registry[prefix + suffix]
        assert case.include_in_pytest and "-GVLEN=256" in case.verilator_extra_args
        env = dict(case.extra_env)
        assert int(env["FROST_CRYPTO_IRQ_CASE_MASK"], 0) == mask
        assert (
            env["EXTRA_CFLAGS"]
            == "-DCRYPTO_IRQ_CASE_MASK=" + env["FROST_CRYPTO_IRQ_CASE_MASK"]
        )
        assert not whole & mask
        whole |= mask
    assert whole == 0x1FF


def test_grant_boundaries() -> None:
    """Cross all 22 legal combinations with four policies and both upper edges."""
    from cocotb_tests.rva23_plan import grants, check_grants

    count, result = grants()
    assert count == 256 * 8 + 22 * 4 * 2 + 6
    prefix = f"VLEN 256\r\nvsetvl cases {count}\r\nvsetvl grants "
    check_grants(prefix + f"{result:x}\r\n")
    with pytest.raises(AssertionError):
        check_grants(prefix + f"{result ^ 1:x}\r\n")
