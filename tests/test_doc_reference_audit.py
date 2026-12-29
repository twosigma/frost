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

"""Reference-documentation consistency checks against active registries and RTL."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

import test_run_cocotb as cocotb_runner
from test_frost_signal_visibility import _strip_sv_comments_and_strings

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_nic_pause_gmii_shard_matches_registry_and_readme() -> None:
    """tests/README.md agrees with test_run_cocotb.py on nic_pause_gmii ownership."""
    assert "nic_pause_gmii" in cocotb_runner.UNIT_TESTS_IN_JOB_E
    readme = (REPO_ROOT / "tests/README.md").read_text(encoding="utf-8")
    assert "Job E runs `nic_pause_gmii`" in readme
    assert "Job C runs `nic_pause_gmii`" not in readme


def test_unit_toggle_receipts_match_unit_shards() -> None:
    """Every unit toggle receipt must name cases selected by its unit job."""
    fixtures = REPO_ROOT / "tests/fixtures"
    toggle = json.loads((fixtures / "ci_toggle_budgets.json").read_text())
    local = json.loads((fixtures / "ci_unit_budgets.json").read_text())[
        "local_measurements"
    ]
    for tier in ("bram", "ddr"):
        for name, row in toggle[tier].items():
            pointer = row.get("coverage_measurements")
            if not name.startswith("Unit Tests ") or pointer is None:
                continue
            match = re.fullmatch(
                r"ci_unit_budgets\.json#/local_measurements/([0-9]+)", pointer
            )
            assert match, (tier, name, pointer)
            index = int(match[1])
            assert index < len(local), (tier, name, pointer)
            cases = set(local[index]["measured_seconds"])
            mark = f"cocotb_unit_{name.removeprefix('Unit Tests ').lower()}"
            members = {
                param.id
                for param in cocotb_runner.UNIT_TEST_PARAMS
                if any(item.name == mark for item in param.marks)
            }
            assert cases and cases <= members, (
                tier,
                name,
                pointer,
                sorted(cases - members),
            )


def test_unit_j_toggle_pointer_resolves_and_preserves_historical_provenance() -> None:
    """ci_toggle_budgets.json Unit Tests J points to local_measurements[41] with both benches."""
    toggle = json.loads(
        (REPO_ROOT / "tests/fixtures/ci_toggle_budgets.json").read_text(
            encoding="utf-8"
        )
    )
    unit = json.loads(
        (REPO_ROOT / "tests/fixtures/ci_unit_budgets.json").read_text(encoding="utf-8")
    )
    entry = toggle["bram"]["Unit Tests J"]
    assert entry["observed_seconds"] == 4491
    pointer = entry["coverage_measurements"]
    assert pointer == "ci_unit_budgets.json#/local_measurements/41"
    idx = int(pointer.rsplit("/", 1)[1])
    measurement = unit["local_measurements"][idx]
    assert set(measurement["measured_seconds"]) == {
        "vec_dot_fp_pair",
        "vec_dot_fp_all",
    }
    assert measurement["measured_seconds"]["vec_dot_fp_pair"] == 715.8
    assert measurement["measured_seconds"]["vec_dot_fp_all"] == 850.17
    recorded_sha = measurement["test_source_sha256"][
        "verif/cocotb_tests/vector/test_vec_dot_fp_pair.py"
    ]
    current_sha = hashlib.sha256(
        (REPO_ROOT / "verif/cocotb_tests/vector/test_vec_dot_fp_pair.py").read_bytes()
    ).hexdigest()
    assert recorded_sha.startswith("7506327d")
    assert recorded_sha != current_sha
    readme = (REPO_ROOT / "tests/README.md").read_text(encoding="utf-8")
    assert "local_measurements/41" in readme
    assert "7506327d" in readme


def test_store_boundary_readme_matches_sby_timeouts() -> None:
    """formal/README.md reflects actual coherence_store_boundary.sby timeouts."""
    sby = (REPO_ROOT / "formal/coherence_store_boundary.sby").read_text(
        encoding="utf-8"
    )
    timeouts = {
        m.group(1): int(m.group(2))
        for m in re.finditer(r"(?m)^([a-z0-9_]+):\s*timeout\s+(\d+)\s*$", sby)
    }
    assert timeouts["bmc_intervening_other_flow_w0b"] == 18840
    assert timeouts["bmc_intervening_other_value_w0a2"] == 13260
    assert timeouts["bmc_intervening_other_flow_w0a"] == 16320
    assert timeouts["bmc_intervening_other_value_w0b"] == 12360

    readme = (REPO_ROOT / "formal/README.md").read_text(encoding="utf-8")
    for task in ("bmc_intervening_other_flow_w0b", "bmc_intervening_other_value_w0a2"):
        assert re.search(rf"`{timeouts[task]:,}` seconds for\s+`{task}`", readme), task
    assert "separate limits of 13,800 and" not in readme


def test_formal_wbuf_depth_and_fetch_pc_controls_scope() -> None:
    """Preserve wbuf_bmc depth 12 / 13 assertions and obsolete fetch_pc_controls scope."""
    sby = (REPO_ROOT / "formal/tomasulo_wbuf.sby").read_text(encoding="utf-8")
    assert re.search(r"(?m)^wbuf_bmc:\s*depth\s+12\s*$", sby) or re.search(
        r"(?m)^depth\s+12\s*$", sby
    )
    readme = (REPO_ROOT / "formal/README.md").read_text(encoding="utf-8")
    assert "| `wbuf_bmc` | 12 | 13 | 0 |" in readme
    assert "`wbuf_bmc` checks 13 assertions from reset through frame 11." in readme
    assert "obsolete-interface" in readme
    assert "check_fetch_provider_equivalence.py" in readme
    assert "frost_fetch_owner.sv" in readme


def test_vector_retirement_writer_table_uses_verified_rtl_symbols_not_line_links() -> (
    None
):
    """docs/vector-retirement.md cites real RTL files and symbols with zero brittle #L links."""
    doc_path = REPO_ROOT / "docs/vector-retirement.md"
    text = doc_path.read_text(encoding="utf-8")
    # Zero brittle #L line-number links remain in docs/vector-retirement.md.
    assert "#L" not in text
    table_match = re.search(
        r"<!-- writer-table -->(.*?)<!-- /writer-table -->", text, re.DOTALL
    )
    assert table_match is not None
    rows = table_match.group(1).strip().splitlines()[2:]
    assert rows
    entry = r"\[`([^`]+)`\]\(\.\./([^)#]+)\)\s*\(([^)]+)\)"
    for row in rows:
        owners = row.rsplit("|", 2)[1].strip()
        refs = tuple(re.finditer(entry, owners))
        assert refs and ", ".join(ref[0] for ref in refs) == owners, row
        for ref in refs:
            label, rel_path, sym_group = ref.groups()
            rtl_path = REPO_ROOT / rel_path
            assert rtl_path.is_file(), f"missing RTL file {rel_path}"
            assert rtl_path.name == label
            rtl_text = _strip_sv_comments_and_strings(
                rtl_path.read_text(encoding="utf-8")
            )
            symbols = re.findall(r"`([A-Za-z_][A-Za-z0-9_]*)`", sym_group)
            assert symbols, f"no symbols cited for {rel_path}"
            for sym in symbols:
                assert re.search(rf"\b{re.escape(sym)}\b", rtl_text), (
                    f"symbol {sym} not found in {rel_path}"
                )


def test_roadmap_x3_link_stage_reference_qualification() -> None:
    """ROADMAP.md notes that build.py --memory-link-stages is currently VCU118-only."""
    roadmap = (REPO_ROOT / "ROADMAP.md").read_text(encoding="utf-8")
    assert "currently VCU118-only `--memory-link-stages`" in roadmap
