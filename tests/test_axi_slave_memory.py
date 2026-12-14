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


"""512-bit AXI error injection, response ordering and FROST DDR ownership."""

import importlib
import random
import sys
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

VERIF = str(Path(__file__).resolve().parents[1] / "verif")
if VERIF not in sys.path:
    sys.path.insert(0, VERIF)
axi = importlib.import_module("cocotb_tests.axi.axi_models")


def _memory(monkeypatch: pytest.MonkeyPatch, *, frost_ids: bool) -> Any:
    """Exercise the real response queues without starting a clock."""
    monkeypatch.setattr(axi.cocotb, "start_soon", lambda task: task.close())
    return axi.AxiSlaveMemory(
        Mock(), None, "i_", "o_", 64, {0: 0xA5}, random.Random(1), frost_ids=frost_ids
    )


@pytest.fixture
def ram(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Return a generic AXI slave."""
    return _memory(monkeypatch, frost_ids=False)


@pytest.mark.parametrize("second", ["AW", "AR"])
def test_frost_queued_aw_owns_id(monkeypatch: pytest.MonkeyPatch, second: str) -> None:
    """An accepted address waiting for W already owns its ID."""
    ddr = _memory(monkeypatch, frost_ids=True)
    ddr._claim("AW", 5)
    ddr._claim(second, 5)
    assert ddr.violations == [f"cycle 0: DDR {second} reuses live id 5"]


def test_generic_axi_id_order(ram: Any) -> None:
    """An eligible younger response must wait behind the same ID's head."""
    for channel in ("AW", "AW", "AR"):
        ram._claim(channel, 5)
    assert not ram.violations
    ram.cycle = 2
    pending = [(4, 5, 0), (1, 5, 2), (2, 6, 0)]
    assert ram._pick(pending) == (2, 6, 0)
    ram.cycle = 4
    assert ram._pick(pending[:2]) == (4, 5, 0)


@pytest.mark.parametrize(
    "fault,addr,size,strobe,response",
    [
        (0, 0, 6, 1, 2),  # Low half
        (32, 0, 6, 1 << 63, 2),  # Upper half
        (32, 0, 6, 1, 2),  # Fault independent of WSTRB
        (32, 0, 6, 0, 2),
        (32, 0, 5, 1, 0),  # Narrow beat ends just below the fault
        (32, 24, 3, 1 << 24, 0),
        (0, 32, 5, 1 << 32, 0),
        (0, 33, 6, 1 << 33, 0),  # Unaligned first beat skips the fault
        (32, 31, 6, 1 << 31, 2),
        (32, 63, 0, 1 << 63, 2),
        (64, 0, 6, 1, 0),
    ],
)
def test_fault_blocks(
    ram: Any, fault: int, addr: int, size: int, strobe: int, response: int
) -> None:
    """Check both halves, the first and last lanes, and transfers missing a fault."""
    ram.error_lines.add(fault)
    request = (7, addr, 0, size, axi.INCR)
    ram._start_read(request)
    _, rid, beats = ram._r[0]
    assert rid == 7 and len(beats) == 1
    data, resp, last = beats[0]
    assert (resp, last) == (response, 1)
    if response == 0:
        assert (data >> (addr * 8)) & 0xFF == (0xA5 if addr == 0 else 0)
    ram._w = [(int.from_bytes(b"\x39" * 64, "little"), strobe)]
    ram._finish_write(request)
    assert ram._b[0][1:] == (7, response)
    expected = {0: 0xA5}
    if response == 0:
        expected[addr] = 0x39
    assert ram.mem == expected


def test_second_beat_fault(ram: Any) -> None:
    """A fault at byte 96 fails only R2, but prevents both writes."""
    ram.error_lines.add(96)
    request = (3, 0, 1, 6, axi.INCR)
    ram._start_read(request)
    _, rid, beats = ram._r[0]
    assert rid == 3 and len(beats) == 2
    assert beats[0] == (0xA5, 0, 0)
    assert beats[1][1:] == (2, 1)
    ram._w = [(0x23, 1), (0x77 << 256, 1 << 32)]
    ram._finish_write(request)
    assert ram._b[0][1:] == (3, 2)
    assert ram.mem == {0: 0xA5}
