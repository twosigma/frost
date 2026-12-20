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

"""Coverage accounting and integer boundaries for directed cocotb streams."""

import random
from collections import Counter
from collections.abc import Hashable, Iterable

import cocotb


def integer_edges(width: int) -> list[int]:
    """Unsigned encodings of extrema, alternating bits and power-of-two neighbors."""
    mask = (1 << width) - 1
    values = {0, mask, mask - 1, mask // 3, 2 * (mask // 3)}
    for bit in range(width):
        values.update((1 << bit) + delta for delta in (-1, 0, 1))
    values.add((1 << (width - 1)) - 2)
    return sorted(values)


class CheckedBins:
    """Require every planned occurrence to be accepted and independently checked."""

    def __init__(self, name: str, required: Iterable[Hashable]) -> None:
        """Count multiplicities so a repeated hit cannot cover a missing case."""
        self.name = name
        self.required = Counter(required)
        assert self.required
        self.accepted: Counter[Hashable] = Counter()
        self.compared: Counter[Hashable] = Counter()
        self.rng = random.Random(cocotb.RANDOM_SEED)
        cocotb.log.info("%s seed=%s", name, cocotb.RANDOM_SEED)

    def accept(self, key: Hashable) -> None:
        """Record a transfer at the DUT boundary, including later killed work."""
        self.accepted[key] += 1
        assert self.accepted[key] <= self.required[key], (self.name, key)

    def check(self, key: Hashable, actual: object, expected: object) -> None:
        """Credit a matching observation once, after the other side effects pass."""
        assert actual == expected, (self.name, key, actual, expected)
        self.compared[key] += 1
        assert self.compared[key] <= self.accepted[key], (self.name, key)

    def finish(self) -> None:
        """Reject holes in either set even when aggregate activity is high."""
        assert self.accepted == self.required, self.required - self.accepted
        assert self.compared == self.required, self.required - self.compared
        cocotb.log.info(
            "%s coverage seed=%s bins=%d accepted=%d checked=%d",
            self.name,
            cocotb.RANDOM_SEED,
            len(self.required),
            self.accepted.total(),
            self.compared.total(),
        )
