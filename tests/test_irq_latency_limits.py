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

"""Keep the interrupt budget sensitive to the measured prefetched-store path."""

from fractions import Fraction
import itertools
import json
from pathlib import Path
import re

import pytest

import irq_latency_limits as limits
import test_run_cocotb


@pytest.mark.parametrize(
    "mode,latency,jitter,reorder",
    list(
        itertools.product(("bram", "ddr"), (1, 38, 80, 144, 154, 160), (0, 31), (0, 1))
    ),
)
def test_reference_corners_retain_fixed_margin(
    mode: str, latency: int, jitter: int, reorder: int
) -> None:
    """Apply the fixed margin to the envelope, allowing raw phase dips below it."""
    reference = limits.reference_profile()
    xs = reference["latencies"]
    index = xs.index(latency)
    peaks = []
    for index_limit in range(len(xs)):
        observed = [
            sample[mode][f"jitter{j}_reorder{order}"][i]
            for sample in reference["measurements"].values()
            for i in range(index_limit + 1)
            for j in (0, 31)
            for order in (0, 1)
            if j <= jitter and order <= reorder
        ]
        peaks.append(max(value for value in observed if value is not None))
    # An independent chord search checks the stack-based upper-hull builder.
    chords = [Fraction(peaks[index])]
    for left in range(index + 1):
        for right in range(index, len(xs)):
            if left != right:
                chords.append(
                    Fraction(
                        (xs[right] - latency) * peaks[left]
                        + (latency - xs[left]) * peaks[right],
                        xs[right] - xs[left],
                    )
                )
    upper = max(chords)
    maximum = -(-upper.numerator // upper.denominator)
    assert (
        reference["profiles"][mode][f"jitter{jitter}_reorder{reorder}"][index]
        == maximum
    )
    budget = limits.stream_limit(latency, jitter, reorder, mode)
    assert budget == (7 * maximum + 4) // 5
    assert Fraction(13, 10) * maximum <= budget <= Fraction(3, 2) * maximum


def test_monotone_envelope_retains_peaks_across_all_three_axes() -> None:
    """Seed peaks must survive later latency, jitter and reorder phase dips."""
    raw = {
        "jitter0_reorder0": [10, 30, 20, 50, 80, 70],
        "jitter0_reorder1": [12, 25, 18, 55, 75, 65],
        "jitter31_reorder0": [9, 22, 42, 51, 81, 78],
        "jitter31_reorder1": [11, 21, 35, 49, 77, 76],
    }
    measurements = {
        seed: {
            mode: {
                key: [value + offset for value in values] for key, values in raw.items()
            }
            for mode, offset in (("bram", 0), ("ddr", 100))
        }
        for seed in ("a", "b", "c")
    }
    for mode, offset in (("bram", 0), ("ddr", 100)):
        measurements["b"][mode]["jitter0_reorder0"][2] = 45 + offset
        measurements["c"][mode]["jitter31_reorder0"][1] = 56 + offset
    envelope = limits.monotone_envelope(measurements, [1, 38, 80, 144, 154, 160])
    expected = {
        "jitter0_reorder0": [10, 30, 45, 50, 80, 80],
        "jitter0_reorder1": [12, 30, 45, 55, 80, 80],
        "jitter31_reorder0": [10, 56, 56, 56, 81, 81],
        "jitter31_reorder1": [12, 56, 56, 56, 81, 81],
    }
    for mode, offset in (("bram", 0), ("ddr", 100)):
        assert envelope[mode] == {
            key: [value + offset for value in values]
            for key, values in expected.items()
        }


def test_latency_upper_hull_bridges_phase_dips_with_exact_rounding() -> None:
    """A dip between peaks must not become a tight calibration knot."""
    assert limits.latency_upper_hull(
        [1, 38, 80, 144, 154, 160], [395, 484, 696, 1014, 1247, 1247]
    ) == [395, 602, 835, 1192, 1247, 1247]
    assert limits.latency_upper_hull(
        [1, 38, 80, 144, 154, 160], [386, 436, 699, 979, 1013, 1033]
    ) == [386, 540, 714, 979, 1013, 1033]


def test_envelope_requires_three_distinct_startup_seeds_per_knot() -> None:
    """An incomplete calibration cannot silently become the reference."""
    samples = {
        seed: {
            mode: {
                f"jitter{j}_reorder{o}": [100] * 6
                for j, o in itertools.product((0, 31), (0, 1))
            }
            for mode in ("bram", "ddr")
        }
        for seed in ("a", "b")
    }
    with pytest.raises(ValueError, match="at least three startup seeds"):
        limits.monotone_envelope(samples, [1, 38, 80, 144, 154, 160])


def test_reference_interpolation_never_reduces_the_budget() -> None:
    """The public budget remains monotone between knots as well as at them."""
    for mode in ("bram", "ddr"):
        for jitter, reorder in itertools.product((0, 7, 15, 31), (0, 1)):
            budgets = [
                limits.stream_limit(latency, jitter, reorder, mode)
                for latency in range(1, 161)
            ]
            assert budgets == sorted(budgets)
        for latency, reorder in itertools.product(
            (1, 38, 60, 80, 120, 144, 154, 160), (0, 1)
        ):
            budgets = [
                limits.stream_limit(latency, jitter, reorder, mode)
                for jitter in range(32)
            ]
            assert budgets == sorted(budgets)
        for latency, jitter in itertools.product(
            (1, 38, 60, 80, 120, 144, 154, 160), (0, 7, 15, 31)
        ):
            assert limits.stream_limit(latency, jitter, 0, mode) <= limits.stream_limit(
                latency, jitter, 1, mode
            )


def test_profile_domain_and_manual_default_match_the_runner() -> None:
    """A generator range or standalone default change must update calibration."""
    profile = limits.reference_profile()
    assert (
        min(profile["latencies"]),
        max(profile["latencies"]),
    ) == test_run_cocotb.DDR_MODEL_LATENCY_RANGE
    assert max(test_run_cocotb.DDR_MODEL_JITTER_CHOICES) == 31
    source = (
        Path(__file__).resolve().parents[1] / "sw/apps/irq_take_latency/main.c"
    ).read_text()
    default = re.search(r"#define STREAM_LIMIT_CYCLES (\d+)ul", source)
    assert default and int(default[1]) == limits.stream_limit(80, 0, 0, "bram")
    assert "#define CHASE_LIMIT_CYCLES 100ul" in source
    assert "#define MIXED_LIMIT_CYCLES 100ul" in source


@pytest.mark.parametrize("latency,jitter", [(0, 0), (161, 0), (80, -1), (80, 32)])
def test_uncalibrated_settings_require_an_explicit_limit(
    latency: int, jitter: int
) -> None:
    """An unsupported setting must not extrapolate into a permissive budget."""
    with pytest.raises(ValueError, match="set STREAM_LIMIT_CYCLES"):
        limits.stream_limit(latency, jitter, 1, "ddr")


@pytest.mark.parametrize(
    "mode,latency,jitter,reorder,expected",
    [("bram", 60, 7, 1, 196), ("ddr", 16, 3, 0, 191), ("ddr", 160, 31, 1, 568)],
)
def test_profile_interpolation_preserves_an_independent_linear_surface(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    latency: int,
    jitter: int,
    reorder: int,
    expected: int,
) -> None:
    """Interpolation selects tier/reorder and preserves both independent axes."""
    knots = [1, 38, 80, 144, 154, 160]
    reference = {
        "latencies": knots,
        "profiles": {
            tier: {
                f"jitter{j}_reorder{r}": [
                    50
                    + 2 * latency_knot
                    + 3 * j
                    + 5 * r
                    + (100 if tier == "ddr" else 0)
                    for latency_knot in knots
                ]
                for j, r in itertools.product((0, 31), (0, 1))
            }
            for tier in ("bram", "ddr")
        },
    }
    monkeypatch.setattr(limits, "reference_profile", lambda: reference)
    assert limits.stream_profile(latency, jitter, reorder, mode) == expected
    assert (
        limits.stream_limit(latency, jitter, reorder, mode) == (7 * expected + 4) // 5
    )


def test_documented_fill_floor_retains_two_percent_detection_margin() -> None:
    """Keep the stated floor and its minimum strength tied to the actual caps."""
    controls = json.loads(
        (
            Path(__file__).with_name("fixtures") / "irq_take_latency_fill_controls.json"
        ).read_text()
    )
    seeds = set(controls["control_seeds"])
    settings = {tuple(point) for point in controls["control_settings"]}
    assert len(seeds) == 3
    assert settings == {(80, 0, 1), (154, 0, 1), (160, 31, 1)}
    assert controls["minimum_measured_to_limit"] == [51, 50]
    assert controls["first_tested_cycles"] == 100
    assert controls["step_cycles"] == 25
    outcomes = {}
    for campaign in controls["campaigns"]:
        samples = campaign["samples"]
        assert len(samples) == 9
        assert {
            (sample["seed"], sample["latency"], sample["jitter"], sample["reorder"])
            for sample in samples
        } == {(seed, *point) for seed in seeds for point in settings}
        margins = []
        for sample in samples:
            cap = limits.stream_limit(
                sample["latency"], sample["jitter"], sample["reorder"], "ddr"
            )
            assert sample["compiled_limit"] == cap
            assert sample["bad"] == 0
            margins.append(Fraction(sample["maximum"], cap))
        outcomes[campaign["added_cycles"]] = min(margins) >= Fraction(51, 50)
    floor = controls["detection_floor_cycles"]
    assert sorted(outcomes) == list(range(100, max(outcomes) + 1, 25))
    assert (
        floor
        == max([75] + [delay for delay, caught in outcomes.items() if not caught]) + 25
    )
    assert max(outcomes) >= max(300, floor + 100)
    assert all(caught for delay, caught in outcomes.items() if delay >= floor)
