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

"""Seeded operands and coverage accounting for directed cocotb cases."""

import os
import random
from collections import Counter
from collections.abc import Hashable, Iterable

import cocotb


class Bins:
    """Count each required transaction at acceptance and after observation."""

    def __init__(self, name: str, required: Iterable[Hashable]) -> None:
        """Keep directed noise and order independent of the original random tests."""
        self.name = name
        self.required = Counter(required)
        assert self.required
        self.accepted: Counter[Hashable] = Counter()
        self.checked: Counter[Hashable] = Counter()
        self.seed = int(os.environ.get("COCOTB_RANDOM_SEED") or "20261219", 0)
        self.rng = random.Random(self.seed)
        cocotb.log.info("boundary %s seed=%d", name, self.seed)

    def accept(self, key: Hashable) -> None:
        """Record a consumed input, including inactive controls."""
        self.accepted[key] += 1
        assert self.accepted[key] <= self.required[key], key

    def check(self, key: Hashable, actual: int, expected: int) -> None:
        """Compare one final observation and close an accepted transaction."""
        if os.environ.get("FROST_BOUNDARY_NEGATIVE") == self.name:
            actual ^= 1
        assert actual == expected, (self.name, key, hex(actual), hex(expected))
        self.checked[key] += 1
        assert self.checked[key] <= self.accepted[key], key

    def report(self) -> None:
        """Reject missing or extra observations, even for an empty pipeline."""
        assert self.accepted == self.required, self.required - self.accepted
        assert self.checked == self.required, self.required - self.checked
        cocotb.log.info(
            "boundary %s seed=%d bins=%d accepted=%d checked=%d",
            self.name,
            self.seed,
            len(self.required),
            self.accepted.total(),
            self.checked.total(),
        )


def masks(width: int) -> dict[str, int]:
    """Return active-bit patterns over the given body."""
    full = (1 << width) - 1
    even = sum(1 << i for i in range(0, width, 2))
    return {
        "off": 0,
        "on": full,
        "first": 1,
        "last": 1 << (width - 1),
        "even": even,
        "odd": full ^ even,
    }


def payloads(width: int, rng: random.Random) -> list[int]:
    """Opaque values including every one-hot bit and its inverse."""
    full = (1 << width) - 1
    repeated = rng.randrange(1, full)
    words = [0, full, repeated, repeated, repeated ^ full]
    for bit in range(width):
        words.extend([1 << bit, full ^ (1 << bit)])
    return words
