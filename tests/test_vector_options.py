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

"""Check joint CI coverage of the vector switches at each proof boundary."""

from dataclasses import replace
import re

import pytest

import sby_config
import vector_options as vector

# A package edit changes even proofs with no command-line override. Review
# these dependencies before accepting a different default in the inventory.
DEFAULT_USERS = {
    "EarlyLoad": ("vec_crypto_bypass", "stale_clear", "stolen_credit"),
    "FastTurn": ("vec_vmu_ctx",),
    "StrideSpan": ("vec_head_stride_span",),
    "FpRolling": ("vec_fp_exclusive",),
    "FpSumUnit": ("vec_csr_pending", "vec_fp_release"),
    "DotFpPair": ("vec_crypto_bypass", "vec_csr_pending"),
    "VectorDot4": ("vec_fp_exclusive",),
    "Zfbfmin": ("fp_launch_squash",),
    "VectorZvfbfmin": ("bf16_decode_equiv",),
    "VectorZvfbfwma": ("bf16_mac_equiv",),
    "VectorBf16Rolling": ("bf16_walk_v256",),
}
REVIEWED = dict.fromkeys(DEFAULT_USERS, 1)
KNOWN_OPEN = {
    "vec_pair_bf16",
    "vec_pair_walk",
    "vec_fp_roll",
    "vec_fp_roll_double",
    "vec_fp_roll_lanes",
    "vec_fp_roll_lanes4",
    "vec_fp_roll_sum",
}


def pending(rows: list[vector.Case]) -> set[str]:
    """Every pair or rolling target without a CI safety task needs an entry."""
    targets = {
        row.name.partition(":")[0]
        for row in rows
        if re.match(r"vec_(?:fp_pair|pair_\w+|fp_roll\w*):", row.name)
    }
    return targets - {
        row.name.partition(":")[0]
        for row in rows
        if row.ci and row.mode in {"prove", "bmc"}
    }


@pytest.fixture(scope="module")
def rows() -> list[vector.Case]:
    """Share the focused SBY scan across the coverage checks."""
    return vector.inventory(focused=True)


def changed_defaults(
    defaults: dict[str, int], reviewed: dict[str, int]
) -> dict[str, tuple[str, ...]]:
    """Name the proofs and controls needing review after a package change."""
    return {
        key: users
        for key, users in DEFAULT_USERS.items()
        if defaults[key] != reviewed[key]
    }


def test_shipped_switches(rows: list[vector.Case]) -> None:
    """A bench, a cover or separate single-switch proofs cannot supply safety."""
    defaults = vector.shipped()
    assert defaults.keys() == DEFAULT_USERS.keys()
    assert not changed_defaults(defaults, REVIEWED)
    assert not vector.missing(rows, defaults)
    assert pending(rows) == KNOWN_OPEN


def test_vector_wrappers_and_unit_overrides(rows: list[vector.Case]) -> None:
    """Resolve included DUTs, nested generate selectors and bench parameters."""
    tasks = {row.name: row for row in rows}
    walk = tasks["vec_pair_walk:bmc"]
    assert walk.modules["vec_unit"]["DotFpPair"] == 1
    assert walk.modules["vec_unit"]["FpRolling"] == walk.defines["FROST_VEC_FP_ROLLING"]
    assert "vec_fp_lane" not in walk.modules  # The harness models the lanes.
    for tag, module in (("caller256_r0", "vec_fp_exec"), ("engine256", "vec_engine")):
        cover = tasks[f"vec_fp_lane_dead_ff_equiv:{tag}_cover"]
        assert set(cover.modules) == {module}
        assert cover.modules[module]["VLEN"] == 256
    unit = tasks["vec_vmu_fast_turn_v256"]
    assert unit.mode == "unit" and unit.modules["vec_vmu"]["FastTurn"] == 1


def test_fp_lane_gates(rows: list[vector.Case]) -> None:
    """Separate the two-lane BF16 reader from general rolling and pairing."""
    tasks = {row.name: row for row in rows}
    for width in (256, 512):
        # An omitted LANES uses four at these widths.
        main = tasks[f"vec_bf16_stream_rolling_v{width}"]
        two = tasks[f"vec_bf16_stream_rolling_two_v{width}"]
        assert main.gated == {"vec_fp_exec": ["VectorBf16Rolling"]}
        assert two.gated == {}
        unreg = tasks[f"vec_bf16_stream_unreg_v{width}"]
        assert set(unreg.gated["vec_fp_exec"]) == {"FpRolling", "VectorBf16Rolling"}
        unit = tasks[f"vec_fp_roll_unit{'' if width == 256 else '_v512'}"]
        assert not unit.gated
    assert tasks["vec_fp_release:rolling_prove"].gated == {
        "vec_fp_exec": ["VectorBf16Rolling"]
    }
    small = tasks["vec_bf16_stream_v128"]
    assert set(small.gated["vec_fp_exec"]) == {"FpRolling", "VectorBf16Rolling"}
    for prefix, disabled in (("", ["VectorBf16Rolling"]), ("lanes2_", [])):
        pair = tasks[f"vec_fp_pair:{prefix}rolling_bmc"]
        assert pair.modules["vec_fp_exec"]["DotFpPair"] == 1
        assert pair.gated.get("vec_fp_exec", []) == disabled


@pytest.mark.parametrize(
    ("top", "child"),
    [
        ("cpu_ooo", "vec_unit"),
        ("vec_unit", "vec_engine"),
        ("vec_engine", "vec_fp_exec"),
    ],
)
def test_fp_wrapper_gates(top: str, child: str) -> None:
    """Follow a parent's qualified parameters through the actual instance."""
    files = vector.consumers()
    for width in (128, 256, 512):
        overrides = {"VLEN": str(width)}
        if top == "cpu_ooo":
            overrides["VECTOR"] = "1"
        if top == "vec_engine":
            overrides.update(
                SPLIT_ISSUE="1", FP_REGISTERED_HAZARD="1", FP_PREDECODED_OVERLAP="1"
            )
        for dot in (0, 1):
            modules, _ = vector.design(
                top,
                overrides,
                vector.shipped() | {"VectorDot4": dot},
                {files[top], files[child]},
                set(),
            )
            assert modules[child]["FpRolling"] == (width != 128)
            assert modules[child]["DotFpPair"] == (width != 128 and bool(dot))


def test_memory_completion_tasks() -> None:
    """Keep the extra completion checks on all three full-depth production runs."""
    proof = sby_config.source(vector.ROOT / "formal/vec_vmu_ctx.sby")
    for name in ("early_bmc", "ctx_fast_bmc", "err_fast_bmc"):
        task = proof.task(name)
        assert task.engines == [["abc", "dc2;", "bmc3", "-c"]], name
        assert task.options["depth"] == "18", name
        script = task.commands(vector.ROOT / "formal")
        assert any("-DVEC_VMU_CTX_COMPLETION" in args for args in script), name


def test_memory_proof_boundaries(rows: list[vector.Case]) -> None:
    """An integrated proof cannot replace the standalone checks and vice versa."""
    defaults = vector.shipped()
    tasks = {row.name: row for row in rows if row.ci}
    # Distinguish the ordered context checks from the shipped settings.
    # A parent proof alone cannot demonstrate a particular child's options.
    disabled = {
        row.name
        for row in rows
        if row.ci and row.mode in {"prove", "bmc"}
        for name in ("vec_vmu", "vec_head_mmu", "vec_unit")
        if any(
            row.modules.get(name, {}).get(key) == 0
            for key in ("EarlyLoad", "FastTurn", "StrideSpan")
        )
    }
    # Check both sides of the head decoder comparisons explicitly. The
    # matrix-disabled and tile proofs also compare the no-span path.
    assert disabled == {
        "vec_vmu_ctx:route_bmc",
        "vec_vmu_ctx:route_v512_bmc",
        "vec_vmu_ctx:v512_bmc",
        "vec_head_admission:decode_prove",
        "vec_issue_admission:prove",
        "zvvm_off_equiv:zvvm_vhead_off_v128_prove",
        "zvvm_off_equiv:zvvm_vhead_off_v256_prove",
        "zvvm_tile_equiv:tile_decode_v256_prove",
    }
    for case in (
        "zvvm_off_equiv:zvvm_vhead_on_v128_stride_prove",
        "zvvm_off_equiv:zvvm_vhead_on_v256_stride_prove",
        "zvvm_off_equiv:zvvm_vhead_off_v256_stride_prove",
        "zvvm_tile_equiv:tile_decode_v256_stride_prove",
    ):
        assert tasks[case].modules["vec_head_mmu"]["StrideSpan"] == 1, case
    switches = ("EarlyLoad", "FastTurn", "StrideSpan")
    for case in (
        "vec_vmu_ctx:ctx_cover",
        "vec_vmu_ctx:err_cover",
        "vec_vmu_ctx:v512_cover",
        "vec_vmu_ctx:route_bmc",
        "vec_vmu_ctx:route_v512_bmc",
        "vec_vmu_ctx:v512_bmc",
        "vmu_forwarding:byte_cover",
        "vmu_forwarding:wide_byte_cover",
    ):
        assert all(tasks[case].modules["vec_vmu"][key] == 0 for key in switches), case
    early = tasks["vec_vmu_ctx:early_cover"].modules["vec_vmu"]
    assert tuple(early[key] for key in switches) == (1, 0, 0)
    fast = tasks["vec_vmu_ctx:ctx_fast_cover"].modules["vec_vmu"]
    assert all(fast[key] == defaults[key] for key in switches)
    for name in ("early_bmc", "ctx_fast_bmc", "err_fast_bmc"):
        safety = tasks[f"vec_vmu_ctx:{name}"]
        assert safety.mode == "bmc" and safety.proves("vec_vmu", defaults)
        assert all(safety.modules["vec_vmu"][key] == defaults[key] for key in switches)
    for module, names in {
        "vec_vmu": [
            "vec_vmu:bmc",
            "vec_vmu_route_256:bmc",
            "vec_vmu_write:prove",
            "vec_vmu_fwd_idle:prove",
            "vmu_forwarding:overwrite_program_bmc",
            "vec_sector:prove_control_stride",
        ],
        "vec_head_mmu": [
            "vec_head_mmu:bmc",
            "vec_head_mmu:reuse_rules_prove",
            "vec_head_mmu_pm:pm_span_bmc",
            "vec_head_admission:overlap_bmc",
            "vec_head_prepare:prepare_bmc",
            "vec_head_stride_span:span_sv39_bmc",
            "vec_head_rvy:prove_v256",
            "vec_head_rvy:hybrid_prove_v256",
            "vec_sector:prove_control_stride",
        ],
        "vec_unit": [
            "vec_issue_admission:early_prove",
            "vec_unit_prepare:arith_early_bmc",
            "vec_unit_prepare:admit_queue_prove",
            "vec_fp_release:memory_bmc",
            "vec_fp_memory_256:bmc",
            "vec_restart_queue:prove",
            "vec_crypto_bypass:v256_bmc",
            "vec_csr_pending:prove",
        ],
        "fp_engine": ["fp_launch_squash:on", "fp_launch_squash:off"],
    }.items():
        for name in names:
            assert tasks[name].matches(module, defaults), tasks[name]


@pytest.mark.parametrize(
    ("switch", "checks"),
    [
        ("EarlyLoad", {"stale_clear", "stolen_credit"}),
        ("FpSumUnit", {"vec_csr_pending"}),
        ("DotFpPair", {"vec_crypto_bypass"}),
        ("Zfbfmin", {"fp_launch_squash"}),
    ],
)
def test_default_change_requires_review(switch: str, checks: set[str]) -> None:
    """Even checks inheriting the package value need review after a flip."""
    vec = (vector.VEC / "vec_pkg.sv").read_text()
    riscv = (vector.CPU / "riscv_pkg.sv").read_text()
    if switch == "Zfbfmin":
        riscv = riscv.replace("ZfbfminSetting = 1;", "ZfbfminSetting = 0;")
    else:
        vec = vec.replace(f"{switch} = 1'b1;", f"{switch} = 1'b0;")
    before = vector.package_defaults(vec, riscv)
    assert checks <= set(changed_defaults(vector.shipped(), before)[switch])


def test_joint_coverage_and_stale_exceptions(rows: list[vector.Case]) -> None:
    """Reject split coverage, gated configurations and redundant exemptions."""
    defaults = vector.shipped()
    proof = next(row for row in rows if row.name == "vec_vmu:bmc")
    split = [
        replace(proof, modules={"vec_vmu": proof.modules["vec_vmu"] | {key: 0}})
        for key in ("FastTurn", "EarlyLoad")
    ]
    assert "vec_vmu" in vector.missing(
        [*split, replace(proof, mode="cover"), replace(proof, ci=False)], defaults
    )
    assert "vec_vmu" not in vector.missing([proof], defaults)
    assert vector.missing_by_target(split, defaults) == {"vec_vmu": ["vec_vmu"]}
    assert not vector.missing_by_target([*split, proof], defaults)
    paired = next(row for row in rows if row.name == "vec_crypto_bypass:v256_bmc")
    narrow = next(row for row in rows if row.name == "vec_crypto_bypass:v128_bmc")
    assert paired.proves("vec_unit", defaults)
    assert narrow.matches("vec_unit", defaults) and not narrow.proves(
        "vec_unit", defaults
    )
    for name in KNOWN_OPEN:
        local = next(
            row
            for row in rows
            if row.name.startswith(name + ":") and row.mode in {"prove", "bmc"}
        )
        assert pending([*rows, replace(local, ci=True)]) == KNOWN_OPEN - {name}
