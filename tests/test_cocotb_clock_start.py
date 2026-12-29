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

"""Require review of direct cocotb clock construction."""

import ast
from collections import Counter
from pathlib import Path

BENCHES = Path(__file__).resolve().parents[1] / "verif" / "cocotb_tests"
ALLOWLIST = Path(__file__).with_name("cocotb_clock_allowlist.txt")


def _clock_calls(source: str) -> int:
    return sum(
        isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "Clock")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "Clock")
        )
        for node in ast.walk(ast.parse(source))
    )


def test_direct_clock_calls_are_allowlisted() -> None:
    """Flag direct clocks that bypass the common startup helper."""
    allowed: Counter[str] = Counter()
    for line in ALLOWLIST.read_text().splitlines():
        if line and not line.startswith("#"):
            allowed_path, allowed_count = line.split()
            allowed[allowed_path] = int(allowed_count)

    actual: Counter[str] = Counter()
    for path in BENCHES.rglob("*.py"):
        source = path.read_text()
        if "Clock" in source and (count := _clock_calls(source)):
            actual[path.relative_to(BENCHES).as_posix()] = count

    added = actual - allowed
    removed = allowed - actual
    assert not (added or removed), (
        "Use start_clock_low for clock startup or record direct clock calls "
        f"in {ALLOWLIST.name} when a bench needs its own sequence. "
        f"Added {dict(added)}, removed {dict(removed)}"
    )
