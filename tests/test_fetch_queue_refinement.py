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

"""Host unit tests for fetch formal refinement helper guards."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "formal"))
import check_fetch_pc_controls as pc_controls  # type: ignore[import-not-found]  # noqa: E402
import check_fetch_queue_refinement as refinement  # type: ignore[import-not-found]  # noqa: E402
import check_fetch_queue_transition as transition  # type: ignore[import-not-found]  # noqa: E402


@pytest.mark.parametrize("stale", ["gold", "gate"])
@pytest.mark.parametrize("parcel,meta", [(93, 712), (94, 698)])
def test_transition_uses_instantiated_queue_widths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale: str, parcel: int, meta: int
) -> None:
    """Reject either standalone queue if its layout differs from the IF instance."""

    def queue(width: int, metadata: int) -> dict[str, Any]:
        return {
            "ports": {
                "i_push_parcels": {"bits": list(range(4 * width))},
                "i_push_meta": {"bits": list(range(metadata))},
            }
        }

    instance = queue(94, 712)

    def run(work: Path, name: str, cmds: list[str], *_: Any) -> tuple[int, str]:
        assert "-GPARCEL_WIDTH=94 -GMETA_WIDTH=712 " in cmds[0]
        kind = name.removeprefix("elaborate_")
        assert kind in {"gold", "gate"}
        result = queue(parcel, meta) if kind == stale else instance
        model = {"modules": {"fetch_parcel_queue": result}}
        (work / f"{kind}.json").write_text(json.dumps(model))
        return 0, ""

    reference = tmp_path / "reference.sv"
    reference.write_text("// synthetic queue")
    monkeypatch.setattr(transition, "ROOT", tmp_path)
    monkeypatch.setattr(transition, "QUEUE", reference.name)
    monkeypatch.setattr(transition, "elaborate", lambda *a, **k: instance)
    monkeypatch.setattr(transition, "run_yosys", run)
    monkeypatch.setattr(
        transition,
        "flop_bits",
        lambda _: pytest.fail("stale layout reached state matching"),
    )
    with pytest.raises(
        ValueError, match=rf"{stale} queue widths .* differ from requested"
    ):
        transition.prove(reference, "width", 4, 4, True, False)


def _synthetic_if_module(
    btb_bits: int, *, tag_bits: int | None = None
) -> dict[str, Any]:
    """Build a minimal Yosys JSON module matching fast_btb_geometry's queries."""
    rows = 1 << (btb_bits - 1)
    row_bits = btb_bits - 1
    actual_tag_bits = (63 - btb_bits) if tag_bits is None else tag_bits
    bank0 = list(range(10, 10 + rows))
    bank1 = list(range(10 + rows, 10 + 2 * rows))
    even_row = list(range(1000, 1000 + row_bits))
    cells = {
        f"dff_{bit}": {
            "type": "$dff",
            "parameters": {"CLK_POLARITY": "1"},
            "port_directions": {"CLK": "input", "D": "input", "Q": "output"},
            "connections": {"CLK": [2], "D": [bit + 5000], "Q": [bit]},
        }
        for bit in (*bank0, *bank1)
    }
    ports = {}
    for bank in (0, 1):
        ports[f"u_fetch_btb_2w.gen_bank[{bank}].u_tag_ram.i_read_address"] = {
            "direction": "output",
            "bits": list(range(row_bits)),
        }
        ports[f"u_fetch_btb_2w.gen_bank[{bank}].u_tag_ram.i_write_address"] = {
            "direction": "output",
            "bits": list(range(row_bits)),
        }
        ports[f"u_fetch_btb_2w.gen_bank[{bank}].u_tag_ram.i_write_data"] = {
            "direction": "output",
            "bits": list(range(actual_tag_bits)),
        }
        ports[f"u_fetch_btb_2w.gen_bank[{bank}].u_tag_ram.o_read_data"] = {
            "direction": "input",
            "bits": list(range(actual_tag_bits)),
        }
    return {
        "attributes": {},
        "cells": cells,
        "ports": ports,
        "netnames": {
            "u_fetch_btb_2w.btb_valid[0]": {"bits": bank0},
            "u_fetch_btb_2w.btb_valid[1]": {"bits": bank1},
            "pc_controller_inst.pc_even_btb_idx_q": {"bits": even_row},
        },
    }


def _write_cached_pair(work: Path, gold_bits: int, gate_bits: int) -> None:
    """Write synthetic cached gold.json and gate.json files."""
    work.mkdir(parents=True, exist_ok=True)
    for kind, bits in (("gold", gold_bits), ("gate", gate_bits)):
        payload = {"modules": {"if_stage": _synthetic_if_module(bits)}}
        (work / f"{kind}.json").write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize("mutation", ["btb_geometry", "thermometer"])
def test_prove_rejects_reuse_combined_with_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    """--reuse must not bypass a mutated gate elaboration or give false credit."""
    monkeypatch.setattr(refinement, "TASK", tmp_path)
    _write_cached_pair(tmp_path / "cached", gold_bits=8, gate_bits=8)

    with pytest.raises(ValueError, match="--reuse cannot be combined with --mutation"):
        refinement.prove(
            "cached",
            integrated=True,
            mutation=mutation,
            reuse=True,
            btb_bits=9,
        )
    assert not (tmp_path / "cached" / "result.json").exists()


@pytest.mark.parametrize("mutation", ["btb_geometry", "thermometer"])
def test_cli_rejects_reuse_combined_with_mutation(
    tmp_path: Path, mutation: str
) -> None:
    """The command rejects incompatible options before invoking the proof."""
    result = subprocess.run(
        [sys.executable, refinement.__file__, "--reuse", "--mutation", mutation],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert f"--reuse cannot be combined with --mutation {mutation}" in result.stderr
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("requested_bits", "gold_bits", "gate_bits", "gate_tag_bits"),
    [
        # Both sides stale at 8 when 9 was requested (the --reuse false-credit trap).
        (9, 8, 8, None),
        # Both sides stale at 9 when 8 was requested.
        (8, 9, 9, None),
        # Wrong side flipped (gold=9, gate=8 when gold=8, gate=9 is expected).
        (8, 9, 8, None),
        (9, 8, 9, None),
        # Gate has corrupt tag width rather than the alternate fast BTB size.
        (8, 8, 9, 50),
    ],
    ids=[
        "both-8-for-9",
        "both-9-for-8",
        "swapped-for-8",
        "swapped-for-9",
        "corrupt-gate-tag",
    ],
)
def test_unexpected_geometry_error_is_not_credited_as_mutation_caught(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    requested_bits: int,
    gold_bits: int,
    gate_bits: int,
    gate_tag_bits: int | None,
) -> None:
    """An unexpected GeometryError must record mutation_caught=False and re-raise."""
    monkeypatch.setattr(refinement, "TASK", tmp_path)

    def fake_elaborate(
        _work: Path, kind: str, *_args: Any, **_kwargs: Any
    ) -> dict[str, Any]:
        if kind == "gold":
            return _synthetic_if_module(gold_bits)
        return _synthetic_if_module(gate_bits, tag_bits=gate_tag_bits)

    monkeypatch.setattr(refinement, "elaborate", fake_elaborate)

    with pytest.raises(refinement.GeometryError):
        refinement.prove(
            "unexpected",
            integrated=True,
            mutation="btb_geometry",
            reuse=False,
            btb_bits=requested_bits,
        )

    record = json.loads((tmp_path / "unexpected" / "result.json").read_text())
    assert record["proved"] is False
    assert record["mutation_caught"] is False
    assert record["proof_queries"] == 0
    assert record["completed_queries"] == 0


def test_bare_geometry_error_without_measurements_is_not_credited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A GeometryError lacking exact measurements must never credit mutation_caught."""
    monkeypatch.setattr(refinement, "TASK", tmp_path)
    monkeypatch.setattr(
        refinement,
        "elaborate",
        lambda _work, _kind, *_a, **_kw: _synthetic_if_module(8),
    )

    def raise_bare(_modules: Any, _btb_bits: int) -> Any:
        raise refinement.GeometryError("missing fast BTB net")

    monkeypatch.setattr(refinement, "check_fast_btb_geometry", raise_bare)

    with pytest.raises(refinement.GeometryError, match="missing fast BTB net"):
        refinement.prove(
            "bare_err",
            integrated=True,
            mutation="btb_geometry",
            reuse=False,
            btb_bits=8,
        )

    record = json.loads((tmp_path / "bare_err" / "result.json").read_text())
    assert record["proved"] is False
    assert record["mutation_caught"] is False


@pytest.mark.parametrize(("requested_bits", "flipped_bits"), [(8, 9), (9, 8)])
def test_intended_btb_geometry_mutation_is_credited(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    requested_bits: int,
    flipped_bits: int,
) -> None:
    """The exact gold=requested vs gate=alternate mismatch is credited as caught."""
    monkeypatch.setattr(refinement, "TASK", tmp_path)

    def fake_elaborate(
        _work: Path, kind: str, *_args: Any, **_kwargs: Any
    ) -> dict[str, Any]:
        bits = requested_bits if kind == "gold" else flipped_bits
        return _synthetic_if_module(bits)

    monkeypatch.setattr(refinement, "elaborate", fake_elaborate)

    refinement.prove(
        f"intended_{requested_bits}",
        integrated=True,
        mutation="btb_geometry",
        reuse=False,
        btb_bits=requested_bits,
    )

    record = json.loads(
        (tmp_path / f"intended_{requested_bits}" / "result.json").read_text()
    )
    assert record["proved"] is False
    assert record["mutation_caught"] is True
    assert record["proof_queries"] == 0
    assert record["fast_btb_geometry"] == {
        "gold": refinement.expected_fast_btb_geometry(requested_bits),
        "gate": refinement.expected_fast_btb_geometry(flipped_bits),
    }


@pytest.mark.parametrize(
    ("reference_exists", "ports", "body", "error"),
    [
        (False, "input i_span_btb_fire", "", "not present in git history"),
        (
            True,
            "input i_f0_span_btb_fire, input i_collapsed_span_btb_fire",
            "",
            "i_span_btb_fire",
        ),
        (
            True,
            "input i_f0_span_btb_fire",
            "// input i_span_btb_fire\n",
            "i_span_btb_fire",
        ),
        (True, "input i_f0_span_btb_fire", "logic i_span_btb_fire;", "i_span_btb_fire"),
        (True, "output logic i_span_btb_fire", "", "i_span_btb_fire"),
        (True, "input logic i_span_btb_fire", "", None),
        (True, "input logic i_span_btb_fire = 1'b0", "", None),
    ],
    ids=[
        "missing-reference",
        "split-port",
        "comment",
        "local",
        "output",
        "compatible",
        "default-value",
    ],
)
def test_fetch_pc_controls_checks_pinned_reference_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reference_exists: bool,
    ports: str,
    body: str,
    error: str | None,
) -> None:
    """Exercise reference availability and compatibility with a local fixture."""
    fetch_pc = tmp_path / pc_controls.FETCH_PC
    fetch_pc.parent.mkdir(parents=True)
    fetch_pc.write_text(f"module fetch_pc_decoupled({ports});\n{body}\nendmodule\n")

    def rev_parse(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv == [
            "git",
            "rev-parse",
            "--verify",
            f"{pc_controls.REFERENCE}^{{commit}}",
        ]
        assert kwargs["cwd"] == tmp_path
        return subprocess.CompletedProcess(argv, 0 if reference_exists else 1)

    def show(argv: list[str], *, cwd: Path) -> bytes:
        assert reference_exists
        assert argv == ["git", "show", f"{pc_controls.REFERENCE}:{pc_controls.IF}"]
        assert cwd == tmp_path
        return b"fetch_pc_decoupled u_pc(.i_span_btb_fire(span));\n"

    monkeypatch.setattr(
        pc_controls, "subprocess", SimpleNamespace(run=rev_parse, check_output=show)
    )
    if error is None:
        pc_controls.check_reference_interface(tmp_path)
    else:
        with pytest.raises(RuntimeError, match=error):
            pc_controls.check_reference_interface(tmp_path)


@pytest.mark.parametrize("prefix", ["", "u_parcel_queue."])
def test_reference_queue_widths(prefix: str) -> None:
    """A stale parcel or predictor layout invalidates the representation check."""

    def module(parcel: int, meta: int) -> dict[str, Any]:
        return {
            "netnames": {
                prefix + "i_push_parcels": {"bits": list(range(4 * parcel))},
                prefix + "i_push_meta": {"bits": list(range(meta))},
            }
        }

    for meta in (698, 712):
        current = module(94, meta)
        refinement.check_queue_widths([current, current], prefix)
    current = module(94, 712)
    for stale in (module(93, 712), module(94, 698)):
        for pair in ([stale, current], [current, stale]):
            with pytest.raises(ValueError, match="queue input widths"):
                refinement.check_queue_widths(pair, prefix)

    # Equality alone cannot establish that both copies use the four-parcel
    # layout the relation decodes or that there is any predictor metadata.
    for invalid in (module(93, 712), module(94, 0)):
        with pytest.raises(ValueError, match="queue input widths"):
            refinement.check_queue_widths([invalid, invalid], prefix)
