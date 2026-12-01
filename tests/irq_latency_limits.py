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

"""Store-stream regression budgets calibrated with the default L2 prefetcher.

The profile is fixed reference data, never the result of the current run.
Linear interpolation covers DDR latency and jitter; reorder and the program's
memory tier select separate curves. The final allowance is 40%, rounded up.
"""

from fractions import Fraction
from functools import cache
import json
from pathlib import Path
from typing import Any

PROFILE_PATH = Path(__file__).with_name("fixtures") / "irq_take_latency_profile.json"


@cache
def reference_profile() -> dict[str, Any]:
    """Read the independently measured calibration, including its provenance."""
    return json.loads(PROFILE_PATH.read_text())


def _interpolate(x: int, knots: list[tuple[int, Fraction]]) -> Fraction:
    """Interpolate between the surrounding knots."""
    if x <= knots[0][0]:
        return knots[0][1]
    for lower, upper in zip(knots, knots[1:]):
        if x <= upper[0]:
            break
    return lower[1] + Fraction(x - lower[0], upper[0] - lower[0]) * (
        upper[1] - lower[1]
    )


def stream_profile(
    latency: int, jitter: int, reorder: int, mem_config: str
) -> Fraction:
    """Return the reference latency for the configured memory service."""
    reference = reference_profile()
    if not reference["latencies"][0] <= latency <= reference["latencies"][-1] or not (
        0 <= jitter <= 31
    ):
        raise ValueError(
            "interrupt profile covers DDR latency 1..160 and jitter 0..31; "
            "set STREAM_LIMIT_CYCLES for other memory settings"
        )
    curves = []
    for selected_jitter in (0, 31):
        key = f"jitter{selected_jitter}_reorder{int(bool(reorder))}"
        maxima = reference["profiles"][mem_config][key]
        if any(value is None for value in maxima):
            raise ValueError("interrupt latency calibration is incomplete")
        knots = list(zip(reference["latencies"], map(Fraction, maxima)))
        if len(knots) != 6:
            raise ValueError(
                "interrupt latency profile must contain all six latency knots"
            )
        curves.append((selected_jitter, _interpolate(latency, knots)))
    return _interpolate(jitter, curves)


def stream_limit(latency: int, jitter: int, reorder: int, mem_config: str) -> int:
    """Apply the fixed regression margin using exact arithmetic."""
    allowance = Fraction(7, 5) * stream_profile(latency, jitter, reorder, mem_config)
    return -(-allowance.numerator // allowance.denominator)
