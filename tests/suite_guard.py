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

"""Make a suite from a submodule fail when its checkout is missing or it runs nothing.

CI jobs fetch only the submodules they build against, so a job whose checkout
step skipped a suite must not pass by running zero tests.
"""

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
