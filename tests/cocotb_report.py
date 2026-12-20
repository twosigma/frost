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

"""Validate the cocotb JUnit report for a single simulator invocation."""

import re
from pathlib import Path
from xml.etree import ElementTree


class OptionalCasesSkippedError(RuntimeError):
    """The simulator reported only explicitly optional cases, all skipped."""


def check_cocotb_report(
    path: Path,
    *test_filters: str | None,
    required: tuple[str, ...] = (),
    optional: tuple[str, ...] = (),
) -> int:
    """Require a passing, executed selection and return the number of passes."""
    try:
        report = ElementTree.parse(path)
    except (OSError, ElementTree.ParseError) as exc:
        raise RuntimeError(
            f"Simulator returned success without a valid fresh report: {path}"
        ) from exc
    if report.find(".//failure") is not None or report.find(".//error") is not None:
        raise RuntimeError(f"Simulator report contains failures: {path}")

    # cocotb searches the fully qualified test name. A skipped match cannot
    # satisfy the selection, even if an unrelated test passed.
    all_cases = report.findall(".//testcase")
    cases = [case for case in all_cases if case.find("skipped") is None]
    if required == ("test_real_program",) and len(all_cases) != len(cases):
        raise RuntimeError(f"{path}: skipped case in single real program report")
    if required:
        ran = [case.get("name", "") for case in cases]
        if sorted(ran) != sorted(required):
            raise RuntimeError(f"{path}: expected {required}, executed {ran}")
    passed = [
        ".".join(filter(None, (case.get("classname"), case.get("name"))))
        for case in cases
    ]
    if not passed:
        names = [case.get("name", "") for case in all_cases]
        if names and all(name in optional for name in names):
            raise OptionalCasesSkippedError(
                f"Skipped optional sessions: {', '.join(names)}"
            )
        raise RuntimeError(f"Simulator report has no executed tests: {path}")
    patterns = tuple(pattern for pattern in test_filters if pattern)
    if not any(
        all(re.search(pattern, name) for pattern in patterns) for name in passed
    ):
        raise RuntimeError(
            f"Simulator report has no executed tests matching {patterns!r}: {path}"
        )
    return len(passed)
