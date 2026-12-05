#!/usr/bin/env python3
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

"""Audit the completed five-run capture session and isolate unavailable duty evidence.

This records acceptance of nonperiodic observations, never a model fit. Original
logs and the complete session gate remain in the report's source inventory.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import statistics
import struct
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from capture_results import assess, read_capture, summarize  # noqa: E402


def digest(path: Path) -> str:
    """Identify retained input bytes without changing them."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def loaded_program(path: Path) -> dict[str, Any]:
    """Compare entry, loaded bytes, permissions and BSS extents of RV64 ELFs."""
    data = path.read_bytes()
    header = struct.unpack_from("<16sHHIQQQIHHHHHH", data)
    if data[:6] != b"\x7fELF\x02\x01" or header[2] != 243:
        raise ValueError(f"{path.name}: not a little-endian RV64 executable")
    segments = []
    for index in range(header[10]):
        kind, flags, offset, virtual, physical, size, memory, alignment = (
            struct.unpack_from("<IIQQQQQQ", data, header[5] + index * header[9])
        )
        if kind != 1:
            continue
        if size > memory or offset + size > len(data):
            raise ValueError(f"{path.name}: truncated load segment")
        segments.append(
            {
                "virtual": virtual,
                "physical": physical,
                "size": size,
                "memory_size": memory,
                "alignment": alignment,
                "flags": flags,
                "sha256": hashlib.sha256(data[offset : offset + size]).hexdigest(),
            }
        )
    if not segments:
        raise ValueError(f"{path.name}: no load segments")
    return {"entry": header[4], "segments": segments}


def audit(directory: Path) -> dict[str, Any]:
    """Require complete records, stable repeats, clean ECC and retained identities."""
    paths = [
        directory / f"{app}_run{number}.log"
        for app in ("copy_pair", "dram_timing")
        for number in range(1, 6)
    ]
    captures = [read_capture(path) for path in paths]
    manifest = (directory / "manifest.txt").read_text()
    image_hashes = re.findall(r"^[^=\n]+_sha256=([0-9a-f]{64})$", manifest, re.M)
    if len(image_hashes) != 1:
        raise ValueError("missing or ambiguous image identity")
    checksums = {
        Path(name).name: value
        for value, name in re.findall(r"^([0-9a-f]{64})\s+(\S+\.elf)$", manifest, re.M)
    }
    executables: dict[str, Any] = {}
    for app, mask in [("copy_pair", 0x1FF), ("dram_timing", 0x3F)]:
        programs = []
        for capture in captures:
            if capture["application"] != app:
                continue
            if (
                capture["shift"] != 0
                or capture["kernel_mask"] != mask
                or capture["dma_len_shift"]
            ):
                raise ValueError("unexpected capture settings")
            path = directory / Path(capture["log"]).with_suffix(".elf")
            if checksums.get(path.name) != digest(path):
                raise ValueError(f"{path.name}: manifest digest mismatch")
            programs.append(loaded_program(path))
        if len(programs) != 5 or any(program != programs[0] for program in programs):
            raise ValueError(f"{app}: executable changed between repeats")
        executables[app] = programs[0]
    ecc = [directory / "ecc_before.log", directory / "ecc_after.log"]
    ecc += [path.with_name(path.stem + "_ecc.log") for path in paths]
    for path in ecc:
        text = path.read_text()
        fields = dict(
            re.findall(
                r"^\s+(ECC_STATUS|ECC_ON_OFF|CE_CNT|UE_FFA_31_00|UE_FFA_63_32|UE_FFE)\s+(0x[0-9a-fA-F]+)$",
                text,
                re.M,
            )
        )
        if (
            len(fields) != 6
            or int(fields.pop("ECC_ON_OFF"), 16) != 1
            or any(int(value, 16) for value in fields.values())
            or "Clean: no ECC error" not in text
        ):
            raise ValueError(f"{path.name}: missing or non-clean ECC report")
    mapping = (directory / "ddr_mapping.txt").read_text()
    ip_sources = re.findall(r"^(\S+\.sv) ([0-9a-f]{64})$", mapping, re.M)
    if len(ip_sources) != 3:
        raise ValueError("incomplete DDR IP source inventory")
    for name, identity in ip_sources:
        if digest(directory / "ddr_ip" / Path(name).name) != identity:
            raise ValueError("DDR IP source digest mismatch")
    required_mapping = [
        'MEMORY_PART "MT40A1G16RC-062E"',
        'MEM_ADDR_ORDER "ROW_COLUMN_BANK"',
        "BANK_GROUP_WIDTH 1",
        "BANK_WIDTH 2",
        "RANKS 1",
        "DQ_WIDTH 72",
        'ECC "ON"',
        "RANK_WIDTH 1;",
    ]
    if any(value not in mapping for value in required_mapping):
        raise ValueError("unexpected DDR mapping")
    all_gates = assess(captures, 5)
    if int((directory / "session.rc").read_text()) != all_gates["exit_code"]:
        raise ValueError("recorded session result differs from raw logs")
    saved = json.loads((directory / "measurements.json").read_text())
    if len(saved["captures"]) != len(captures):
        raise ValueError("saved measurement inventory differs from raw logs")
    saved_by_log = {capture["log"]: capture for capture in saved["captures"]}
    for capture in captures:
        prior = saved_by_log.get(capture["log"], {})
        if prior.get("sha256") != capture["sha256"] or [
            row["raw"] for row in prior.get("records", [])
        ] != [row["raw"] for row in capture["records"]]:
            raise ValueError("saved measurements differ from raw UART records")
    accepted = [
        {
            **capture,
            "records": [
                row for row in capture["records"] if "_dmap" not in row["kernel"]
            ],
        }
        for capture in captures
    ]
    accepted_gates = assess(accepted, 5)
    if accepted_gates["exit_code"]:
        raise ValueError("nonperiodic gates are not accepted")
    summary = []
    for item in summarize(captures):
        rows = [
            row
            for capture in captures
            if capture["application"] == item["application"]
            for row in capture["records"]
            if row["kernel"] == item["kernel"]
        ]
        for row in rows:
            if not row["pc"][134] <= row["pc"][136] <= row["pc"][135]:
                raise ValueError("writeback occupancy integrals are inconsistent")
        unit = (
            rows[0]["bytes"]
            if "chase" in item["kernel"] or item["application"] == "dram_timing"
            else rows[0]["bytes"] / 64
        )
        summary.append(
            {
                **item,
                "median_cycles_per_unit": item["median_cycles"] / unit,
                "median_prefetch_share": statistics.median(
                    row["hpm5"] / (row["hpm5"] + row["hpm6"])
                    if row["hpm5"] + row["hpm6"]
                    else 0
                    for row in rows
                ),
                "median_writebacks": statistics.median(row["pc"][117] for row in rows),
                "median_write_response_cycles": statistics.median(
                    row["pc"][134] / row["pc"][117] for row in rows if row["pc"][117]
                )
                if any(row["pc"][117] for row in rows)
                else None,
            }
        )
    return {
        "hardware_commit": re.search(r"^commit=([0-9a-f]{40})$", manifest, re.M)[1],
        "image_sha256": image_hashes[0],
        "clock_configuration": "Retained in the original manifest",
        "source_sha256": {
            str(path.relative_to(directory)): digest(path)
            for path in sorted(directory.rglob("*"))
            if path.is_file()
        },
        "executions": len(captures),
        "windows": sum(len(capture["records"]) for capture in captures),
        "session_gates": all_gates,
        "nonperiodic_gates": accepted_gates,
        "accepted_nonperiodic_windows": sum(
            len(capture["records"]) for capture in accepted
        ),
        "excluded_periodic_windows": [
            {
                "log": capture["log"],
                "kernel": row["kernel"],
                "duty_valid": row["periodic_duty_valid"],
            }
            for capture in captures
            for row in capture["records"]
            if "_dmap" in row["kernel"]
        ],
        "equal_loaded_programs": executables,
        "clean_ecc_reports": len(ecc),
        "summary": summary,
        "calibration_parameters_changed": False,
    }


def main() -> None:
    """Write the audit only after every retained-data check succeeds."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = audit(args.directory)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    print(
        f"Accepted {result['accepted_nonperiodic_windows']} nonperiodic windows; original session exit {result['session_gates']['exit_code']}; no fit performed"
    )


if __name__ == "__main__":
    main()
