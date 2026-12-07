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

"""String correctness partitions and their regular CI execution allowances."""

from dataclasses import dataclass
import json
from pathlib import Path


SHARD_FILE = Path(__file__).with_name("fixtures") / "vector_string_shards.json"
STRING_SIM_THREADS = 4


@dataclass(frozen=True)
class StringShard:
    """One routine, length range and optional prefix source/direction subset."""

    name: str
    section: int
    first: int
    last: int
    prefix_ops: int
    direction: int
    sources: int
    align_first: int
    align_last: int
    max_cycles: int
    allowance_seconds: int

    @property
    def cflags(self) -> str:
        """Select a case subset without changing any library implementation."""
        values = {
            "SECTION": self.section,
            "FIRST": self.first,
            "LAST": self.last,
            "PREFIX_OPS": self.prefix_ops,
            "CMP_DIR": self.direction,
            "PREFIX_SOURCES": self.sources,
            "ALIGN_FIRST": self.align_first,
            "ALIGN_LAST": self.align_last,
        }
        return "-DVT_QUICK " + " ".join(
            f"-DVEC_STRING_{name}={value}" for name, value in values.items()
        )

    def test_name(self, width: int) -> str:
        """Return the registry name for one architectural vector length."""
        return f"vec_string_{self.name}_v{width}"


_data = json.loads(SHARD_FILE.read_text())
if _data["schema_version"] != 1:
    raise ValueError("unsupported string shard schema")
STRING_SHARDS = tuple(StringShard(**row) for row in _data["shards"])
if len({part.name for part in STRING_SHARDS}) != len(STRING_SHARDS):
    raise ValueError("duplicate string shard name")


def ci_groups() -> tuple[tuple[StringShard, ...], ...]:
    """Fit all three widths plus setup within the ordinary job budget."""
    groups: list[list[StringShard]] = []
    totals: list[int] = []
    for part in sorted(STRING_SHARDS, key=lambda p: (-p.allowance_seconds, p.name)):
        charge = 3 * part.allowance_seconds
        if charge > 9300:
            raise ValueError(f"string shard allowance is too large: {part.name}")
        for index, total in enumerate(totals):
            if total + charge <= 9300:
                groups[index].append(part)
                totals[index] += charge
                break
        else:
            groups.append([part])
            totals.append(charge)
    return tuple(tuple(group) for group in groups)


STRING_CI_GROUPS = ci_groups()
STRING_CI_NAMES = tuple(
    f"Vector strings {index:03d}" for index in range(1, len(STRING_CI_GROUPS) + 1)
)
