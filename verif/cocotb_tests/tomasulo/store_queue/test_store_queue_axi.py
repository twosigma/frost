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

"""Uncached stores complete precisely at the ROB head after their AXI reply."""

from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.triggers import RisingEdge

from ..load_queue.lq_interface import unpack_fu_complete
from ..load_queue.lq_model import FuComplete
from .sq_interface import SQInterface
from .sq_model import MemWriteReq
from .test_store_queue import (
    alloc_zero_block,
    setup,
    store_beat,
    store_strobe,
    _pack_vmt_entry0,
)


async def no_write(dut_if: Any, cycles: int = 5) -> None:
    """Check that no store reaches memory during these cycles."""
    for _ in range(cycles):
        await dut_if.step()
        assert not dut_if.read_mem_write().en


@dataclass(frozen=True)
class Store:
    """Source operands and attributes frozen before dispatch."""

    tag: int
    address: int
    data: int
    size: int = 2
    mmio: bool = False
    sc: bool = False

    @property
    def cached(self) -> bool:
        """Return whether the fixture maps this address to DDR."""
        return 0x8000_0000 <= self.address < 0xC000_0000


class WritePeer:
    """Monitor all bus edges, including wait, allocation and result stalls."""

    def __init__(self, port: SQInterface) -> None:
        """Start the edge monitor with no authorized transfers."""
        self.port = port
        self.queue: list[Store] = []
        self.allow = False
        self.pending: Store | None = None
        self.bus: MemWriteReq | None = None
        self.memory: dict[int, int] = {}
        self.architectural: dict[int, int] = {}
        self.transfers: list[tuple[Store, MemWriteReq, bool]] = []
        self.accepted: list[FuComplete] = []
        self.result: FuComplete | None = None
        cocotb.start_soon(self.monitor())

    async def allocate(self, store: Store) -> None:
        """Allocate an instruction and send its address and source."""
        self.queue.append(store)
        port = self.port
        port.drive_alloc(store.tag, size=store.size, is_sc=store.sc)
        await port.step()
        port.clear_alloc()
        port.drive_addr_update(store.tag, store.address, is_mmio=store.mmio)
        port.drive_data_update(store.tag, store.data)
        await port.step()
        port.clear_addr_update()
        port.clear_data_update()

    async def monitor(self) -> None:
        """Reject extra launches, early results and payload changes on any edge."""
        dut = self.port.dut
        while True:
            await RisingEdge(dut.i_clk)
            if not int(dut.i_rst_n.value):
                assert not self.queue and self.bus is None and self.result is None
                continue
            completion = unpack_fu_complete(int(dut.o_uncached_store_complete.value))
            expected_wakeup_block = 0 if self.result is None else 0b1111
            assert int(dut.o_uncached_store_wakeup_valid.value) == expected_wakeup_block
            if self.result is None:
                assert not completion.valid, completion
            else:
                assert completion == self.result, (completion, self.result)
                if int(dut.i_uncached_store_result_ready.value):
                    self.accepted.append(completion)
            if int(dut.o_uncached_store_pending.value):
                # Shield arming follows the first unsent store. A previous
                # cached write may still be waiting for its acknowledgement.
                cursor = int(self.bus is not None)
                assert cursor < len(self.queue) and not self.queue[cursor].cached
                self.pending = self.queue[cursor]
            req = self.port.read_mem_write()
            if not req.en:
                continue
            assert self.allow and self.queue and self.bus is None, ("extra write", req)
            op = self.queue[0]
            assert req == MemWriteReq(
                True,
                op.address,
                store_beat(op.data, op.size),
                store_strobe(op.address, op.size),
            ), (req, op)
            assert int(dut.o_mem_write_size.value) == op.size
            assert int(dut.o_mem_write_is_cached.value) == op.cached
            assert int(dut.o_mem_write_is_mmio.value) == op.mmio
            assert int(dut.o_coherent_write_tag.value) == op.tag
            assert int(dut.o_coherent_write_sc.value) == op.sc
            assert not int(dut.o_coherent_write_zero.value)
            # CACHE_NORMAL_MEMORY is off. Every uncached store in this
            # fixture requires the precise head shield and a result after B.
            assert not int(dut.o_mem_write_buffered.value)
            assert (self.pending is op) == (not op.cached)
            self.pending = None
            self.bus = req
            self.allow = False

    async def wait_write(self) -> None:
        """Allow exactly the oldest expected launch."""
        previous = self.bus
        assert previous is None and self.queue
        self.allow = True
        for _ in range(20):
            await self.port.step()
            if self.bus is not None:
                return
        raise AssertionError(f"No write for {self.queue[0]}")

    def read(self, address: int, width: int) -> bytes:
        """Read the installed image, with nonzero neighbors."""
        return bytes(self.memory.get(address + i, 0xA5) for i in range(width))

    async def reply(self, error: bool = False) -> None:
        """Answer a checked launch and compare the installed word and neighbors."""
        port = self.port
        dut = port.dut
        req = self.bus
        assert req is not None
        op = self.queue[0]
        base = req.addr & ~7
        dut.i_mem_write_error.value = int(error)
        port.drive_mem_write_done()
        await port.step()
        port.clear_mem_write_done()
        dut.i_mem_write_error.value = 0
        self.transfers.append((op, req, error))
        if not error:
            payload = op.data.to_bytes(8, "little")[: 1 << op.size]
            for i, byte in enumerate(payload):
                self.architectural[op.address + i] = byte
            for i in range(8):
                if req.byte_en & (1 << i):
                    self.memory[base + i] = (req.data >> (8 * i)) & 255
        assert self.memory == self.architectural, (op, req, error)
        assert self.read(op.address & ~7, 8) == bytes(
            self.architectural.get((op.address & ~7) + i, 0xA5) for i in range(8)
        )
        self.bus = None
        self.queue.pop(0)
        if op.cached:
            assert not unpack_fu_complete(
                int(dut.o_uncached_store_complete.value)
            ).valid
            return
        self.result = FuComplete(
            valid=True, tag=op.tag, exception=error, exc_cause=7 if error else 0
        )
        assert (
            unpack_fu_complete(int(dut.o_uncached_store_complete.value)) == self.result
        )
        before = len(self.accepted)
        await no_write(port, 8)
        dut.i_uncached_store_result_ready.value = 1
        await port.step()
        assert self.accepted[before:] == [self.result]
        self.result = None
        dut.i_uncached_store_result_ready.value = 0
        assert not unpack_fu_complete(int(dut.o_uncached_store_complete.value)).valid


@cocotb.test()
async def test_head_shield_delayed_completion_and_fault(dut: Any) -> None:
    """Check head shield delayed completion and fault."""
    dut_if, _ = await setup(dut)
    peer = WritePeer(dut_if)
    for size in range(4):
        for offset in range(0, 8, 1 << size):
            for error in (False, True):
                await dut_if.reset_dut()
                address = 0x40000008 + offset
                data = 0xF12A_5C8E_1234_5678 ^ (offset << 8) ^ int(error)
                await peer.allocate(Store(2, address, data, size, mmio=True))
                await no_write(dut_if)  # Younger than ROB head.
                dut_if.drive_rob_head_tag(2)
                await no_write(dut_if)  # No interrupt/debug shield yet.
                assert bool(dut.o_uncached_store_pending.value)
                dut.i_uncached_store_shield.value = 1
                await no_write(dut_if)  # Trap controller still holds permission.
                dut.i_head_side_effects_allowed.value = 1
                await peer.wait_write()
                await no_write(dut_if, 20)
                assert not dut_if.empty
                await peer.reply(error)
                assert dut_if.empty
    assert len(peer.transfers) == len(peer.accepted) == 30


@cocotb.test()
async def test_uncached_zero_collects_write_errors(dut: Any) -> None:
    """An uncached cbo.zero has eight replies and one precise result."""
    port, _ = await setup(dut)

    def result() -> FuComplete:
        return unpack_fu_complete(int(dut.o_uncached_store_complete.value))

    # Fault each beat alone, then two beats. Finish with a clean block
    # without resetting the accumulator between instructions.
    masks = [0, *(1 << i for i in range(8)), 0x41, 0]
    for tag, errors in enumerate(masks, 1):
        base = 0x1000 + 64 * tag
        await alloc_zero_block(port, rob_tag=tag, address=base + 19)
        port.drive_rob_head_tag(tag)
        await no_write(port)
        assert dut.o_uncached_store_pending.value
        dut.i_uncached_store_shield.value = 1
        dut.i_head_side_effects_allowed.value = 1
        for beat in range(8):
            for _ in range(24):
                await port.step()
                assert not port.empty and not result().valid
                req = port.read_mem_write()
                if req.en:
                    break
            else:
                raise AssertionError(f"No write for {tag=} {beat=}")
            assert req == MemWriteReq(
                en=True, addr=base + 8 * beat, data=0, byte_en=0xFF
            )
            assert not dut.o_mem_write_buffered.value
            for _ in range(1 + beat % 3):
                await port.step()
                assert not port.read_mem_write().en
                assert not port.empty and not result().valid
            dut.i_mem_write_error.value = (errors >> beat) & 1
            port.drive_mem_write_done()
            await port.step()
            port.clear_mem_write_done()
            dut.i_mem_write_error.value = 0
            assert not port.read_mem_write().en
            if beat < 7:
                assert not port.empty and not result().valid

        expected = FuComplete(
            valid=True, tag=tag, exception=bool(errors), exc_cause=7 if errors else 0
        )
        for _ in range(4):
            assert port.empty and result() == expected, (tag, errors, result())
            await port.step()
            assert not port.read_mem_write().en
        assert result() == expected
        dut.i_uncached_store_result_ready.value = 1
        await port.step()
        dut.i_uncached_store_result_ready.value = 0
        dut.i_uncached_store_shield.value = 0
        dut.i_head_side_effects_allowed.value = 0
        assert not result().valid and not port.read_mem_write().en


@cocotb.test()
async def test_flush_cancels_unarmed_store(dut: Any) -> None:
    """Check flush cancels unarmed store."""
    dut_if, _ = await setup(dut)
    peer = WritePeer(dut_if)
    await peer.allocate(Store(1, 0x40000000, 0x55, mmio=True))
    dut_if.drive_rob_head_tag(1)
    await no_write(dut_if, 2)
    dut.i_uncached_store_shield.value = 1
    dut.i_head_side_effects_allowed.value = 1
    dut_if.drive_flush_all()
    await dut_if.step()
    dut_if.clear_flush_all()
    peer.queue.clear()
    peer.pending = None
    await no_write(dut_if, 12)
    assert dut_if.empty


@cocotb.test()
async def test_store_order_and_no_speculative_younger_write(dut: Any) -> None:
    """Check store order and no speculative younger write."""
    dut_if, _ = await setup(dut)
    peer = WritePeer(dut_if)
    await peer.allocate(Store(0, 0x80002000, 0xAA))
    await peer.allocate(Store(1, 0x40000000, 0xBB, mmio=True))
    dut_if.drive_commit(0)
    await dut_if.step()
    dut_if.clear_commit()
    await peer.wait_write()
    dut_if.drive_rob_head_tag(1)
    dut.i_uncached_store_shield.value = 1
    dut.i_head_side_effects_allowed.value = 1
    await no_write(dut_if, 12)  # Old cached store must finish first.
    await peer.reply()
    await peer.wait_write()
    await peer.allocate(Store(2, 0x40000004, 0xCC, mmio=True))
    await no_write(dut_if, 8)
    await peer.reply()
    await no_write(dut_if, 8)  # Bus completion alone is not retirement.
    dut_if.drive_rob_head_tag(2)
    await peer.wait_write()
    await peer.reply(error=True)


@cocotb.test()
async def test_uncached_sc_requires_success_permission(dut: Any) -> None:
    """Check uncached sc requires success permission."""
    dut_if, _ = await setup(dut)
    peer = WritePeer(dut_if)
    for success, error in ((False, False), (True, True), (True, False)):
        await dut_if.reset_dut()
        await peer.allocate(Store(1, 0x1000, 0x1234, sc=True))
        dut_if.drive_rob_head_tag(1)
        dut.i_uncached_store_shield.value = 1
        dut.i_head_side_effects_allowed.value = 1
        await no_write(dut_if, 12)
        if success:
            dut.i_uncached_sc_success.value = 1
            dut.i_uncached_sc_tag.value = 1
            await dut_if.step()
            dut.i_uncached_sc_success.value = 0
            # A younger branch flush must preserve the older SC's permission.
            dut_if.drive_partial_flush(2)
            await dut_if.step()
            dut_if.clear_partial_flush()
            await peer.wait_write()
            await peer.reply(error)
            if not error:
                assert peer.read(0x1000, 4) == bytes.fromhex("34120000")
            assert dut_if.empty
        else:
            dut_if.drive_sc_discard(1)
            await dut_if.step()
            dut_if.clear_sc_discard()
            peer.queue.clear()
            peer.pending = None
            await no_write(dut_if)
            assert dut_if.empty


@cocotb.test()
async def test_nc_io_vector_hold_before_shield(dut: Any) -> None:
    """The precise store cannot arm or issue until its older vector owner frees."""
    dut_if, _ = await setup(dut)
    peer = WritePeer(dut_if)
    for address, younger in (
        (0xC000_0040, False),
        (0x4000_0040, False),
        (0xC000_0040, True),
    ):
        await dut_if.reset_dut()
        dut.i_vmt.value = _pack_vmt_entry0(
            dut,
            live=True,
            retired=not younger,
            rob_tag=6 if younger else 0,
            range_known=True,
            seg0=(1, 0x80000, 2, 2),
        )
        dut_if.drive_rob_head_tag(5)
        # Make every other launch condition ready before the address arrives.
        dut.i_uncached_store_shield.value = 1
        dut.i_head_side_effects_allowed.value = 1
        await peer.allocate(Store(5, address, 0x1234, mmio=True))
        if not younger:
            for _ in range(16):
                assert not int(dut.o_uncached_store_pending.value)
                assert not dut_if.read_mem_write().en
                await dut_if.step()
            dut.i_vmt.value = 0
        await peer.wait_write()
        await no_write(dut_if, 12)
        assert not dut_if.empty
        await peer.reply()
        assert dut_if.empty
    dut.i_vmt.value = 0
