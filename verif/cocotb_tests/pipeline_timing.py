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

"""Cycle references for fixed-latency pipelines with no stalls."""

from collections.abc import Iterator


def pulse_train(depth: int) -> Iterator[list[int | None]]:
    """Yield post-edge input indices, newest first, with None for bubbles.

    Slot zero drives the next launch. All other slots come from the previous
    edge. Isolate one pulse before the burst and drain past the last result.
    """
    slots: list[int | None] = [None] * depth
    gap = [None] * (depth + 1)
    for launch in (None, 0, *gap, 1, 2, 3, *gap):
        slots = [launch, *slots[:-1]]
        yield slots


def check_valid(name: str, cycle: int, actual: int, slots: list[int | None]) -> None:
    """Identify the first stage with a missing or unexpected valid bit."""
    for stage, item in enumerate(slots):
        got = (actual >> stage) & 1
        want = int(item is not None)
        assert got == want, (
            f"{name} cycle {cycle} stage {stage} valid {got}, expected {want}"
        )
    assert actual >> len(slots) == 0, (name, cycle, actual, slots)
