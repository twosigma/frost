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

"""Reject missing checkouts, empty runs and incomplete required file lists.

CI jobs fetch only the submodules they build against, so a job whose checkout
step skipped a suite must not pass by running zero tests.
"""

from collections import Counter
from collections.abc import Sequence
from pathlib import Path


def missing_checkout(suite: str, *required: Path) -> str | None:
    """Return an error message if any required file or directory is absent."""
    absent = [path for path in required if not path.exists()]
    if not absent:
        return None
    return (
        f"Error: the {suite} checkout is missing ({', '.join(map(str, absent))}); "
        "fetch the submodule with git submodule update --init --recursive"
    )


def no_tests_ran(suite: str, passed: int, failed: int) -> str | None:
    """Return an error message if no test passed or failed."""
    if passed + failed:
        return None
    return f"Error: no {suite} test ran, so nothing was checked"


def required_passes(
    suite: str, expected: Sequence[str], passed: Sequence[str]
) -> str | None:
    """Require exactly one pass for each named test in a nonempty selection."""
    if not expected or len(set(expected)) != len(expected):
        return f"Error: empty or duplicate {suite} selection: {list(expected)}"
    wanted, actual = Counter(expected), Counter(passed)
    if wanted != actual:
        return (
            f"Error: incomplete {suite} results: missing {list((wanted - actual).elements())}, "
            f"unexpected {list((actual - wanted).elements())}"
        )
    return None
