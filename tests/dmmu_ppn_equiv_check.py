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

"""Audit the compiled data address comparison before accepting its verdict."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import sby_config
from formal_predicates import harness_tokens


def check_model(path: Path) -> None:
    """Require complete real models, common inputs and the entire stored state."""
    modules = json.loads(path.read_text())["modules"]
    gold, gate = modules["gold"], modules["gate"]
    harness = modules["dmmu_ppn_equiv_harness"]
    # The added IO output is checked against the original leaf payloads.
    io = "o_iss_out_pbmt_io"
    assert gate["ports"].keys() == gold["ports"].keys() | {io}
    assert gate["ports"][io]["direction"] == "output"
    assert len(gate["ports"][io]["bits"]) == 1
    assert (
        harness["cells"]["c"]["connections"][io]
        == harness["netnames"]["c_" + io]["bits"]
    )
    for name, port in gold["ports"].items():
        other = gate["ports"][name]
        assert port["direction"] == other["direction"], name
        assert len(port["bits"]) == len(other["bits"]), name
        for instance, prefix in (("g", "g_"), ("c", "c_")):
            wire = name if port["direction"] == "input" else prefix + name
            connected = harness["cells"][instance]["connections"][name]
            declared = harness["netnames"][wire]["bits"]
            assert len(declared) == len(port["bits"]), wire
            assert connected == declared, wire
        if port["direction"] == "input":
            assert (
                harness["cells"]["g"]["connections"][name]
                == (harness["cells"]["c"]["connections"][name])
            ), name
    for model, count, width in ((gold, 463, 17526), (gate, 466, 17594)):
        cells = model["cells"].values()
        flops = [cell for cell in cells if cell["type"] == "$dff"]
        assert len(flops) == count
        q = [bit for cell in flops for bit in cell["connections"]["Q"]]
        assert len(q) == width
        observed = set(model["ports"]["f_state"]["bits"])
        assert len(model["ports"]["f_state"]["bits"]) == 17607
        if model is gate:
            # The original PPN state is now the selection of registered candidates.
            observed -= set(model["netnames"]["s2_ppn_q"]["bits"])
            for name in (
                "s2_ppn_group_q",
                "s2_resolve_ppn_q",
                "s2_ppn_select_q",
                "s2_pbmt_io_q",
            ):
                observed.update(model["netnames"][name]["bits"])
        assert set(q) == observed
        assert all(cell["type"].startswith("$") for cell in model["cells"].values())
    assert sum(name.startswith("o_") for name in gold["ports"]) == 24
    assert sum(name.startswith("o_") for name in gate["ports"]) == 25
    # Each functional output has its own named same-cycle equality assertion.
    for name, port in gate["ports"].items():
        if port["direction"] == "output" and name.startswith("o_"):
            assert any(f"p_{name}" in cell_name for cell_name in harness["cells"]), name


ASSERTION_SOURCES = ("dmmu_ppn_equiv_harness.sv", "dmmu_ppn_equiv_models.sv")
ASSERTION_IDENTITY = "8a31ef016fd6f1c72098e50206af478f68cc33cd3958767c32b51d591875dff0"


def check_config(
    task: str,
    directory: Path,
    cfg: sby_config.TaskConfig,
    commands: list[str],
) -> None:
    """Pin the full sequential comparison instead of accepting a cut-state twin."""
    depth, timeout = {"prove": (2, 1800), "cover": (20, 900)}[task]
    expected = {"mode": task, "depth": str(depth), "timeout": str(timeout)}
    if task == "cover":
        expected["vcd"] = "off"
    if cfg.options != expected:
        raise sby_config.ConfigError("data address comparison options changed")
    engine = (
        ["smtbmc", "--nopresat", "boolector", "--", "--noincr"]
        if task == "prove"
        else ["smtbmc", "boolector"]
    )
    if cfg.engines != [engine]:
        raise sby_config.ConfigError("data address comparison engine changed")
    if any(
        name not in cfg.files or name in cfg.inline_files for name in ASSERTION_SOURCES
    ):
        raise sby_config.ConfigError("data address comparison assertion source missing")
    body = [harness_tokens(directory / cfg.files[name]) for name in ASSERTION_SOURCES]
    identity = json.dumps(
        [commands, sorted(cfg.files.items()), body], separators=(",", ":")
    )
    if hashlib.sha256(identity.encode("ascii")).hexdigest() != ASSERTION_IDENTITY:
        raise sby_config.ConfigError(
            "data address comparison script or assertions changed"
        )
    data = (directory / cfg.files["dmmu.reference.sv"]).read_bytes()
    if hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest() != (
        "58fddd051339734f90705f27f06b9799cd66e742"
    ):
        raise sby_config.ConfigError("data address comparison reference changed")
