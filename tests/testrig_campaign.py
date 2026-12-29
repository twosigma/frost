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

"""Replay seeded mixed vector, scalar and memory programs against Sail."""

import argparse
import importlib
import os
import sys
from pathlib import Path

import test_testrig

vector_campaign = importlib.import_module("testrig.vector_campaign")


def main(argv: list[str] | None = None) -> int:
    """Generate a corpus and replay it with the standard TestRIG vector profile."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--vlen", type=int, choices=test_testrig.vector.VECTOR_LENGTHS, required=True
    )
    parser.add_argument(
        "--seed", type=int, required=True, help="program generator seed"
    )
    parser.add_argument(
        "--memory",
        choices=vector_campaign.MEMORY,
        default="ddr",
        help="memory tier for data addresses (default: ddr)",
    )
    parser.add_argument(
        "--tests",
        type=test_testrig.positive_count,
        default=64,
        help="number of traces (default: 64)",
    )
    parser.add_argument(
        "--groups",
        type=test_testrig.positive_count,
        default=len(vector_campaign.STRANDS),
        help="instruction groups per trace (default: one per family)",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        required=True,
        help="output directory for the corpus, coverage and logs",
    )
    parser.add_argument(
        "--startup-timeout", type=test_testrig.positive_count, default=3600
    )
    parser.add_argument("--continue-on-fail", action="store_true")
    args = parser.parse_args(argv)
    work_dir = args.log_dir.resolve()
    traces = work_dir / "inputs"
    try:
        vector_campaign.write_tests(
            traces, args.tests, args.seed, args.vlen, args.memory, args.groups
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(
        f"Wrote {args.tests} traces with {args.groups} groups each "
        f"at VLEN {args.vlen} in {args.memory} from seed {args.seed}",
        flush=True,
    )

    command = [
        "--trace-dir",
        str(traces),
        "--vlen",
        str(args.vlen),
        "--arch",
        test_testrig.vector.ARCHITECTURE,
        "--log-dir",
        str(work_dir),
        "--save-dir",
        str(work_dir / "failures"),
        "--startup-timeout",
        str(args.startup_timeout),
    ]
    if args.continue_on_fail:
        command.append("--continue-on-fail")
    arguments = test_testrig.parse_arguments(command)
    coverage_key = "FROST_TESTRIG_COVERAGE_FILE"
    original_coverage = os.environ.get(coverage_key)
    os.environ[coverage_key] = str(work_dir / "execution_coverage.json")
    try:
        return test_testrig.run(arguments)
    finally:
        if original_coverage is None:
            os.environ.pop(coverage_key, None)
        else:
            os.environ[coverage_key] = original_coverage


if __name__ == "__main__":
    sys.exit(main())
