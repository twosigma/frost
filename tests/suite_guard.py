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

"""Check external suite presence, per-source execution and cross-tier assignments.

CI jobs fetch only the submodules they build against, so a job whose checkout
step skipped a suite must not pass by running zero tests.
"""

import argparse
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from functools import cache
import hashlib
import json
from pathlib import Path
import re
import subprocess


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


# Stock Sail, Spike and architectural signatures observe the full vtype CSR.
# Keep their RVV domain separate from the matrix instruction and state tests.
BASE_RVV_ARGS = tuple(
    f"-DFROST_VECTOR_ZVVM_{name}=0" for name in ("STATE", "TILE", "INT", "BF16")
)
X3_VECTOR_ARGS = ("-GVECTOR=1", "-GVLEN=256", "-GVECTOR_ADVERTISE=1", *BASE_RVV_ARGS)

ACT = "riscv-arch-test"
ISA = "riscv-tests"
MANIFEST = Path(__file__).with_name("architecture_manifest.json")
ARCH_APP = MANIFEST.resolve().parents[1] / "sw/apps/arch_test"


@dataclass(frozen=True)
class Outcome:
    """One program in one configuration. The filename alone is never a key."""

    suite: str
    pin: str
    family: str
    source: str
    environment: str
    tier: str
    width: int
    vlen: int
    shard: str
    reference: str
    outcome: str
    body: str
    reason: str

    @property
    def key(self) -> tuple[str, str, str, str]:
        """Identify one source in a specific environment and memory tier."""
        return self.suite, self.source, self.environment, self.tier


def check_pin(suite: str, checkout: Path) -> str:
    """Refuse a different checkout even when the number of sources is unchanged."""
    expected = json.loads(MANIFEST.read_text())[suite]["pin"]
    actual = subprocess.run(
        [
            "git",
            "-c",
            f"safe.directory={checkout}",
            "-C",
            str(checkout),
            "rev-parse",
            "HEAD",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if actual != expected:
        raise ValueError(f"{suite} pin {actual}, expected {expected}")
    return actual


def reference_id(path: Path) -> str:
    """Bind the recorded oracle to its repository location and bytes."""
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return f"{path.relative_to(ARCH_APP).as_posix()}@{digest}"


def expected_reference(kind: str, source: str) -> str:
    """Resolve the reviewed model independently of the runner's path selector."""
    if kind == "self":
        return f"self:isa/{source}"
    if kind == "none":
        return ""
    if kind == "x3":
        return reference_id(ARCH_APP / "target_reference.py")
    directory = {"spike": "references", "sail": "references_ddr"}[kind]
    name = source.replace("/src/", "/", 1).removesuffix(".S")
    return reference_id(ARCH_APP / directory / f"{name}.reference_output")


@cache
def inventory(suite: str) -> tuple[Outcome, ...]:
    """Expand the reviewed list without consulting discovery or the CI matrix."""
    spec = json.loads(MANIFEST.read_text())[suite]
    expected: list[Outcome] = []
    for group in spec["groups"]:
        family = group["family"]
        for source in group["sources"]:
            oracle = expected_reference(group["reference"], source)
            for profile in group["profiles"]:
                tier, environment = profile.split("/")
                expected.append(
                    Outcome(
                        suite,
                        spec["pin"],
                        family,
                        source,
                        environment,
                        tier,
                        64,
                        {"Zfa_H": 256, "Zvk": 128}.get(family, 0),
                        group.get("shard", ""),
                        oracle,
                        group["outcome"],
                        "",
                        group.get("reason", ""),
                    )
                )
    # Record the other tier even when a family has no job there. Missing
    # assignments cannot silently turn into exclusions without a reason.
    profiles = ("bram/m", "ddr/m") if suite == ACT else ("bram/p", "ddr/p", "ddr/v")
    assigned = {(c.source, f"{c.tier}/{c.environment}") for c in expected}
    for source, example in {c.source: c for c in expected}.items():
        for profile in profiles:
            if (source, profile) in assigned:
                continue
            reason = spec["excluded_profiles"].get(profile, {}).get(example.family)
            if not reason:
                raise ValueError(f"Missing {profile} assignment for {source}")
            tier, environment = profile.split("/")
            expected.append(
                replace(
                    example,
                    environment=environment,
                    tier=tier,
                    shard="",
                    reference="",
                    outcome="EXCLUDED",
                    reason=reason,
                )
            )
    if len({case.key for case in expected}) != len(expected):
        raise ValueError(f"Duplicate {suite} source and profile in manifest")
    if any(bool(case.reason) != (case.outcome != "PASS") for case in expected):
        raise ValueError(f"Every {suite} exclusion must have a specific reason")
    return tuple(expected)


def planned(
    suite: str, tier: str, environment: str, families: Iterable[str], shard: str = ""
) -> list[Outcome]:
    """Return the exact required source identities for this job and shard."""
    names = set(families)
    return [
        case
        for case in inventory(suite)
        if case.outcome != "EXCLUDED"
        and case.family in names
        and case.tier == tier
        and case.environment == environment
        and case.shard == shard
    ]


@cache
def last_testnums() -> dict[str, int]:
    """Independent final case numbers for all single, double and half programs."""
    numbers: dict[str, int] = json.loads(MANIFEST.read_text())[ISA]["last_testnum"]
    return numbers


def valid_body(case: Outcome) -> bool:
    """Require an observed result beyond the common UART epilogue."""
    if case.outcome != "PASS":
        return case.outcome == "SKIP" and not case.body
    if case.suite == ACT:
        changed = re.fullmatch(r"changed=([0-9]+)/([0-9]+)", case.body)
        return changed is not None and 0 < int(changed[1]) <= int(changed[2])
    match = re.fullmatch(r"TESTNUM=([0-9]+)", case.body)
    if not match:
        return False
    return valid_testnum(case.source, int(match[1]))


def valid_testnum(source: str, number: int) -> bool:
    """Require the last numbered FP case."""
    if source.split("/")[0] in {"rv64uf", "rv64ud", "rv64uzfh"}:
        return number == last_testnums().get(source)
    # simple only exercises the success path. wfi has a direct pass after WFI.
    return number > 0 or source in {"rv64ui/simple.S", "rv64si/wfi.S"}


def reconcile(expected: Iterable[Outcome], actual: Iterable[Outcome]) -> None:
    """Check multiplicity before comparing fields so duplicates cannot mask losses."""
    required = list(expected)
    seen = list(actual)
    required_keys = Counter(case.key for case in required)
    actual_keys = Counter(case.key for case in seen)
    if (
        not required
        or actual_keys != required_keys
        or any(n != 1 for n in required_keys.values())
    ):
        raise ValueError(
            f"Source inventory mismatch: missing {list((required_keys - actual_keys).items())[:5]}, unexpected or duplicate {list((actual_keys - required_keys).items())[:5]}"
        )
    by_key = {case.key: case for case in required}
    for case in seen:
        if replace(case, body="") != by_key[case.key]:
            raise ValueError(f"Unexpected outcome {case}, expected {by_key[case.key]}")
        if not valid_body(case):
            raise ValueError(
                f"Missing or incorrect body evidence for {case.key}: {case.body!r}"
            )


def write_outcomes(path: Path, rows: Iterable[Outcome]) -> None:
    """Write the actual records even on failure, for diagnostics."""
    path.write_text(
        "".join(json.dumps(asdict(case), sort_keys=True) + "\n" for case in rows)
    )


def reconcile_directory(directory: Path) -> None:
    """Check the complete union of both matrix jobs on a full CI run."""
    observed = [
        Outcome(**json.loads(line))
        for path in sorted(directory.rglob("*.jsonl"))
        for line in path.read_text().splitlines()
    ]
    all_cases = [case for suite in (ACT, ISA) for case in inventory(suite)]
    required = [case for case in all_cases if case.outcome != "EXCLUDED"]
    reconcile(required, observed)
    print(
        f"Reconciled {len(required)} architecture outcomes: {Counter(c.outcome for c in observed)}"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Audit the full architecture source inventory"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--reconcile", type=Path, help="Check the complete result directory"
    )
    group.add_argument(
        "--inventory",
        type=Path,
        help="Expand the expected manifest to JSONL, including exclusions",
    )
    args = parser.parse_args()
    if args.inventory:
        write_outcomes(
            args.inventory, (case for suite in (ACT, ISA) for case in inventory(suite))
        )
    else:
        reconcile_directory(args.reconcile)
