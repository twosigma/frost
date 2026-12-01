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

"""Reject a weakened or disconnected store-completion assertion projection."""

from pathlib import Path

import pytest

from store_completion_cofactor import project

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv"


def test_projection_keeps_the_production_assertion() -> None:
    """Keep the unclocked production contract in the projected proof."""
    cone = project(WRAPPER.read_text())
    assert (
        "always_comb p_store_completion_equivalent : assert (store_complete_valid =="
        in cone
    )
    assert "posedge i_clk" not in cone


@pytest.mark.parametrize(
    "mutation", ["formal_clock", "formal_gate", "simulation_predicate"]
)
def test_projection_rejects_checker_drift(mutation: str) -> None:
    """Reject weaker formal checks and mismatched simulation predicates."""
    source = WRAPPER.read_text()
    anchor = "always_comb\n    assert (store_complete_valid =="
    if mutation == "formal_clock":
        source = source.replace(
            anchor, anchor.replace("always_comb", "always @(posedge i_clk)"), 1
        )
    elif mutation == "formal_gate":
        source = source.replace(
            anchor, anchor.replace("assert", "if (i_rst_n) assert"), 1
        )
    else:
        anchor = "always @(posedge i_clk)\n    assert (store_complete_valid =="
        source = source.replace(anchor, anchor.replace("==", "!="), 1)
    assert source != WRAPPER.read_text()
    with pytest.raises(ValueError, match="expected one store-completion source match"):
        project(source)
