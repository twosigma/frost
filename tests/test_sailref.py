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

"""Offline digest and input-verification tests for formal/sailref."""

import importlib.util
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
SAILREF = ROOT / "formal/sailref"


def load_check_sailref() -> ModuleType:
    """Load formal/sailref/check_sailref.py."""
    spec = importlib.util.spec_from_file_location(
        "check_sailref", SAILREF / "check_sailref.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_stub_env(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """Copy sailref, create a matching stand-in model directory and stub Sail."""
    sailref_copy = tmp_path / "sailref"
    shutil.copytree(SAILREF, sailref_copy)
    model_dir = tmp_path / "model"
    mod = load_check_sailref()
    for rel in [*mod.parse_gen_srcs(sailref_copy), mod.CLAUSE_SOURCE]:
        target = model_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"// stand-in {rel}\n", encoding="utf-8")

    sail_prefix = tmp_path / "sail"
    (sail_prefix / "bin").mkdir(parents=True)
    (sail_prefix / "share/sail/lib/sv").mkdir(parents=True)
    invoked = tmp_path / "sail_invoked.log"
    stub_sail = sail_prefix / "bin/sail"
    stub_sail.write_text(
        f"#!/bin/sh\necho invoked >> '{invoked}'\nexit 1\n", encoding="utf-8"
    )
    stub_sail.chmod(0o755)
    return sailref_copy, model_dir, sail_prefix, invoked


def test_committed_sailref_manifest_verifies_offline() -> None:
    """Every local input and committed generated file matches sailref_manifest.json."""
    mod = load_check_sailref()
    assert mod.verify_offline(SAILREF, SAILREF / "sailref_manifest.json") == []


def test_offline_check_rejects_edited_generated_output(tmp_path: Path) -> None:
    """A one-byte change in a committed generated file fails the offline check."""
    sailref_copy = tmp_path / "sailref"
    shutil.copytree(SAILREF, sailref_copy)
    gen = sailref_copy / "generated/rvy_ref_g4.sv"
    gen.write_text(gen.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    mod = load_check_sailref()
    errors = mod.verify_offline(sailref_copy, sailref_copy / "sailref_manifest.json")
    assert any("generated[rvy_ref_g4.sv]" in err for err in errors), errors


def test_make_sailref_rejects_unrecorded_model_sources(tmp_path: Path) -> None:
    """An unrecorded helper digest blocks generation before Sail runs."""
    sailref_copy, model_dir, sail_prefix, invoked = _make_stub_env(tmp_path)
    manifest_path = sailref_copy / "sailref_manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["model_sources"]["core/range_util.sail"] = None
    data["model_sources_sha256"] = None
    manifest_path.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    res = subprocess.run(
        [
            "bash",
            str(sailref_copy / "make_sailref.sh"),
            str(sail_prefix),
            str(model_dir),
        ],
        env={**os.environ, "SAIL_GROUPS": "g1"},
        capture_output=True,
        text=True,
    )
    assert res.returncode != 0
    assert "model_sources[core/range_util.sail]: unrecorded digest" in res.stderr
    assert not invoked.exists()


def test_make_sailref_refuses_update_manifest_with_sail_groups(tmp_path: Path) -> None:
    """--update-manifest refuses SAIL_GROUPS with exit 2 and leaves the manifest alone."""
    sailref_copy, model_dir, sail_prefix, invoked = _make_stub_env(tmp_path)
    manifest_path = sailref_copy / "sailref_manifest.json"
    before = manifest_path.read_text(encoding="utf-8")
    res = subprocess.run(
        [
            "bash",
            str(sailref_copy / "make_sailref.sh"),
            "--update-manifest",
            str(sail_prefix),
            str(model_dir),
        ],
        env={**os.environ, "SAIL_GROUPS": "g1"},
        capture_output=True,
        text=True,
    )
    assert res.returncode == 2
    assert len(res.stderr.strip().splitlines()) == 1
    assert "--update-manifest" in res.stderr and "SAIL_GROUPS" in res.stderr
    assert not invoked.exists()
    assert manifest_path.read_text(encoding="utf-8") == before


def test_make_sailref_complete_update_manifest_records_all_digests(
    tmp_path: Path,
) -> None:
    """A full --update-manifest run stamps all 16 model sources and both configs."""
    sailref_copy, model_dir, sail_prefix, _ = _make_stub_env(tmp_path)
    mod = load_check_sailref()
    # Align rvy_entry.sail's recorded clause digest with the stand-in model.
    entry = sailref_copy / "rvy_entry.sail"
    old_clause = mod.parse_entry_header(entry)[1][f"model/{mod.CLAUSE_SOURCE}"]
    new_clause = mod.sha256_file(model_dir / mod.CLAUSE_SOURCE)
    entry.write_text(
        entry.read_text(encoding="utf-8").replace(old_clause, new_clause),
        encoding="utf-8",
    )
    (sail_prefix / "share/sail/lib/sv/sail_memory.sv").write_text(
        "// stub memory\n", encoding="utf-8"
    )
    (sail_prefix / "share/sail/lib/sv/sail_modules.sv").write_text(
        "// stub modules\n", encoding="utf-8"
    )
    stub_sail = sail_prefix / "bin/sail"
    stub_sail.write_text(
        """#!/usr/bin/env python3
import sys
from pathlib import Path

args = sys.argv[1:]
cfg = Path(args[args.index("--config") + 1]).name
top = args[args.index("--sv-toplevel") + 1]
out_dir = Path(args[args.index("--sv-output-dir") + 1])
name = args[args.index("-o") + 1]
hyb = "1" if "hybrid" in cfg else "0"
(out_dir / f"{name}.sv").write_text(
    f'`include "sail_modules.sv"\\n'
    f"module {top}();\\nendmodule\\n"
    f"module sail_toplevel();\\nendmodule\\n"
    f"module initialize_registers();\\n"
    f"  always_comb begin\\n"
    f"    cheri_has_zyhybrid_1 = 1'h{hyb};\\n"
    f"  end\\n"
    f"endmodule\\n",
    encoding="utf-8",
)
""",
        encoding="utf-8",
    )
    stub_sail.chmod(0o755)
    env = os.environ.copy()
    env.pop("SAIL_GROUPS", None)
    res = subprocess.run(
        [
            "bash",
            str(sailref_copy / "make_sailref.sh"),
            "--update-manifest",
            str(sail_prefix),
            str(model_dir),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    manifest_path = sailref_copy / "sailref_manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert len(data["model_sources"]) == 16
    assert all(
        isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v)
        for v in data["model_sources"].values()
    )
    assert re.fullmatch(r"[0-9a-f]{64}", data["model_sources_sha256"])
    expected_files = [
        "rvy_ref_g1.sv",
        "rvy_ref_g3a.sv",
        "rvy_ref_g4.sv",
        "rvy_ref_g5.sv",
        "rvy_ref_g6.sv",
        "sail_memory.sv",
        "sail_modules.sv",
    ]
    assert sorted(data["generated"]) == expected_files
    assert (
        sorted(p.name for p in (sailref_copy / "generated").iterdir() if p.is_file())
        == expected_files
    )
    assert mod.verify_offline(sailref_copy, manifest_path) == []
    assert (
        mod.verify_inputs(
            sailref_copy,
            manifest_path,
            model_dir,
            [
                sailref_copy / "rv64_rvy_purecap.json",
                sailref_copy / "rv64_rvy_hybrid.json",
            ],
        )
        == []
    )


def test_make_sailref_fails_when_library_file_missing(tmp_path: Path) -> None:
    """Missing sail_memory.sv aborts without replacing generated/ or manifest."""
    sailref_copy, model_dir, sail_prefix, invoked = _make_stub_env(tmp_path)
    (sail_prefix / "share/sail/lib/sv/sail_modules.sv").write_text(
        "// stub modules\n", encoding="utf-8"
    )
    manifest_path = sailref_copy / "sailref_manifest.json"
    old_manifest = manifest_path.read_text(encoding="utf-8")
    old_mem = (sailref_copy / "generated/sail_memory.sv").read_bytes()
    env = os.environ.copy()
    env.pop("SAIL_GROUPS", None)
    res = subprocess.run(
        [
            "bash",
            str(sailref_copy / "make_sailref.sh"),
            "--update-manifest",
            str(sail_prefix),
            str(model_dir),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode != 0
    assert "sail_memory.sv" in res.stderr
    assert not invoked.exists()
    assert manifest_path.read_text(encoding="utf-8") == old_manifest
    assert (sailref_copy / "generated/sail_memory.sv").read_bytes() == old_mem


def test_verify_refuses_manifest_missing_one_group(tmp_path: Path) -> None:
    """A manifest and directory missing one group fail verify-offline and verify-inputs."""
    sailref_copy, model_dir, _, _ = _make_stub_env(tmp_path)
    mod = load_check_sailref()
    manifest_path = sailref_copy / "sailref_manifest.json"
    (sailref_copy / "generated/rvy_ref_g6.sv").unlink()
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["generated"].pop("rvy_ref_g6.sv")
    data["generated_sha256"] = mod.combined_sha256(data["generated"])
    manifest_path.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    off_errors = mod.verify_offline(sailref_copy, manifest_path)
    assert any("rvy_ref_g6.sv" in err for err in off_errors), off_errors
    in_errors = mod.verify_inputs(
        sailref_copy,
        manifest_path,
        model_dir,
        [
            sailref_copy / "rv64_rvy_purecap.json",
            sailref_copy / "rv64_rvy_hybrid.json",
        ],
    )
    assert any("rvy_ref_g6.sv" in err for err in in_errors), in_errors


def test_verify_offline_reports_unset_model_source_digests(tmp_path: Path) -> None:
    """CLI verify-offline exits 0 and names every unset model source digest."""
    sailref_copy = tmp_path / "sailref"
    shutil.copytree(SAILREF, sailref_copy)
    mod = load_check_sailref()
    manifest_path = sailref_copy / "sailref_manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    clause_hash = mod.parse_entry_header(sailref_copy / "rvy_entry.sail")[1][
        f"model/{mod.CLAUSE_SOURCE}"
    ]
    data["model_sources"] = {
        rel: (clause_hash if rel == mod.CLAUSE_SOURCE else None)
        for rel in sorted(set(mod.parse_gen_srcs(sailref_copy)) | {mod.CLAUSE_SOURCE})
    }
    data["model_sources_sha256"] = None
    manifest_path.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    res = subprocess.run(
        [
            "python3",
            "-I",
            str(SAILREF / "check_sailref.py"),
            "verify-offline",
            "--sailref-dir",
            str(sailref_copy),
            "--manifest",
            str(manifest_path),
        ],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0
    assert "unset model source digests (15):" in res.stderr
    assert "core/range_util.sail" in res.stderr
    assert "cheri/cheri_insts.sail" not in res.stderr


def test_make_sailref_rejects_one_helper_and_config_substitution(
    tmp_path: Path,
) -> None:
    """Changing one helper or either config stops generation before Sail runs."""
    sailref_copy, model_dir, sail_prefix, invoked = _make_stub_env(tmp_path)
    manifest = sailref_copy / "sailref_manifest.json"
    mod = load_check_sailref()
    mod.stamp_manifest(sailref_copy, manifest, model_dir)
    # Match rvy_entry.sail's recorded clause digest to the stamped stand-in so
    # only the helper mismatch triggers below.
    entry = sailref_copy / "rvy_entry.sail"
    entry_text = entry.read_text(encoding="utf-8")
    old_clause_hash = mod.parse_entry_header(entry)[1][f"model/{mod.CLAUSE_SOURCE}"]
    new_clause_hash = mod.sha256_file(model_dir / mod.CLAUSE_SOURCE)
    entry.write_text(
        entry_text.replace(old_clause_hash, new_clause_hash), encoding="utf-8"
    )
    mod.stamp_manifest(sailref_copy, manifest, model_dir)

    # One-helper substitution with clause file, template and entry header intact.
    helper = model_dir / "core/range_util.sail"
    original_helper = helper.read_text(encoding="utf-8")
    helper.write_text("// substituted bounds helper\n", encoding="utf-8")
    res = subprocess.run(
        [
            "bash",
            str(sailref_copy / "make_sailref.sh"),
            str(sail_prefix),
            str(model_dir),
        ],
        env={**os.environ, "SAIL_GROUPS": "g1"},
        capture_output=True,
        text=True,
    )
    assert res.returncode != 0
    assert "model_sources[core/range_util.sail]" in res.stderr
    assert not invoked.exists()

    # Restore helper, tamper hybrid config JSON.
    helper.write_text(original_helper, encoding="utf-8")
    hybrid_cfg = sailref_copy / "rv64_rvy_hybrid.json"
    hybrid_cfg.write_text(
        hybrid_cfg.read_text(encoding="utf-8") + "\n", encoding="utf-8"
    )
    res = subprocess.run(
        [
            "bash",
            str(sailref_copy / "make_sailref.sh"),
            str(sail_prefix),
            str(model_dir),
        ],
        env={**os.environ, "SAIL_GROUPS": "g1"},
        capture_output=True,
        text=True,
    )
    assert res.returncode != 0
    assert "rv64_rvy_hybrid.json" in res.stderr
    assert not invoked.exists()
