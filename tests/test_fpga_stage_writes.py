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

"""Check failure handling while promoting FPGA stage products."""

import errno
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

import pytest

from test_fpga_build import _qualify_chain, fpga_build


def test_short_stage_copy_cannot_publish_lineage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed report copy rejects the stage and leaves its parent usable."""
    work = tmp_path / "work"
    worker = tmp_path / "worker"
    work.mkdir()
    worker.mkdir()
    parent = work / "post_place.dcp"
    parent.write_text("qualified placement")
    prefix = "post_place_physopt"
    for suffix in (".dcp", *fpga_build.STAGE_REPORTS):
        (worker / f"{prefix}{suffix}").write_text("stage output")
    lineage = work / f"{prefix}.lineage.json"
    lineage.write_text("old completion")
    copy2 = shutil.copy2

    def no_space_on_report(source: Path, destination: Path) -> None:
        if source.suffix == ".rpt":
            raise OSError(errno.ENOSPC, "No space left on device", str(destination))
        copy2(source, destination)

    monkeypatch.setattr(fpga_build.shutil, "copy2", no_space_on_report)
    assert not fpga_build.copy_results_to_main_work(
        worker, work, f"{prefix}.dcp", prefix, step=prefix
    )
    assert parent.read_text() == "qualified placement"
    assert not lineage.exists()
    assert f"cannot publish {prefix}.dcp" in capsys.readouterr().out


@pytest.mark.parametrize("options", ([], ["--no-rvy"]))
def test_build_rechecks_placement_ancestry_before_physopt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
) -> None:
    """A change to the design inputs after place stops the same invocation.

    The default RVY design places with the directive sweep, the design without
    RVY with the default recipe.
    """
    monkeypatch.setattr(
        os,
        "environ",
        {k: v for k, v in os.environ.items() if not k.startswith("FROST_")},
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build.py",
            "x3",
            "--build-dir",
            str(tmp_path),
            "--stop-after",
            "post_place_physopt",
            *options,
        ],
    )
    rvy = 0 if options else 1
    monkeypatch.setattr(fpga_build, "compile_hello_world", lambda *_a, **_kw: True)
    monkeypatch.setattr(fpga_build, "require_x3_post_place_gate", lambda *_a: True)
    design = "placement inputs"
    monkeypatch.setattr(fpga_build, "design_digest", lambda _board: design)

    def run_step(
        _script: Path, _board: str, step: str, *_a: Any, **_kw: Any
    ) -> tuple[bool, float, str]:
        assert step in ("synth", "opt"), f"launched {step} with a stale placement"
        if step == "synth":
            # The record synthesis writes for this design.
            work = tmp_path / "work"
            work.mkdir()
            record = {
                "schema": fpga_build.X3_NETLIST_SCHEMA,
                "perf_counters": 0,
                "vector": True,
                "vector_fp_lanes": 4,
                "fp_switches": fpga_build.FP_SWITCHES,
                "normal_fetch_lines": 256,
                "cpu_base_clock_hz": fpga_build.X3_BASE_CLOCK,
                "cpu_clock_div": 1 + rvy,
                "ddr_capacity_log2_bytes": 30,
                "gty_rx_eq": fpga_build.GTY_RX_EQ_DEFAULT,
                "rvy": rvy,
                "rvy_hybrid": rvy,
            }
            (work / fpga_build.X3_NETLIST_CONFIG_NAME).write_text(json.dumps(record))
        return True, 0.0, f"post_{step}"

    def finish_place(*_a: Any, **_kw: Any) -> tuple[bool, float, str]:
        nonlocal design
        work = tmp_path / "work"
        _qualify_chain(work, "x3", "place")
        fpga_build.verify_stage(work, "x3", "post_place.dcp")
        design = "changed inputs"
        return True, 0.0, "post_place"

    def finish_sweep(*_a: Any, **_kw: Any) -> tuple[bool, float, str]:
        # The sweep checks the record before it places; keep that check here.
        fpga_build.require_board_gty_rx_eq(tmp_path / "work", "x3")
        return finish_place()

    monkeypatch.setattr(fpga_build, "run_step", run_step)
    monkeypatch.setattr(fpga_build, "run_x3_default_place", finish_place)
    monkeypatch.setattr(fpga_build, "run_x3_step_directive_sweep", finish_sweep)
    with pytest.raises(SystemExit) as stop:
        fpga_build.main()
    assert stop.value.code == 1
    assert "cannot verify placement ancestry" in capsys.readouterr().out
