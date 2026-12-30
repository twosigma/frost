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
"""Stamp and verify all inputs and committed outputs of formal/sailref.

`verify-offline` checks local inputs, both configuration JSON files, the entry
header, the source list in gen_sailref.sh, and every file in generated/ without
accessing the model repository or Sail compiler.

`verify-inputs` checks all local inputs, any passed configuration JSON files,
and every model source file listed in sailref_manifest.json before extraction
or compilation.

`stamp` writes sailref_manifest.json from the local tree and, when --model is
supplied, records digests for all model source files as well.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEFAULT_MANIFEST = HERE / "sailref_manifest.json"
CLAUSE_SOURCE = "cheri/cheri_insts.sail"
CONFIGS = {
    "purecap": "rv64_rvy_purecap.json",
    "hybrid": "rv64_rvy_hybrid.json",
}
DEFAULT_GROUPS = ("g1", "g3a", "g4", "g5", "g6")
LIBRARY_FILES = ("sail_memory.sv", "sail_modules.sv")
REQUIRED_OUTPUTS = tuple(
    sorted((*LIBRARY_FILES, *(f"rvy_ref_{g}.sv" for g in DEFAULT_GROUPS)))
)
SAIL_VERSION = "0.20.3"
LOCAL_SUFFIXES = (".json", ".py", ".sail", ".in", ".sh", ".sv")
HEADER_COMMIT_RE = re.compile(r"^// rvy-model-commit: (\S+)$", re.M)
HEADER_FILE_RE = re.compile(r"^// rvy-model-file: (\S+) sha256 ([0-9a-f]{64})$", re.M)
HEADER_TEMPLATE_RE = re.compile(r"^// rvy-template: (\S+) sha256 ([0-9a-f]{64})$", re.M)
SRCS_RE = re.compile(r'^SRCS="([^"]+)"', re.M)


def sha256_file(path: Path) -> str:
    """Return lowercase hex SHA-256 of a file."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def combined_sha256(digests: dict[str, str]) -> str:
    """Return a deterministic SHA-256 over sorted path:digest lines."""
    payload = "".join(f"{name}:{digests[name]}\n" for name in sorted(digests))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def parse_gen_srcs(sailref_dir: Path) -> list[str]:
    """Return the model source list declared in gen_sailref.sh."""
    text = (sailref_dir / "gen_sailref.sh").read_text(encoding="utf-8")
    match = SRCS_RE.search(text)
    if not match:
        raise ValueError('gen_sailref.sh has no SRCS="..." declaration')
    return match.group(1).split()


def parse_entry_header(entry_path: Path) -> tuple[str, dict[str, str], dict[str, str]]:
    """Return (commit, model_file_hashes, template_hashes) from rvy_entry.sail."""
    text = entry_path.read_text(encoding="utf-8")
    commit_match = HEADER_COMMIT_RE.search(text)
    if not commit_match:
        raise ValueError(f"{entry_path} has no rvy-model-commit header")
    model_files = {m.group(1): m.group(2) for m in HEADER_FILE_RE.finditer(text)}
    templates = {m.group(1): m.group(2) for m in HEADER_TEMPLATE_RE.finditer(text)}
    return commit_match.group(1), model_files, templates


def list_local_inputs(sailref_dir: Path, manifest_path: Path) -> dict[str, str]:
    """Return SHA-256 digests of all top-level generator, config, and entry files."""
    manifest_resolved = manifest_path.resolve()
    inputs: dict[str, str] = {}
    for entry in sorted(sailref_dir.iterdir()):
        if not entry.is_file():
            continue
        if entry.resolve() == manifest_resolved:
            continue
        if entry.name.endswith(LOCAL_SUFFIXES):
            inputs[entry.name] = sha256_file(entry)
    return inputs


def list_generated_outputs(
    sailref_dir: Path, generated_dir: Path | None = None
) -> dict[str, str]:
    """Return SHA-256 digests of all files under generated/ (or generated_dir)."""
    gen_dir = generated_dir if generated_dir is not None else sailref_dir / "generated"
    if not gen_dir.is_dir():
        raise ValueError(f"missing generated directory: {gen_dir}")
    outputs: dict[str, str] = {}
    for entry in sorted(gen_dir.iterdir()):
        if entry.is_file():
            outputs[entry.name] = sha256_file(entry)
    return outputs


def unset_model_sources(manifest_path: Path) -> list[str]:
    """Return sorted model source paths whose digests are still null."""
    model_sources = load_manifest(manifest_path).get("model_sources", {})
    if not isinstance(model_sources, dict):
        return []
    return sorted(name for name, digest in model_sources.items() if digest is None)


def load_manifest(manifest_path: Path) -> dict[str, Any]:
    """Load and minimally validate sailref_manifest.json."""
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if data.get("schema") != 1:
        raise ValueError(f"unsupported sailref manifest schema: {data.get('schema')!r}")
    return data


def _verify_file_map(
    label: str, recorded: Any, actual: dict[str, str], errors: list[str]
) -> None:
    if not isinstance(recorded, dict):
        errors.append(f"{label}: expected object")
        return
    for name in sorted(set(recorded) | set(actual)):
        exp = recorded.get(name)
        got = actual.get(name)
        if exp != got:
            errors.append(f"{label}[{name}]: recorded {exp}, read {got}")


def verify_offline(sailref_dir: Path, manifest_path: Path) -> list[str]:
    """Verify local inputs, headers, source list, and generated files offline."""
    errors: list[str] = []
    manifest = load_manifest(manifest_path)

    if manifest.get("sail_version") != SAIL_VERSION:
        errors.append(
            f"sail_version: recorded {manifest.get('sail_version')!r}, expected {SAIL_VERSION!r}"
        )
    if manifest.get("configs") != CONFIGS:
        errors.append(
            f"configs: recorded {manifest.get('configs')!r}, expected {CONFIGS!r}"
        )
    if tuple(manifest.get("groups", ())) != DEFAULT_GROUPS:
        errors.append(
            f"groups: recorded {manifest.get('groups')!r}, expected {list(DEFAULT_GROUPS)!r}"
        )

    actual_inputs = list_local_inputs(sailref_dir, manifest_path)
    recorded_inputs = manifest.get("inputs")
    _verify_file_map("inputs", recorded_inputs, actual_inputs, errors)
    want_inputs_sha = combined_sha256(actual_inputs)
    if manifest.get("inputs_sha256") != want_inputs_sha:
        errors.append(
            f"inputs_sha256: recorded {manifest.get('inputs_sha256')}, computed {want_inputs_sha}"
        )

    actual_generated = list_generated_outputs(sailref_dir)
    recorded_generated = manifest.get("generated")
    _verify_file_map("generated", recorded_generated, actual_generated, errors)
    missing_outputs = sorted(set(REQUIRED_OUTPUTS) - set(actual_generated))
    extra_outputs = sorted(set(actual_generated) - set(REQUIRED_OUTPUTS))
    if missing_outputs or extra_outputs:
        errors.append(
            f"generated outputs mismatch: missing={missing_outputs} extra={extra_outputs}"
        )
    if isinstance(recorded_generated, dict):
        missing_recorded = sorted(set(REQUIRED_OUTPUTS) - set(recorded_generated))
        extra_recorded = sorted(set(recorded_generated) - set(REQUIRED_OUTPUTS))
        if missing_recorded or extra_recorded:
            errors.append(
                f"manifest generated mismatch: missing={missing_recorded} extra={extra_recorded}"
            )
    want_generated_sha = combined_sha256(actual_generated)
    if manifest.get("generated_sha256") != want_generated_sha:
        errors.append(
            f"generated_sha256: recorded {manifest.get('generated_sha256')}, computed {want_generated_sha}"
        )

    srcs = parse_gen_srcs(sailref_dir)
    expected_model_files = set(srcs) | {CLAUSE_SOURCE}
    model_sources = manifest.get("model_sources")
    if not isinstance(model_sources, dict):
        errors.append("model_sources: expected object")
    else:
        if set(model_sources) != expected_model_files:
            missing = sorted(expected_model_files - set(model_sources))
            extra = sorted(set(model_sources) - expected_model_files)
            errors.append(
                f"model_sources keys mismatch: missing={missing} extra={extra}"
            )
        if all(isinstance(v, str) for v in model_sources.values()):
            want_model_sha = combined_sha256(model_sources)
            if manifest.get("model_sources_sha256") != want_model_sha:
                errors.append(
                    f"model_sources_sha256: recorded {manifest.get('model_sources_sha256')}, computed {want_model_sha}"
                )
        elif manifest.get("model_sources_sha256") is not None:
            errors.append(
                "model_sources_sha256 must be null while model_sources has null entries"
            )

    commit, header_model_files, header_templates = parse_entry_header(
        sailref_dir / "rvy_entry.sail"
    )
    if manifest.get("model_commit") != commit:
        errors.append(
            f"model_commit: recorded {manifest.get('model_commit')}, rvy_entry.sail has {commit}"
        )
    clause_header_hash = header_model_files.get(f"model/{CLAUSE_SOURCE}")
    if (
        isinstance(model_sources, dict)
        and model_sources.get(CLAUSE_SOURCE) != clause_header_hash
    ):
        errors.append(
            f"model_sources[{CLAUSE_SOURCE}]: recorded {model_sources.get(CLAUSE_SOURCE)}, rvy_entry.sail has {clause_header_hash}"
        )
    tmpl_hash = header_templates.get("rvy_entry.sail.in")
    if actual_inputs.get("rvy_entry.sail.in") != tmpl_hash:
        errors.append(
            f"rvy_entry.sail.in: read {actual_inputs.get('rvy_entry.sail.in')}, rvy_entry.sail header has {tmpl_hash}"
        )
    return errors


def verify_inputs(
    sailref_dir: Path,
    manifest_path: Path,
    model_dir: Path,
    configs: list[Path],
) -> list[str]:
    """Verify local inputs, requested config files, and every model source file."""
    errors = verify_offline(sailref_dir, manifest_path)
    manifest = load_manifest(manifest_path)
    inputs = manifest.get("inputs", {})
    for config_path in configs:
        name = config_path.name
        exp = inputs.get(name)
        got = sha256_file(config_path) if config_path.is_file() else None
        if exp is None or got != exp:
            errors.append(f"config[{config_path}]: recorded {exp}, read {got}")

    model_sources = manifest.get("model_sources", {})
    for rel in sorted(model_sources):
        exp = model_sources[rel]
        target = model_dir / rel
        if exp is None:
            errors.append(
                f"model_sources[{rel}]: unrecorded digest (run make_sailref.sh --update-manifest)"
            )
            continue
        if not target.is_file():
            errors.append(f"model_sources[{rel}]: missing file {target}")
            continue
        got = sha256_file(target)
        if got != exp:
            errors.append(f"model_sources[{rel}]: recorded {exp}, read {got}")
    return errors


def stamp_manifest(
    sailref_dir: Path,
    manifest_path: Path,
    model_dir: Path | None,
    generated_dir: Path | None = None,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Build and write sailref_manifest.json."""
    existing: dict[str, Any] = {}
    if manifest_path.is_file():
        existing = load_manifest(manifest_path)

    commit, header_model_files, _ = parse_entry_header(sailref_dir / "rvy_entry.sail")
    srcs = parse_gen_srcs(sailref_dir)
    all_model_rels = sorted(set(srcs) | {CLAUSE_SOURCE})
    old_model = existing.get("model_sources", {})
    model_sources: dict[str, str | None] = {}
    if model_dir is not None:
        for rel in all_model_rels:
            target = model_dir / rel
            if not target.is_file():
                raise ValueError(f"missing model source file: {target}")
            model_sources[rel] = sha256_file(target)
        model_sources_sha256: str | None = combined_sha256(
            {k: v for k, v in model_sources.items() if v is not None}
        )
    else:
        for rel in all_model_rels:
            if rel == CLAUSE_SOURCE:
                model_sources[rel] = header_model_files.get(f"model/{CLAUSE_SOURCE}")
            else:
                model_sources[rel] = old_model.get(rel)
        if all(isinstance(v, str) for v in model_sources.values()):
            model_sources_sha256 = combined_sha256(
                {k: str(v) for k, v in model_sources.items()}
            )
        else:
            model_sources_sha256 = None

    inputs = list_local_inputs(sailref_dir, manifest_path)
    generated = list_generated_outputs(sailref_dir, generated_dir)
    missing_outputs = sorted(set(REQUIRED_OUTPUTS) - set(generated))
    extra_outputs = sorted(set(generated) - set(REQUIRED_OUTPUTS))
    if missing_outputs or extra_outputs:
        raise ValueError(
            f"generated outputs mismatch: missing={missing_outputs} extra={extra_outputs}"
        )
    data = {
        "schema": 1,
        "sail_version": SAIL_VERSION,
        "model_commit": commit,
        "groups": list(DEFAULT_GROUPS),
        "configs": dict(CONFIGS),
        "model_sources": model_sources,
        "model_sources_sha256": model_sources_sha256,
        "inputs": inputs,
        "inputs_sha256": combined_sha256(inputs),
        "generated": generated,
        "generated_sha256": combined_sha256(generated),
    }
    target = output_path if output_path is not None else manifest_path
    target.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return data


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_off = sub.add_parser("verify-offline")
    p_off.add_argument("--sailref-dir", type=Path, default=HERE)
    p_off.add_argument("--manifest", type=Path, default=None)

    p_in = sub.add_parser("verify-inputs")
    p_in.add_argument("--model", type=Path, required=True)
    p_in.add_argument("--config", type=Path, action="append", default=[])
    p_in.add_argument("--sailref-dir", type=Path, default=HERE)
    p_in.add_argument("--manifest", type=Path, default=None)

    p_stamp = sub.add_parser("stamp")
    p_stamp.add_argument("--model", type=Path, default=None)
    p_stamp.add_argument("--generated-dir", type=Path, default=None)
    p_stamp.add_argument("--output", type=Path, default=None)
    p_stamp.add_argument("--sailref-dir", type=Path, default=HERE)
    p_stamp.add_argument("--manifest", type=Path, default=None)

    p_dig = sub.add_parser("print-digest")
    p_dig.add_argument("--field", required=True)
    p_dig.add_argument("--model", type=Path, default=None)
    p_dig.add_argument("--sailref-dir", type=Path, default=HERE)
    p_dig.add_argument("--manifest", type=Path, default=None)

    p_req = sub.add_parser("required-outputs")
    req_mode = p_req.add_mutually_exclusive_group()
    req_mode.add_argument("--groups", action="store_true")
    req_mode.add_argument("--libs", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "required-outputs":
        if args.groups:
            print(" ".join(DEFAULT_GROUPS))
        elif args.libs:
            print(" ".join(LIBRARY_FILES))
        else:
            print(" ".join(REQUIRED_OUTPUTS))
        return 0
    sailref_dir = args.sailref_dir.resolve()
    manifest_path = (
        args.manifest.resolve()
        if args.manifest is not None
        else sailref_dir / "sailref_manifest.json"
    )
    try:
        if args.cmd == "verify-offline":
            errors = verify_offline(sailref_dir, manifest_path)
            for err in errors:
                print(f"check_sailref: {err}", file=sys.stderr)
            if errors:
                return 1
            unset = unset_model_sources(manifest_path)
            if unset:
                print(
                    f"check_sailref: unset model source digests ({len(unset)}): "
                    + ", ".join(unset),
                    file=sys.stderr,
                )
            return 0
        if args.cmd == "verify-inputs":
            errors = verify_inputs(
                sailref_dir, manifest_path, args.model.resolve(), args.config
            )
            for err in errors:
                print(f"check_sailref: {err}", file=sys.stderr)
            return 1 if errors else 0
        if args.cmd == "stamp":
            stamp_manifest(
                sailref_dir,
                manifest_path,
                args.model.resolve() if args.model is not None else None,
                args.generated_dir.resolve()
                if args.generated_dir is not None
                else None,
                args.output.resolve() if args.output is not None else None,
            )
            return 0
        if args.cmd == "print-digest":
            field = args.field
            if field == "inputs_sha256":
                print(combined_sha256(list_local_inputs(sailref_dir, manifest_path)))
            elif field == "model_sources_sha256":
                if args.model is not None:
                    srcs = sorted(set(parse_gen_srcs(sailref_dir)) | {CLAUSE_SOURCE})
                    print(
                        combined_sha256(
                            {
                                rel: sha256_file(args.model.resolve() / rel)
                                for rel in srcs
                            }
                        )
                    )
                else:
                    print(
                        load_manifest(manifest_path).get("model_sources_sha256")
                        or "unrecorded"
                    )
            elif field.startswith("config:"):
                print(sha256_file(sailref_dir / field.split(":", 1)[1]))
            else:
                raise ValueError(f"unknown digest field: {field}")
            return 0
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"check_sailref: error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
