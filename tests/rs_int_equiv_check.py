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

"""Audit the compiled integer station comparison before accepting its verdict."""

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
    harness = modules["rs_int_equiv_harness"]
    assert gold["ports"].keys() == gate["ports"].keys()
    for name, port in gold["ports"].items():
        other = gate["ports"][name]
        assert port["direction"] == other["direction"], name
        assert len(port["bits"]) == len(other["bits"]), name
        for instance, prefix in (("u_gold", "g_"), ("u_gate", "c_")):
            wire = name if port["direction"] == "input" else prefix + name
            connected = harness["cells"][instance]["connections"][name]
            declared = harness["netnames"][wire]["bits"]
            assert len(declared) == len(port["bits"]), wire
            assert connected == declared, wire
        if port["direction"] == "input":
            assert (
                harness["cells"]["u_gold"]["connections"][name]
                == (harness["cells"]["u_gate"]["connections"][name])
            ), name
    defaults = {
        "i_b2b_allow": ["1"],
        "i_b2b_allow_next": ["1"],
        "i_b2b_lane_admitted": ["0", "0"],
        "i_oldest_ready": ["0"],
    }
    for name, bits in defaults.items():
        assert harness["netnames"][name]["bits"] == bits, name
    assert (
        gold["ports"]["o_b2b_lane_admitted"]["bits"]
        == (gold["ports"]["o_b2b_lane_valid"]["bits"])
    )
    for model in (gold, gate):
        cells = model["cells"].values()
        flops = [cell for cell in cells if cell["type"] == "$dff"]
        assert len(flops) == 392
        q = [bit for cell in flops for bit in cell["connections"]["Q"]]
        observed = model["ports"]["f_state"]["bits"]
        assert len(q) == len(observed) == 21793
        assert set(q) == set(observed)
        assert len(model["ports"]["o_b2b_lane_valid"]["bits"]) == 4
        assert len(model["ports"]["o_b2b_lane_tag"]["bits"]) == 20
        assert len(model["ports"]["f_valid"]["bits"]) == 16
        assert len(model["ports"]["f_lane1"]["bits"]) == 6
        assert all(cell["type"].startswith("$") for cell in model["cells"].values())
    # Each functional output has its own named same-cycle equality assertion.
    for name, port in gold["ports"].items():
        if port["direction"] == "output" and name.startswith("o_"):
            assert any(f"p_{name}" in cell_name for cell_name in harness["cells"]), name


ASSERTION_SOURCES = ("rs_int_equiv_harness.sv", "rs_int_equiv_models.sv")
ASSERTION_IDENTITY = "e87750c9646e0ccd490f3afd349e8e37b9cbed84bfc0df0bb99d61118562f469"


def check_config(
    task: str,
    directory: Path,
    cfg: sby_config.TaskConfig,
    commands: list[str],
) -> None:
    """Pin the full sequential comparison instead of accepting a cut-state twin."""
    depth, timeout = {"prove": (2, 1800), "cover": (24, 900)}[task]
    expected = {"mode": task, "depth": str(depth), "timeout": str(timeout)}
    if task == "cover":
        expected["vcd"] = "off"
    if cfg.options != expected:
        raise sby_config.ConfigError("integer comparison options changed")
    engine = (
        ["smtbmc", "--nopresat", "boolector", "--", "--noincr"]
        if task == "prove"
        else ["smtbmc", "boolector"]
    )
    if cfg.engines != [engine]:
        raise sby_config.ConfigError("integer comparison engine changed")
    if any(
        name not in cfg.files or name in cfg.inline_files for name in ASSERTION_SOURCES
    ):
        raise sby_config.ConfigError("integer comparison assertion source missing")
    body = [harness_tokens(directory / cfg.files[name]) for name in ASSERTION_SOURCES]
    identity = json.dumps(
        [commands, sorted(cfg.files.items()), body], separators=(",", ":")
    )
    if hashlib.sha256(identity.encode("ascii")).hexdigest() != ASSERTION_IDENTITY:
        raise sby_config.ConfigError("integer comparison script or assertions changed")
    data = (directory / cfg.files["reservation_station.reference.sv"]).read_bytes()
    if hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest() != (
        "4e000551acbc6d848589558b4f70b239dbd9639c"
    ):
        raise sby_config.ConfigError("integer comparison reference changed")
