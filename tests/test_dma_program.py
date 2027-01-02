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

"""Negative controls for the retirement and byte model used by speculative_dma."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))
from cocotb_tests.integration.dma_program import (
    BOOT,
    FULL,
    PUBLISH,
    ROOT,
    TAGGED,
    History,
    Load,
    Program,
    Write,
)


def test_generated_retirements() -> None:
    """Every load on the selected path is checked, including both LY halves."""
    rounds = 24
    program = Program(0xD1A, rounds)
    reads = {
        BOOT + i * 4
        for i, op in enumerate(program.words)
        if op & 127 in (3, 0x2F) or op & 0x707F == 0x107B
    }
    assert reads == program.skipped | program.loads.keys()
    assert program.skipped.isdisjoint(program.loads)
    assert {row.taken for row in program.rounds} == {False, True}
    addresses = {row.speculative.address for row in program.rounds}
    assert len(addresses) > 1 and PUBLISH not in addresses
    assert all(address % 64 == 0 for address in addresses)
    assert sum(load.capability for load in program.loads.values()) == rounds * 12
    assert len(program.pops) == rounds * 3
    assert len({value for _, _, value in program.pops}) == len(program.pops)
    assert all(program.loads[pc].value == value for pc, _, value in program.pops)
    for i, row in enumerate(program.rounds):
        assert program.words[(row.fence - BOOT) >> 2] == 0x0FF0000F
        if i < 4:
            assert (row.speculative.mask == FULL) == (i == 2)
        assert row.buffered.mask not in (0, FULL)


@pytest.mark.parametrize("offset", [0, 15, 16, 31, 32, 47, 48, 63])
def test_granule_strobes(offset: int) -> None:
    """One byte at either boundary must clear exactly one tag, even on equal data."""
    initial = ROOT * 4
    transfer = Write(TAGGED, initial, 1 << offset, initial)
    assert transfer.after == initial
    tags = [transfer.capability(i) >> 128 for i in (0, 16, 32, 48)]
    assert tags == [int(i != offset // 16) for i in range(4)]
    for original in (0, 16, 32, 48):
        expected = Load(6, transfer.capability(original), capability=True)
        # A lost clear or a sector-wide clear flips one of those bits.
        with pytest.raises(AssertionError, match="returned"):
            History().check(0, expected, expected.value ^ (1 << 128), 4, 8, {})


def test_racing_load_order() -> None:
    """Reject a torn result, time travel and stale forwarding after observing DMA."""
    old, new = 0x11223344, 0x77665544
    expected = Load(7, old, (1, 8, new))
    history = History()
    windows = {1: (20, 40)}
    for value, start, end in ((new, 10, 19), (0x11225544, 10, 30), (old, 41, 50)):
        with pytest.raises(AssertionError, match="returned"):
            History().check(0, expected, value, start, end, windows)
    history.check(0, expected, old, 19, 41, windows)
    history.check(4, expected, new, 20, 42, windows)
    with pytest.raises(AssertionError, match="returned"):
        history.check(8, expected, old, 30, 43, windows)
