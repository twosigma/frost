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
    """Measured reference cases must retain 30--50% headroom, not a 2x budget."""
    reference = limits.reference_profile()
    maximum = reference["profiles"][mode][f"jitter{jitter}_reorder{reorder}"][
        reference["latencies"].index(latency)
    ]
    assert isinstance(maximum, int) and maximum > 0
    budget = limits.stream_limit(latency, jitter, reorder, mode)
    assert Fraction(13, 10) * maximum <= budget <= Fraction(3, 2) * maximum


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
