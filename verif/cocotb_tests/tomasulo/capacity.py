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

"""Directed offers for the standalone two-slot Tomasulo benches."""

from collections.abc import Iterator, Sequence
from typing import Any, NamedTuple


class Offer(NamedTuple):
    """Release entries first, then offer both indicated ROB tags on one edge."""

    first: int | None
    second: int | None
    admitted: tuple[int, ...]
    release: int = 0

    def check_inputs(self, first: Any, second: Any, fire: Any, fire_2: Any) -> None:
        """Check both presented valids and the admission decision before the edge."""
        # All three request types pack valid at the MSB. An undriven
        # request would look just like a rejection in the state checks.
        for tag, request, enable in (
            (self.first, first, fire),
            (self.second, second, fire_2),
        ):
            assert int(request.value) >> (len(request) - 1) == (tag is not None), self
            assert bool(enable.value) == (tag in self.admitted), self


def capacity_offers(depth: int) -> Iterator[Offer]:
    """Specify admission independently of the DUT's flags and allocation enables."""
    for tag in range(0, depth - 2, 2):
        yield Offer(tag, tag + 1, (tag, tag + 1))
    yield Offer(depth - 2, None, (depth - 2,))
    # One vacancy, then no vacancies. Never recycle a rejected tag.
    yield Offer(depth - 1, depth, (depth - 1,))
    yield Offer(depth + 1, None, ())
    yield Offer(None, depth + 2, ())
    yield Offer(depth + 3, depth + 4, ())
    # Refill the last vacancy from either port and the last two as a pair.
    yield Offer(None, depth + 5, (depth + 5,), release=1)
    yield Offer(depth + 6, None, (depth + 6,), release=1)
    yield Offer(depth + 7, depth + 8, (depth + 7, depth + 8), release=2)


def check_capacity(
    port: Any,
    entries: Sequence[Any],
    valid: Any,
    tags: Any,
    *,
    window: int | None = None,
) -> None:
    """Compare live owners including multiplicity, then check status separately.

    A store still occupies ring space between write acknowledgment and head
    advancement. The other benches can use their live count directly.
    """
    expected = sorted(entry.rob_tag for entry in entries if entry.valid)
    mask = int(valid.value)
    actual = sorted(
        int(tags[row].value) for row in range(len(entries)) if mask & (1 << row)
    )
    assert actual == expected, f"resident tags {actual}, expected {expected}"
    count = len(expected)
    occupied = count if window is None else window
    assert count <= occupied <= len(entries)
    assert (port.count, port.empty) == (count, count == 0)
    assert (port.full, port.full_for_2) == (
        occupied == len(entries),
        occupied >= len(entries) - 1,
    )
