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

"""Host unit tests for the fp_div_equiv latency-matrix oracle and runner wiring."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import test_run_cocotb

VERIF_DIR = Path(__file__).resolve().parents[1] / "verif"
if str(VERIF_DIR) not in sys.path:
    sys.path.insert(0, str(VERIF_DIR))

fp_bench = importlib.import_module("cocotb_tests.ex_stage.test_fp_engine")


def _make_mock_dut(*, has_div_unit: bool) -> Any:
    """Create a minimal mock fp_engine_equiv_harness DUT for host latency tests."""
    fields: dict[str, Any] = {
        "_log": logging.getLogger(__name__),
        "o_last_latency": SimpleNamespace(value=0),
        "o_mismatches": SimpleNamespace(value=0),
        "o_timeouts": SimpleNamespace(value=0),
        "o_vectors": SimpleNamespace(value=0),
        "o_kill_leaks": SimpleNamespace(value=0),
        "o_kill_stuck": SimpleNamespace(value=0),
        "o_starts": SimpleNamespace(value=0),
        "o_completions": SimpleNamespace(value=0),
        "o_kills": SimpleNamespace(value=0),
        "o_resets": SimpleNamespace(value=0),
        "o_visible_done": SimpleNamespace(value=0),
        "o_early_done": SimpleNamespace(value=0),
        "o_sentinels": SimpleNamespace(value=0),
        "o_fail_valid": SimpleNamespace(value=0),
    }
    if has_div_unit:
        fields["g_div_unit"] = SimpleNamespace()
    return SimpleNamespace(**fields)


class _MockInjector:
    """Drive mock latency values and matching harness counters per injected vector."""

    def __init__(
        self,
        dut: Any,
        latencies: dict[tuple[str, int, int], int],
    ) -> None:
        self.dut = dut
        self.latencies = latencies
        self.count = 0

    async def run(
        self,
        op: str,
        rm: int,
        a: int,
        b: int = 0,
        c: int = 0,
    ) -> None:
        self.count += 1
        self.dut.o_last_latency.value = self.latencies[(op, a, b)]
        self.dut.o_vectors.value = self.count
        self.dut.o_starts.value = self.count
        self.dut.o_completions.value = self.count


def _exact_latency_map() -> dict[tuple[str, int, int], int]:
    """Map every (op, a, b) case in the 30-entry matrix to its expected cycle count."""
    return {
        (op, a, b): expected_lat
        for op, a, b, expected_lat in fp_bench.EXACT_DIV_UNIT_LATENCY_CASES
    }


def test_registry_fp_engine_entries_match_div_unit_build_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every fp_engine_equiv_harness entry sets explicit FROST_EXPECT_DIV_UNIT matching -GDIV_UNIT."""
    monkeypatch.delenv("FROST_EXPECT_DIV_UNIT", raising=False)
    monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
    monkeypatch.delenv("FROST_TEST_BF16", raising=False)
    monkeypatch.delenv("COCOTB_TEST_FILTER", raising=False)

    harness_tests = {
        name: cfg
        for name, cfg in test_run_cocotb.TEST_REGISTRY.items()
        if cfg.hdl_toplevel_module == "fp_engine_equiv_harness"
    }
    assert set(harness_tests) == {
        "bf16_scalar_boxes",
        "bf16_scalar_equiv",
        "fp_engine_equiv",
        "fp_div_equiv",
    }

    expected_by_name = {
        "bf16_scalar_boxes": False,
        "bf16_scalar_equiv": False,
        "fp_engine_equiv": False,
        "fp_div_equiv": True,
    }
    for name, expected in expected_by_name.items():
        with contextlib.ExitStack() as stack:
            runner = test_run_cocotb.CocotbRunner.for_test(name)
            stack.callback(runner.restore_environment)
            env = runner.setup_environment()
            assert env["FROST_EXPECT_DIV_UNIT"] == ("1" if expected else "0")
            assert fp_bench._expected_div_unit(env) is expected

            # Overriding -GDIV_UNIT in the opposite direction must fail consistency check.
            flipped = "-GDIV_UNIT=0" if expected else "-GDIV_UNIT=1"
            monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", flipped)
            bad_env = runner.setup_environment()
            with pytest.raises(AssertionError, match="disagrees with build args"):
                fp_bench._expected_div_unit(bad_env)
            monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)

    assert "FROST_EXPECT_DIV_UNIT" not in os.environ
    assert "FROST_TEST_BF16" not in os.environ
    assert "COCOTB_TEST_FILTER" not in os.environ


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"FROST_EXPECT_DIV_UNIT": "0"}, False),
        ({"FROST_EXPECT_DIV_UNIT": "0", "FROST_VERILATOR_EXTRA_ARGS": ""}, False),
        (
            {
                "FROST_EXPECT_DIV_UNIT": "0",
                "FROST_VERILATOR_EXTRA_ARGS": "-GDIV_UNIT=1 -GDIV_UNIT=0",
            },
            False,
        ),
        (
            {
                "FROST_EXPECT_DIV_UNIT": "1",
                "FROST_VERILATOR_EXTRA_ARGS": "-GDIV_UNIT=1",
            },
            True,
        ),
        (
            {
                "FROST_EXPECT_DIV_UNIT": "1",
                "FROST_VERILATOR_EXTRA_ARGS": "-GDIV_UNIT=0 -G DIV_UNIT=1'b1",
            },
            True,
        ),
    ],
)
def test_expected_div_unit_accepts_consistent_settings(
    env: dict[str, str], expected: bool
) -> None:
    """Valid explicit variants that agree with Verilator build args succeed."""
    assert fp_bench._expected_div_unit(env) is expected


@pytest.mark.parametrize(
    ("env", "pattern"),
    [
        ({}, "FROST_EXPECT_DIV_UNIT must be explicitly set"),
        ({"FROST_EXPECT_DIV_UNIT": ""}, "FROST_EXPECT_DIV_UNIT must be explicitly set"),
        (
            {"FROST_EXPECT_DIV_UNIT": "true"},
            "FROST_EXPECT_DIV_UNIT must be explicitly set",
        ),
        (
            {"FROST_EXPECT_DIV_UNIT": "2"},
            "FROST_EXPECT_DIV_UNIT must be explicitly set",
        ),
        ({"FROST_EXPECT_DIV_UNIT": "1"}, "disagrees with build args"),
        (
            {
                "FROST_EXPECT_DIV_UNIT": "1",
                "FROST_VERILATOR_EXTRA_ARGS": "-GDIV_UNIT=0",
            },
            "disagrees with build args",
        ),
        (
            {
                "FROST_EXPECT_DIV_UNIT": "1",
                "FROST_VERILATOR_EXTRA_ARGS": "-GDIV_UNIT=1 -GDIV_UNIT=0",
            },
            "disagrees with build args",
        ),
        (
            {
                "FROST_EXPECT_DIV_UNIT": "0",
                "FROST_VERILATOR_EXTRA_ARGS": "-GDIV_UNIT=1",
            },
            "disagrees with build args",
        ),
        (
            {
                "FROST_EXPECT_DIV_UNIT": "0",
                "FROST_VERILATOR_EXTRA_ARGS": "-G DIV_UNIT=1'b1",
            },
            "disagrees with build args",
        ),
        (
            {
                "FROST_EXPECT_DIV_UNIT": "1",
                "FROST_VERILATOR_EXTRA_ARGS": "-GDIV_UNIT=2",
            },
            "unsupported -GDIV_UNIT",
        ),
    ],
)
def test_expected_div_unit_rejects_missing_invalid_or_mismatched_env(
    env: dict[str, str], pattern: str
) -> None:
    """Missing, malformed, or build-arg-mismatched FROST_EXPECT_DIV_UNIT fails loudly."""
    with pytest.raises(AssertionError, match=pattern):
        fp_bench._expected_div_unit(env)


def test_div_unit_latency_oracle_passes_with_exact_30_comparisons() -> None:
    """Enabled mode with visible g_div_unit and exact latencies records all 30 checks."""
    dut = _make_mock_dut(has_div_unit=True)
    inj = _MockInjector(dut, _exact_latency_map())
    comparisons = asyncio.run(
        fp_bench._verify_div_unit_latencies(dut, inj, expect_div_unit=True)
    )
    assert comparisons == 30
    assert inj.count == 30
    assert dut.o_vectors.value == 30


def test_div_unit_latency_oracle_fails_when_g_div_unit_scope_is_hidden() -> None:
    """Hiding dut.g_div_unit must fail instead of silently skipping all 30 checks."""
    dut = _make_mock_dut(has_div_unit=False)
    inj = _MockInjector(dut, _exact_latency_map())
    with pytest.raises(AssertionError, match="g_div_unit"):
        asyncio.run(fp_bench._verify_div_unit_latencies(dut, inj, expect_div_unit=True))


@pytest.mark.parametrize(
    ("case_index", "delta"),
    [
        (0, 1),  # normal FSQRT_H (11 -> 12)
        (2, -1),  # normal FSQRT_D (32 -> 31)
        (5, 1),  # power-of-4 FSQRT_D (5 -> 6)
        (12, 1),  # exact square rem==0 FSQRT_H (7 -> 8)
        (17, 1),  # normal FDIV_D (19 -> 20)
        (23, -1),  # subnormal power-of-2 FDIV_D (6 -> 5)
        (26, 1),  # exact x/x FDIV_D (7 -> 8)
        (29, 1),  # special 1.0 / 0.0 FDIV_D (3 -> 4)
    ],
)
def test_div_unit_latency_oracle_fails_on_perturbed_cycle_count(
    case_index: int, delta: int
) -> None:
    """Perturbing any expected cycle count in the 30-case matrix fails the check."""
    dut = _make_mock_dut(has_div_unit=True)
    latencies = _exact_latency_map()
    op, a, b, expected_lat = fp_bench.EXACT_DIV_UNIT_LATENCY_CASES[case_index]
    latencies[(op, a, b)] = expected_lat + delta
    inj = _MockInjector(dut, latencies)
    with pytest.raises(AssertionError, match=f"{op}.*latency"):
        asyncio.run(fp_bench._verify_div_unit_latencies(dut, inj, expect_div_unit=True))


@pytest.mark.parametrize("truncated_count", [0, 29])
def test_div_unit_latency_oracle_requires_exact_30_comparisons(
    truncated_count: int,
) -> None:
    """Running fewer than 30 o_last_latency comparisons fails when enabled."""
    dut = _make_mock_dut(has_div_unit=True)
    inj = _MockInjector(dut, _exact_latency_map())
    with pytest.raises(AssertionError, match="expected 30"):
        asyncio.run(
            fp_bench._verify_div_unit_latencies(
                dut,
                inj,
                expect_div_unit=True,
                cases=fp_bench.EXACT_DIV_UNIT_LATENCY_CASES[:truncated_count],
            )
        )


def test_div_unit_latency_oracle_disabled_mode_is_explicit() -> None:
    """Disabled mode passes with zero checks without g_div_unit and fails if g_div_unit appears."""
    dut_off = _make_mock_dut(has_div_unit=False)
    inj_off = _MockInjector(dut_off, _exact_latency_map())
    assert (
        asyncio.run(
            fp_bench._verify_div_unit_latencies(dut_off, inj_off, expect_div_unit=False)
        )
        == 0
    )
    assert inj_off.count == 0

    dut_on = _make_mock_dut(has_div_unit=True)
    inj_on = _MockInjector(dut_on, _exact_latency_map())
    with pytest.raises(AssertionError, match="g_div_unit"):
        asyncio.run(
            fp_bench._verify_div_unit_latencies(dut_on, inj_on, expect_div_unit=False)
        )
