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
from decimal import Decimal
import json
from pathlib import Path

from ci_formal import parallel_plan_seconds
from real_program_limits import REAL_PROGRAM_PARALLEL_FACTOR

SHARD_FILE = Path(__file__).with_name("fixtures") / "vector_string_shards.json"
STRING_SIM_THREADS = 1
STRING_WORKERS = 4
# Reserve 600 seconds for setup and 100 seconds of margin in the 10,000 s plan.
STRING_EXECUTION_SECONDS = 9300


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
    """Place each piece in the first job that can run all three widths."""
    groups: list[list[StringShard]] = []
    costs: list[list[Decimal]] = []
    for part in sorted(STRING_SHARDS, key=lambda p: (-p.allowance_seconds, p.name)):
        # The three VLEN cases have equal allowances and run independently.
        charges = [part.allowance_seconds * REAL_PROGRAM_PARALLEL_FACTOR] * 3
        if parallel_plan_seconds(charges, STRING_WORKERS) > STRING_EXECUTION_SECONDS:
            raise ValueError(f"string shard allowance is too large: {part.name}")
        for group, cases in zip(groups, costs, strict=True):
            bound = parallel_plan_seconds(cases + charges, STRING_WORKERS)
            if bound <= STRING_EXECUTION_SECONDS:
                group.append(part)
                cases.extend(charges)
                break
        else:
            groups.append([part])
            costs.append(charges)
    return tuple(tuple(group) for group in groups)


STRING_CI_GROUPS = ci_groups()
STRING_CI_NAMES = tuple(
    f"Vector strings {index:03d}" for index in range(1, len(STRING_CI_GROUPS) + 1)
)
