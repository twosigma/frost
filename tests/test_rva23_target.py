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
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))
target = importlib.import_module("rva23")


def test_target_agrees_with_build_and_verification() -> None:
    """The inventory, build, DT, PMAs and both runners describe one architecture."""
    assert target.check() == []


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
        if name.startswith("rva23_u_"):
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
            "rv64uzfh/fadd.S",
            "missing riscv-tests companion",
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
    monkeypatch.setattr(target, "csr_existence_addresses", lambda root: addresses)
    errors = target.check()
    assert f"Ssstateen status: found 'excluded'; expected {expected!r}" in errors
    assert any("Ssstateen CSR advertisement" in error for error in errors) == (
        expected == "implemented"
    )
    assert any("Ssstateen CSR model" in error for error in errors) == (
        expected == "implemented"
    )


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
    "name", ["rva23_u_exec", "rva23_u_state", "rva23_u_mem", "rva23_u_edge"]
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

    registry = target.load_json(target.ROOT / target.TEST_CONFIG)[
        "userspace_companions"
    ]
    floors = target.load_json(target.ROOT / "tests/fixtures/ci_startup_samples.json")[
        "floors"
    ]["ordinary"]
    assert set(registry) == set(rva23_common.SUITES)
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


def test_bound_companions() -> None:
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
    assert arch.MINIMA == (32, 64, 128, 256)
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
    words = [1 << 21, 0, 32, 0, 32, 0, 16, 0, 8, 0, 4, 0, 12, 0, 16, 0]
    for value in results.values():
        words.extend((value >> shift) & 0xFFFFFFFF for shift in range(0, 256, 32))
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
