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

"""Check a single test_capacity_rejection_and_recovery transcript from stdin."""

import argparse
import re
import sys

UNITS = {"load_queue": "LQ", "reservation_station": "RS", "store_queue": "SQ"}


def check_warnings(unit: str, log: str) -> None:
    """Require the expected warning counts from the selected standalone DUT."""
    if unit == "reservation_station":
        expected = {
            "RS: dispatch attempted when full": 2,
            "RS: slot-2 dispatch attempted when full_for_2 (and slot-1 firing)": 1,
        }
    else:
        prefix = UNITS[unit]
        expected = {
            f"{prefix}: allocation attempted when full": 2,
            f"{prefix}: slot-2 alloc attempted alone when full": 1,
            f"{prefix}: slot-2 alloc offered with full_for_2 set and slot-1 valid": 2,
        }
    # Only these diagnostics count. Ignore unrelated warnings and source line moves.
    for message, count in expected.items():
        pattern = rf"%Warning: (?:\S*/)?{unit}\.sv:\d+: .*?: {re.escape(message)}$"
        observed = len(re.findall(pattern, log, re.MULTILINE))
        assert observed == count, (
            f"{message} appeared {observed} times, expected {count}"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("unit", choices=UNITS)
    args = parser.parse_args()
    check_warnings(args.unit, sys.stdin.read())
    print(f"{args.unit} capacity warnings matched")
