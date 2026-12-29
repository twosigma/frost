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

"""Negative transactions for the coherent cache checkers."""

import asyncio
import importlib
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))
oracle = importlib.import_module("cocotb_tests.cache.coherence_oracle")


@pytest.mark.parametrize("field,bad", [(0, 4), (1, 12), (3, 64), (5, 1)])
def test_wrong_dma_grant(field: int, bad: int) -> None:
    """Data zero cannot make an Ack, swapped ID, wrong line or error acceptable."""
    op = oracle.Demand(7, 10, 32, 0, 5, 0, 0)
    g = [3, 10, 6, 32, 0, 0, 0]
    op.check_grant(tuple(g), 64)
    g[field] = bad
    with pytest.raises(AssertionError):
        op.check_grant(tuple(g), 64)


def test_completion_and_release_have_one_owner() -> None:
    """Check a grant tid independently from q through both return channels."""
    op = oracle.Demand(8, 10, 32, 0, 5, 1, 5)
    op.check_grant((4, 10, 6, 32, 0, 0, 0), 64)
    op.tid = 6
    with pytest.raises(AssertionError):
        op.complete((10, 5, 32, 0, 0), False)
    op.complete((10, 6, 32, 0, 0), False)
    with pytest.raises(AssertionError):
        op.release((10, 5, 32))
    op.release((10, 6, 32))
    with pytest.raises(AssertionError):
        op.release((10, 6, 32))


def test_memory_writeback_debts() -> None:
    """A zero mask, reused ID and early read of the locked victim must fail."""
    port = oracle.MemoryPort(
        SimpleNamespace(fill_live_q=[0] * 4, wb_valid_q=[0] * 2), 64
    )
    bus = dict(
        o_mem_req_write=1,
        o_mem_req_addr=128,
        o_mem_req_id=16,
        o_mem_req_data=7,
        o_mem_req_mask=0,
        i_mem_resp_id=16,
        i_mem_resp_data=7,
    )
    with pytest.raises(AssertionError):
        port.accept(bus.__getitem__, 1, 0)
    bus["o_mem_req_mask"] = (1 << 64) - 1
    port.accept(bus.__getitem__, 2, 0)
    with pytest.raises(AssertionError):
        port.accept(bus.__getitem__, 3, 0)
    bus.update(o_mem_req_write=0, o_mem_req_id=0, o_mem_req_mask=0)
    with pytest.raises(AssertionError):
        port.accept(bus.__getitem__, 4, 0)
    memory = {128: 10}
    port.complete(bus.__getitem__, 5, memory, error=True)
    assert memory == {128: 10}
    with pytest.raises(AssertionError):
        port.complete(bus.__getitem__, 6, memory)


@pytest.mark.parametrize("absorbed", [0, 1])
def test_put_failure_is_sticky(absorbed: int) -> None:
    """Only the verified owner may acknowledge and failure retains every byte."""
    home = importlib.import_module("cocotb_tests.cache.test_coherence_home").Home
    b = home.__new__(home)
    b.failed_puts = set()
    b.frozen = {1: (128, 0xDEADBEEF)}
    b.put_images = b.frozen.copy()
    key = (0, 1, 0, 128, absorbed, 6 if absorbed else 29)
    b.put_keys = {1: key}
    b.accepted_puts = set() if absorbed else {1}
    for field in range(len(key)):
        wrong = list(key)
        wrong[field] ^= 1
        with pytest.raises(AssertionError):
            b.check_put_ack((*wrong, 0))
    b.check_put_ack((*key, 1))
    assert b.frozen == {1: (128, 0xDEADBEEF)} and b.put_keys == {1: key}
    with pytest.raises(AssertionError):
        b.check_put_ack((*key, 0))


def test_only_whole_records_are_visible() -> None:
    """A mask assembled by two scalar stores has no one-store prefix."""
    q = oracle.StoreQueue()
    assert not q.push(0, 0x11, 1)
    assert q.push(8, 0x22, 1)
    q.records[0].sealed = True
    assert not q.push(0, 0x33, 1)
    assert q.pop().data == (0x22 << 64) | 0x11
    assert q.boundaries == [0, 2]
    for _ in range(31):
        assert q.push(8, 0x44, 1)
    assert q.records[0].sealed and not q.push(0, 0x55, 1)


def test_store_observer_checks_staged_and_stored_bytes() -> None:
    """A younger merge replaces only its enabled byte until RAM catches up."""
    queue = oracle.StoreQueue()
    assert not queue.push(8, 0xAABB, 3)
    assert not queue.push(40, 0x2211, 3)
    assert queue.push(40, 0xCC, 1)
    ports = {
        "store_head_index": 0,
        "store_count": 2,
        "store_valid": 3,
        "store_addr": 32 << 32,
        "store_contributors": 1 | (2 << 6),
        "store_sealed": 0,
        "store_head_mask": 3 << 8,
        "store_head_data": 0xAABB << 64,
    }
    buffer = SimpleNamespace(
        data_we_q=SimpleNamespace(value=1 << 8),
        data_write_idx_q=SimpleNamespace(value=1),
        data_write_q=SimpleNamespace(value=0xCC),
        mask_ram=[SimpleNamespace(value=3 << 8) for _ in range(2)],
        gen_data_byte={
            lane: SimpleNamespace(data_ram=[SimpleNamespace(value=v) for v in values])
            for lane, values in ((8, (0xBB, 0x11)), (9, (0xAA, 0x22)))
        },
    )
    queue.observe(ports.__getitem__, 32, buffer)
    for signal in (
        buffer.data_write_q,
        buffer.data_write_idx_q,
        buffer.data_we_q,
        buffer.gen_data_byte[9].data_ram[1],
        buffer.gen_data_byte[8].data_ram[0],
    ):
        saved = signal.value
        signal.value = 0
        with pytest.raises(AssertionError):
            queue.observe(ports.__getitem__, 32, buffer)
        signal.value = saved

    buffer.data_we_q.value = 0
    with pytest.raises(AssertionError):
        queue.observe(ports.__getitem__, 32, buffer)
    buffer.gen_data_byte[8].data_ram[1].value = 0xCC
    queue.observe(ports.__getitem__, 32, buffer)


@pytest.mark.parametrize("offset", [0, 16])
def test_store_observer_checks_both_capability_halves(
    monkeypatch: pytest.MonkeyPatch, offset: int
) -> None:
    """A pending capability supplies distinct low and high words before the RAM write."""
    monkeypatch.setattr(oracle, "RVY", True)
    queue = oracle.StoreQueue()
    data = int.from_bytes(bytes(range(1, 17)), "little")
    mask = (1 << 16) - 1
    assert not queue.push(offset, data, mask)
    ports = {
        "store_head_index": 0,
        "store_count": 1,
        "store_valid": 1,
        "store_addr": 0,
        "store_contributors": 1,
        "store_sealed": 0,
        "store_head_mask": mask << offset,
        "store_head_data": data << (8 * offset),
    }
    buffer = SimpleNamespace(
        data_we_q=SimpleNamespace(value=mask << offset),
        data_write_idx_q=SimpleNamespace(value=0),
        data_write_q=SimpleNamespace(value=data),
        mask_ram=[SimpleNamespace(value=mask << offset)],
    )
    queue.observe(ports.__getitem__, 32, buffer)
    for bit in (0, 64, 127):
        buffer.data_write_q.value = data ^ (1 << bit)
        with pytest.raises(AssertionError):
            queue.observe(ports.__getitem__, 32, buffer)


def test_cluster_ignores_live_outputs_during_reset() -> None:
    """Count a held write acknowledgement, read reply and probe only after reset."""
    home = importlib.import_module(
        "cocotb_tests.cache.test_coherence_home_store_progress"
    )
    dut = MagicMock()
    dut.hart.store_valid = range(home.STORE_RECORDS)
    dut.home.fill_live_q.value = 1
    dut.home.wb_frozen_q.value = 0
    b = home.ProductionHome(dut)
    b.watch_pressure = True
    ports = dict(
        i_rst=1, o_write_done=1, o_read_valid=1, i_read_ready=1, o_read_data=42
    )
    b.get = lambda name: ports.get(name, 0)
    b.hget = lambda name: int(name == "probe_capture")
    b.set = AsyncMock()

    asyncio.run(b.edge())
    assert b.set.await_args_list == [call(i_clk=1), call(i_clk=0)]
    assert b.cycle == 1
    assert b.acks == 0 and not any(b.coverage.values())
    assert not b.replies and b.peak_fills == 0

    ports["i_rst"] = 0
    asyncio.run(b.edge())
    assert b.acks == 1 and b.coverage["probes"] == 1
    assert b.replies == {0: 42} and b.peak_fills == 1


def test_dma_cannot_see_a_torn_combination() -> None:
    """Accept either side of a whole install, then narrow to the observed probe."""
    stress = importlib.import_module("cocotb_tests.cache.test_coherence_cluster_stress")
    b = stress.ClusterStress.__new__(stress.ClusterStress)
    b.cycle = b.seed = 1
    b.shared_base = 0x2000
    b.stores = [(0, [(0, 1)]), (0, [(1, 2)])]
    b.queue = oracle.StoreQueue()
    b.queue.boundaries.append(2)
    b.installed = 2
    b.snapshots = {}
    b.coverage = dict.fromkeys(stress.PROFILES["three_endpoints"].coverage_floors, 0)
    b.coverage.update(
        dma_reads=0, non_alloc_reads=0, dma_open_windows=0, peak_dma_window=0
    )
    read = stress.DmaRequest(0, tid=5)
    for good in (0, 0x201):
        b.check_dma_read(read, good)
    with pytest.raises(AssertionError, match="no installed prefix"):
        b.check_dma_read(read, 1)
    b.snapshots[5, 0] = 0
    with pytest.raises(AssertionError, match="no installed prefix"):
        b.check_dma_read(read, 0x201)
    read.final = True
    with pytest.raises(AssertionError, match="no installed prefix"):
        b.check_dma_read(read, 0)
