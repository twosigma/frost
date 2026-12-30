#!/usr/bin/env python3
# Copyright (c) 2026 John Goodacre.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Validate sw/apps/rvy_directed/expected/references.json offline."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

SUITE_DIR = Path(__file__).resolve().parent
HARDWARE_PROFILES: dict[str, str] = {
    "rvy0": "rvy0",
    "purecap": "purecap",
    "hybrid": "hybrid",
    "hybridcap": "hybrid",
}
INCLUDE_RE = re.compile(r'^\s*#include\s+"([^"]+)"', re.M)
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
CHECK_PREFIXES = ("  PASS: ", "  FAIL: ")
LINKER_SCRIPT = "link_rvy_directed.ld"
PROGRAM_CHECKS_ONLY = frozenset(
    {"tests/vector/vec_tile.S", "tests/vector/h_vec_tile.S"}
)
SOURCE_DERIVED_REFS = frozenset(
    {
        "tests/vector/h_vec_seg.S",
        "tests/vector/vec_seg.S",
        "tests/purecap/capmem.S",
        "tests/purecap/traps.S",
    }
)
SOURCE_DERIVED_RULED = frozenset(
    {"tests/csr/csr_pmm.S", "tests/vector/h_vec_seg.S", "tests/vector/vec_seg.S"}
)


def parse_manifest(
    suite: Path = SUITE_DIR,
) -> tuple[dict[str, list[str]], dict[str, set[str]], dict[str, set[str]]]:
    """Return (by_profile, ruled_profiles, ruled_console_profiles) from MANIFEST."""
    by_profile: dict[str, list[str]] = {}
    ruled_profiles: dict[str, set[str]] = {}
    ruled_consoles: dict[str, set[str]] = {}
    for line in (suite / "tests/MANIFEST").read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        if len(fields) not in (2, 4):
            raise ValueError(f"bad MANIFEST line: {line}")
        profiles = fields[1].split(",")
        for profile in profiles:
            by_profile.setdefault(profile, []).append(fields[0])
        if len(fields) == 4:
            if fields[2] != "RULED":
                raise ValueError(f"bad ruling declaration: {line}")
            ruled_profiles[fields[0]] = set(profiles)
            if fields[3] == "CONSOLE":
                ruled_consoles[fields[0]] = set(profiles)
            elif fields[3].startswith("CONSOLE="):
                named = set(fields[3].split("=", 1)[1].split(","))
                if not named or not named <= set(profiles):
                    raise ValueError(f"bad CONSOLE profile list: {line}")
                ruled_consoles[fields[0]] = named
            else:
                raise ValueError(f"bad ruling declaration: {line}")
    return by_profile, ruled_profiles, ruled_consoles


def sha256_file(path: Path) -> str:
    """Return lowercase hex SHA-256 of a file."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def collect_program_inputs(suite: Path, source: str) -> list[str]:
    """Return sorted companion input files (includes and sibling .c) of source."""
    seen: set[Path] = set()
    source_path = (suite / source).resolve()
    stack = [source_path]
    suite_resolved = suite.resolve()
    while stack:
        current = stack.pop()
        text = current.read_text(encoding="utf-8")
        for inc in INCLUDE_RE.findall(text):
            candidates = [current.parent / inc, suite_resolved / inc]
            target = next((c.resolve() for c in candidates if c.is_file()), None)
            if target is None:
                raise ValueError(f"{source}: missing included file {inc}")
            if target == source_path or target in seen:
                continue
            target.relative_to(suite_resolved)
            seen.add(target)
            stack.append(target)
    sibling_c = source_path.with_suffix(".c")
    if sibling_c.is_file():
        seen.add(sibling_c.resolve())
    return sorted(str(p.relative_to(suite_resolved)) for p in seen)


def expected_vlen(suite: Path, source: str) -> int | None:
    """Return the VLEN a program targets, or None for non-vector programs."""
    if not source.startswith("tests/vector/"):
        return None
    text = (suite / source).read_text(encoding="utf-8")
    defined = [
        int(line.split()[2])
        for line in text.splitlines()
        if line.startswith("#define VEC_VLEN ")
    ]
    return defined[0] if defined else 256


def parse_profile_build_flags(suite: Path, profile: str) -> dict[str, str]:
    """Extract the profile's ARCH, ABI, PDEF and base Make flags from Makefile."""
    lines = (suite / "Makefile").read_text(encoding="utf-8").splitlines()
    in_profile = False
    flags: dict[str, str] = {}
    for raw in lines:
        line = raw.strip()
        if line == f"ifeq ($(PROFILE),{profile})" or line == (
            f"else ifeq ($(PROFILE),{profile})"
        ):
            in_profile = True
            continue
        if in_profile and (line.startswith("else") or line == "endif"):
            in_profile = False
            continue
        if in_profile:
            for key in ("ARCH", "ABI", "PDEF"):
                match = re.match(rf"^{key}\s*:=\s*(.+)$", line)
                if match:
                    flags[key.lower()] = match.group(1).strip()
        for key in ("ASFLAGS", "CFLAGS", "LDFLAGS"):
            match = re.match(rf"^{key}\s*:=\s*(.+)$", line)
            if match:
                flags[key.lower()] = match.group(1).strip()
    missing = {"arch", "abi", "pdef", "asflags", "cflags", "ldflags"} - set(flags)
    if missing:
        raise ValueError(
            f"Makefile missing build flag(s) for {profile}: {sorted(missing)}"
        )
    return flags


def reference_provenance(source: str) -> str:
    """Return provenance for expected/<profile>/<program>.console."""
    if source in PROGRAM_CHECKS_ONLY:
        return "program_checks"
    if source in SOURCE_DERIVED_REFS:
        return "source_derived"
    return "reference_model"


def ruled_provenance(source: str) -> str:
    """Return provenance for expected/ruled/<program>.console."""
    return "source_derived" if source in SOURCE_DERIVED_RULED else "ruled_console"


def console_summary(
    path: Path, rel_path: str, *, provenance: str | None = None
) -> dict[str, Any]:
    """Return digest, structure and verdict metadata for one console file."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if len(lines) < 3:
        raise ValueError(f"{rel_path}: expected at least 3 lines, got {len(lines)}")
    checks = sum(1 for line in lines[1:-1] if line.startswith(CHECK_PREFIXES))
    if checks < 1:
        raise ValueError(f"{rel_path}: reference console has no check lines")
    if lines[-1] not in ("<<PASS>>", "<<FAIL>>"):
        raise ValueError(f"{rel_path}: invalid verdict {lines[-1]!r}")
    summary: dict[str, Any] = {
        "path": rel_path,
        "sha256": sha256_file(path),
        "lines": len(lines),
        "checks": checks,
        "banner": lines[0],
        "verdict": lines[-1],
    }
    if provenance is not None:
        summary["provenance"] = provenance
    return summary


def build_records(suite: Path = SUITE_DIR) -> dict[str, Any]:
    """Build expected/references.json records from the suite tree."""
    by_profile, _, ruled_consoles = parse_manifest(suite)
    linker_sha = sha256_file(suite / LINKER_SCRIPT)
    makefile_sha = sha256_file(suite / "Makefile")
    entries: dict[str, Any] = {}
    for profile, sources in sorted(by_profile.items()):
        build_flags = parse_profile_build_flags(suite, profile)
        for source in sorted(sources):
            stem = Path(source).stem
            ref_rel = f"expected/{profile}/{stem}.console"
            ruled_rel: str | None = None
            if profile in ruled_consoles.get(source, set()):
                ruled_rel = f"expected/ruled/{stem}.console"
            ref_prov = reference_provenance(source)
            entries[f"{profile}:{source}"] = {
                "profile": profile,
                "hardware_profile": HARDWARE_PROFILES[profile],
                "source": source,
                "source_sha256": sha256_file(suite / source),
                "includes_sha256": {
                    rel: sha256_file(suite / rel)
                    for rel in collect_program_inputs(suite, source)
                },
                "linker_script": LINKER_SCRIPT,
                "linker_script_sha256": linker_sha,
                "makefile_sha256": makefile_sha,
                "build_flags": build_flags,
                "vlen": expected_vlen(suite, source),
                "provenance": ref_prov,
                "elf_sha256": None,
                "model_rev": None,
                "instruction_count": None,
                "reference": console_summary(
                    suite / ref_rel, ref_rel, provenance=ref_prov
                ),
                "ruled_console": (
                    None
                    if ruled_rel is None
                    else console_summary(
                        suite / ruled_rel,
                        ruled_rel,
                        provenance=ruled_provenance(source),
                    )
                ),
            }
    return {"schema": 1, "entries": entries}


def validate_record(
    suite: Path,
    profile: str,
    source: str,
    *,
    expected_hw_profile: str | None = None,
    expected_console_path: str | None = None,
    records: dict[str, Any] | None = None,
    manifest_data: tuple[dict[str, list[str]], dict[str, set[str]], dict[str, set[str]]]
    | None = None,
) -> str:
    """Validate one entry of references.json and return its canonical console path."""
    if records is None:
        records = json.loads(
            (suite / "expected/references.json").read_text(encoding="utf-8")
        )
    if records.get("schema") != 1:
        raise ValueError(f"unsupported references schema: {records.get('schema')!r}")
    entries = records.get("entries")
    if not isinstance(entries, dict):
        raise ValueError("references.json entries must be an object")

    key = f"{profile}:{source}"
    if key not in entries:
        raise ValueError(f"missing reference record for {key}")
    rec = entries[key]
    if rec.get("profile") != profile or rec.get("source") != source:
        raise ValueError(f"{key}: profile/source record mismatch")
    want_hw = HARDWARE_PROFILES.get(profile)
    if want_hw is None or rec.get("hardware_profile") != want_hw:
        raise ValueError(f"{key}: hardware_profile mismatch")
    if expected_hw_profile is not None and rec.get("hardware_profile") != (
        expected_hw_profile
    ):
        raise ValueError(
            f"{key}: hardware_profile '{rec.get('hardware_profile')}' "
            f"does not match build '{expected_hw_profile}'"
        )
    if rec.get("vlen") != expected_vlen(suite, source):
        raise ValueError(f"{key}: vlen mismatch")
    want_prov = reference_provenance(source)
    if rec.get("provenance") != want_prov:
        raise ValueError(f"{key}: provenance mismatch")
    elf_sha = rec.get("elf_sha256")
    if elf_sha is not None and not (
        isinstance(elf_sha, str) and HEX64_RE.match(elf_sha)
    ):
        raise ValueError(f"{key}: invalid elf_sha256")
    model_rev = rec.get("model_rev")
    if model_rev is not None and not (isinstance(model_rev, str) and model_rev):
        raise ValueError(f"{key}: invalid model_rev")
    insn_count = rec.get("instruction_count")
    if insn_count is not None and not (type(insn_count) is int and insn_count > 0):
        raise ValueError(f"{key}: invalid instruction_count")
    if rec.get("source_sha256") != sha256_file(suite / source):
        raise ValueError(f"{key}: stale source_sha256")
    actual_includes = {
        rel: sha256_file(suite / rel) for rel in collect_program_inputs(suite, source)
    }
    if rec.get("includes_sha256") != actual_includes:
        raise ValueError(f"{key}: stale includes_sha256")
    if rec.get("linker_script") != LINKER_SCRIPT or rec.get(
        "linker_script_sha256"
    ) != sha256_file(suite / LINKER_SCRIPT):
        raise ValueError(f"{key}: stale linker_script_sha256")
    if rec.get("makefile_sha256") != sha256_file(suite / "Makefile"):
        raise ValueError(f"{key}: stale makefile_sha256")
    if rec.get("build_flags") != parse_profile_build_flags(suite, profile):
        raise ValueError(f"{key}: stale build_flags")

    if manifest_data is None:
        manifest_data = parse_manifest(suite)
    _, _, ruled_consoles = manifest_data
    stem = Path(source).stem
    ref_rel = f"expected/{profile}/{stem}.console"
    ref_path = suite / ref_rel
    if not ref_path.is_file():
        raise ValueError(f"{key}: missing reference console {ref_rel}")
    actual_ref = console_summary(ref_path, ref_rel, provenance=want_prov)
    if rec.get("reference") != actual_ref:
        raise ValueError(f"{key}: reference console record mismatch for {ref_rel}")

    wants_ruled = profile in ruled_consoles.get(source, set())
    if wants_ruled:
        ruled_rel = f"expected/ruled/{stem}.console"
        ruled_path = suite / ruled_rel
        if not ruled_path.is_file():
            raise ValueError(f"{key}: missing required ruled console {ruled_rel}")
        actual_ruled = console_summary(
            ruled_path, ruled_rel, provenance=ruled_provenance(source)
        )
        if rec.get("ruled_console") != actual_ruled:
            raise ValueError(f"{key}: ruled console record mismatch for {ruled_rel}")
        if actual_ruled["banner"] != actual_ref["banner"]:
            raise ValueError(f"{key}: ruled banner differs from reference banner")
        if (
            ruled_path.read_text(encoding="utf-8").splitlines()
            == ref_path.read_text(encoding="utf-8").splitlines()
        ):
            raise ValueError(f"{key}: ruled console equals reference console")
        canonical = f"sw/apps/rvy_directed/{ruled_rel}"
    else:
        if rec.get("ruled_console") is not None:
            raise ValueError(f"{key}: unexpected ruled_console record")
        canonical = f"sw/apps/rvy_directed/{ref_rel}"

    if expected_console_path is not None and expected_console_path != canonical:
        raise ValueError(
            f"{key}: console path '{expected_console_path}' does not match '{canonical}'"
        )
    return canonical


def validate_all(suite: Path = SUITE_DIR) -> None:
    """Validate every record in expected/references.json against MANIFEST and disk."""
    records = json.loads(
        (suite / "expected/references.json").read_text(encoding="utf-8")
    )
    if records.get("schema") != 1:
        raise ValueError(f"unsupported references schema: {records.get('schema')!r}")
    entries = records.get("entries")
    if not isinstance(entries, dict):
        raise ValueError("references.json entries must be an object")

    manifest_data = parse_manifest(suite)
    by_profile, ruled_profiles, _ = manifest_data
    expected_keys = {
        f"{profile}:{source}"
        for profile, sources in by_profile.items()
        for source in sources
    }
    if set(entries) != expected_keys:
        missing = sorted(expected_keys - set(entries))
        extra = sorted(set(entries) - expected_keys)
        raise ValueError(
            f"references.json key mismatch: missing={missing[:3]} extra={extra[:3]}"
        )
    for source in ruled_profiles:
        txt = suite / f"expected/ruled/{Path(source).stem}.txt"
        if not txt.is_file():
            raise ValueError(f"missing ruling text: {txt.relative_to(suite)}")
    for key in sorted(entries):
        profile, source = key.split(":", 1)
        validate_record(
            suite,
            profile,
            source,
            records=records,
            manifest_data=manifest_data,
        )
