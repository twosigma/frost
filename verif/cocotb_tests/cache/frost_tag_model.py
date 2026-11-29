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

#    Copyright (c) 2026 John Goodacre.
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

"""Behavioural reference for the capability tags of main memory.

One tag per 16-byte granule of the usable part of main memory, as the home's
memory line port sees them. A line write-back replaces the tags of its line
with the tags it carries; a write-back of data that is not a capability,
which is how a DMA or device write reaches the port, carries none and so
clears them. A reset clears every tag. The top of main memory (1/128 of it) holds no
tags and cannot be named.
"""


class TagModel:
    """Per-granule tags of main memory, by order of acceptance at the port."""

    def __init__(
        self, base: int, log2_bytes: int, line_bytes: int = 64, pos_bits: int = 7
    ) -> None:
        """Describe main memory [base, base + 2**log2_bytes).

        A tag line holds the tags of 2**pos_bits memory lines: 128 in every
        build, fewer in the reduced configurations the proofs use.
        """
        self.base = base
        self.size = 1 << log2_bytes
        self.line_bytes = line_bytes
        self.granules = line_bytes // 16
        self.per_line = 1 << pos_bits
        self.table_bytes = self.size >> pos_bits
        self.usable_limit = base + self.size - self.table_bytes
        self.tags: dict[int, int] = {}

    def reset(self) -> None:
        """Clear every tag."""
        self.tags.clear()

    def usable(self, addr: int) -> bool:
        """Whether a line address is main memory outside the tag table."""
        return self.base <= addr < self.usable_limit

    def in_table(self, addr: int) -> bool:
        """Whether a line address is inside the tag table."""
        return self.usable_limit <= addr < self.base + self.size

    def granule(self, addr: int) -> int:
        """Index of the first granule of a line."""
        return (addr - self.base) // 16

    def write_line(self, addr: int, ctag: int) -> None:
        """Record a line write-back with one tag bit per granule."""
        assert self.usable(addr) and addr % self.line_bytes == 0
        first = self.granule(addr)
        for g in range(self.granules):
            if (ctag >> g) & 1:
                self.tags[first + g] = 1
            else:
                self.tags.pop(first + g, None)

    def read_line(self, addr: int) -> int:
        """Return the tags of a line, one bit per granule."""
        assert self.usable(addr) and addr % self.line_bytes == 0
        first = self.granule(addr)
        return sum(self.tags.get(first + g, 0) << g for g in range(self.granules))

    def tag_line_index(self, addr: int) -> int:
        """Index of the tag line that holds a line's tags."""
        return (addr - self.base) // self.line_bytes // self.per_line

    def tag_line_addr(self, index: int) -> int:
        """Address of a tag line in the table."""
        return self.usable_limit + index * self.line_bytes

    def tag_line_set(self, index: int) -> bool:
        """Whether any tag covered by a tag line is set."""
        first = index * self.per_line * self.granules
        count = self.per_line * self.granules
        return any(self.tags.get(first + g, 0) for g in range(count))
