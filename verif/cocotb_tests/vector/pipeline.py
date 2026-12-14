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

"""Shared schedules and diagnostics for vector pipeline checks."""

from collections.abc import Iterator


class HalfFmaMinSubnormalRoundingError(AssertionError):
    """The single observed RNE difference for 0x0001 * 0xf003 + 0x0001."""


def issue_slots(count: int, latency: int) -> Iterator[int | None]:
    """Preserve every input in order, with isolated holes, gaps and a full drain."""
    for index in range(count):
        if index % 127 == 37:
            yield None
        elif index % 127 == 97:
            yield None
            yield None
        yield index
    for _ in range(latency + 2):
        yield None
