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

"""Keep capture of admission retirement distinct from instruction completion."""

import asyncio
import csv
import importlib
from pathlib import Path
from typing import Any

import pytest


@pytest.mark.parametrize(("complete", "retiring"), ((1, 0), (1, 1), (0, 0)))
def test_capture_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, complete: int, retiring: int
) -> None:
    """An empty producer's finish does not authorize same-edge owner reuse."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "verif"))
    fp_profile = importlib.import_module("cocotb_tests.vector.fp_profile")

    class Handle:
        """Supply the hierarchy and scalar probes read by the capture helper."""

        def __init__(self, path: str = "") -> None:
            """Remember the selected hierarchy path."""
            self.path = path

        def __getattr__(self, name: str) -> "Handle":
            """Select a child without requiring a running simulator."""
            return Handle(self.path + "." + name)

        @property
        def value(self) -> int:
            """Return the selected probe or a neutral value for other signals."""
            return {
                "sscratch": 22,
                "cycle_counter": 100,
                "complete": complete,
                "retiring": retiring,
            }.get(self.path.rsplit(".", 1)[-1], 0)

    class CaptureFinishedError(Exception):
        """Stop capture after its first sample."""

    sampled = False

    async def edge(_clock: Any) -> None:
        """Allow one sample and then stop the otherwise continuous capture."""
        nonlocal sampled
        if sampled:
            raise CaptureFinishedError
        sampled = True

    async def readonly() -> None:
        """Represent the settled signal values supplied by the fake hierarchy."""
        pass

    monkeypatch.setattr(fp_profile, "RisingEdge", edge)
    monkeypatch.setattr(fp_profile, "ReadOnly", readonly)
    output = tmp_path / "trace.csv"
    with pytest.raises(CaptureFinishedError):
        asyncio.run(fp_profile.capture(Handle(), Handle(), str(output)))
    with output.open() as source:
        rows = list(csv.DictReader(source))
    assert len(rows) == 1
    assert int(rows[0]["fp_context_retiring"]) == retiring
