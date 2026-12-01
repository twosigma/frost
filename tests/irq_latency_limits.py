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

The reference keeps fixed calibration peaks across startup seeds and all lower
latency, jitter and reorder settings. An upper hull in latency bridges phase
dips between peaks. The final allowance is 40%, rounded up.
"""

from fractions import Fraction
from functools import cache
import json
from pathlib import Path
from typing import Any

PROFILE_PATH = Path(__file__).with_name("fixtures") / "irq_take_latency_profile.json"


@cache
def reference_profile() -> dict[str, Any]:
    """Build the envelope from committed measurements, never the current run."""
    reference = json.loads(PROFILE_PATH.read_text())
    peaks = monotone_envelope(reference["measurements"], reference["latencies"])
    reference["profiles"] = {
        mode: {
            key: latency_upper_hull(reference["latencies"], values)
            for key, values in curves.items()
        }
        for mode, curves in peaks.items()
    }
    return reference


def monotone_envelope(
    measurements: dict[str, Any], latencies: list[int]
) -> dict[str, dict[str, list[int]]]:
    """Take the coordinatewise cumulative maximum across startup seeds."""
    profiles = {}
    for mode in ("bram", "ddr"):
        curves: dict[str, list[int]] = {
            f"jitter{jitter}_reorder{reorder}": []
            for jitter in (0, 31)
            for reorder in (0, 1)
        }
        for index in range(len(latencies)):
            for jitter in (0, 31):
                for reorder in (0, 1):
                    key = f"jitter{jitter}_reorder{reorder}"
                    observed = []
                    for sample in measurements.values():
                        values = sample[mode][key]
                        if len(values) != len(latencies):
                            raise ValueError("interrupt calibration knot count differs")
                        value = values[index]
                        if value is not None:
                            if type(value) is not int or value <= 0:
                                raise ValueError(
                                    "interrupt measurements must be positive cycles"
                                )
                            observed.append(value)
                    if len(observed) < 3:
                        raise ValueError(
                            "each interrupt knot needs at least three startup seeds"
                        )
                    maximum = max(observed)
                    if index:
                        maximum = max(maximum, curves[key][index - 1])
                    if jitter:
                        maximum = max(
                            maximum, curves[f"jitter0_reorder{reorder}"][index]
                        )
                    if reorder:
                        maximum = max(
                            maximum, curves[f"jitter{jitter}_reorder0"][index]
                        )
                    curves[key].append(maximum)
        profiles[mode] = curves
    return profiles


def latency_upper_hull(latencies: list[int], maxima: list[int]) -> list[int]:
    """Round up the smallest concave curve above the monotone knot values."""
    hull: list[tuple[int, int]] = []
    for x, y in zip(latencies, maxima):
        while len(hull) >= 2:
            x0, y0 = hull[-2]
            x1, y1 = hull[-1]
            if (y1 - y0) * (x - x1) > (y - y1) * (x1 - x0):
                break
            hull.pop()
        hull.append((x, y))
    knots = [(x, Fraction(y)) for x, y in hull]
    values = [_interpolate(x, knots) for x in latencies]
    return [-(-value.numerator // value.denominator) for value in values]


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
