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

"""Early store addresses retain same-cycle repairs during candidate replacement."""

from typing import Any

import cocotb
from cocotb.triggers import Timer
from config import MASK_XLEN, XLEN

from cocotb_tests.tomasulo.reservation_station.rs_interface import (
    pack_cdb_broadcast,
    pack_rs_dispatch,
)
from cocotb_tests.tomasulo.store_queue.sq_interface import (
    pack_sq_addr_update,
    pack_sq_alloc,
)


def _slot_signal(dut: Any, name: str, slot: int) -> Any:
    return getattr(dut, name + ("_2" if slot else ""))


async def _tick(dut: Any) -> None:
    dut.i_clk.value = 0
    await Timer(5, unit="ns")
    dut.i_clk.value = 1
    await Timer(5, unit="ns")
    dut.i_clk.value = 0
    await Timer(1, unit="ns")


async def _reset(dut: Any) -> None:
    for name in (
        "i_clk",
        "i_rst_n",
        "i_flush_all",
        "i_flush_en",
        "i_cdb",
        "i_cdb_2",
        "i_mem_rs_issue_valid",
        "i_mem_rs_issue_rob_tag",
        "i_mem_rs_dispatch",
        "i_mem_rs_dispatch_2",
        "i_sq_alloc_req",
        "i_sq_alloc_req_2",
        "i_sq_full",
        "i_sq_full_for_2",
        "i_translation_active",
    ):
        getattr(dut, name).value = 0
    for source in range(1, 7):
        for prefix in ("i_done_repair_valid_", "i_bypass_tag_", "i_bypass_value_"):
            getattr(dut, prefix + str(source)).value = 0
    await _tick(dut)
    dut.i_rst_n.value = 1


def _dispatch(
    dut: Any, slot: int, tag: int, source: int, imm: int, *, ready: bool = False
) -> None:
    _slot_signal(dut, "i_sq_alloc_req", slot).value = pack_sq_alloc(
        valid=True, rob_tag=tag
    )
    _slot_signal(dut, "i_mem_rs_dispatch", slot).value = pack_rs_dispatch(
        valid=True,
        rob_tag=tag,
        src1_ready=ready,
        src1_tag=source,
        src1_value=0x80001000,
        imm=imm,
    )


def _clear_dispatch(dut: Any, slot: int) -> None:
    _slot_signal(dut, "i_sq_alloc_req", slot).value = 0
    _slot_signal(dut, "i_mem_rs_dispatch", slot).value = 0


async def _expect(dut: Any, slot: int, tag: int, address: int) -> None:
    await Timer(1, unit="ns")
    address &= MASK_XLEN
    mmio = int(0x40000000 <= address < 0x80000000)
    packet = int(_slot_signal(dut, "o_sq_early_addr_update", slot).value)
    assert packet == pack_sq_addr_update(
        valid=True, rob_tag=tag, address=address, is_mmio=bool(mmio)
    )
    assert int(_slot_signal(dut, "o_sq_early_addr_capture_valid", slot).value)
    translated = int(dut.i_translation_active.value)
    for name in ("o_sq_early_sq_address", "o_sq_early_sq_address_hi"):
        actual = (int(getattr(dut, name).value) >> (slot * XLEN)) & MASK_XLEN
        assert actual == (0 if translated else address), name
    assert ((int(dut.o_sq_early_sq_is_mmio.value) >> slot) & 1) == (
        0 if translated else mmio
    )


@cocotb.test()
@cocotb.parametrize(slot=[0, 1])
async def test_repair_emits_while_replaced(dut: Any, slot: int) -> None:
    """Every captured/live source emits the old tag before either slot is replaced."""
    for source in range(8):
        for base, imm in ((0x80001238, -8), (0x40000000, 16), (0x140000000, 8)):
            await _reset(dut)
            _dispatch(dut, slot, 3, 7, imm)
            if source < 6:
                getattr(dut, f"i_done_repair_valid_{source + 1}").value = 1
                getattr(dut, f"i_bypass_tag_{source + 1}").value = 7
                getattr(dut, f"i_bypass_value_{source + 1}").value = base
            await _tick(dut)
            if source >= 6:
                _slot_signal(dut, "i_cdb", source - 6).value = pack_cdb_broadcast(
                    valid=True, tag=7, value=base
                )
            _dispatch(dut, slot, 4, 8, 32)
            await _expect(dut, slot, 3, base + imm)
            # Translation changes the SQ copies, never the packet or its cycle.
            dut.i_translation_active.value = 1
            await _expect(dut, slot, 3, base + imm)
            dut.i_translation_active.value = 0
            await _tick(dut)
            _clear_dispatch(dut, slot)
            dut.i_cdb.value = pack_cdb_broadcast(valid=True, tag=8, value=0x80002000)
            dut.i_cdb_2.value = 0
            for channel in range(1, 7):
                getattr(dut, f"i_done_repair_valid_{channel}").value = 0
            await _expect(dut, slot, 4, 0x80002020)
            await _tick(dut)
            await Timer(1, unit="ns")
            # A same-cycle repair must not be duplicated by the hold path.
            packet = int(_slot_signal(dut, "o_sq_early_addr_update", slot).value)
            assert packet == 0


@cocotb.test()
async def test_fresh_update_holds_repair(dut: Any) -> None:
    """A fresh address wins its port, then the held repair drains exactly once."""
    for slot in range(2):
        await _reset(dut)
        _dispatch(dut, slot, 3, 7, 8)
        await _tick(dut)
        _dispatch(dut, slot, 4, 0, 16, ready=True)
        await _tick(dut)
        _clear_dispatch(dut, slot)
        dut.i_cdb.value = pack_cdb_broadcast(valid=True, tag=7, value=0x40002000)
        await _expect(dut, slot, 4, 0x80001010)
        await _tick(dut)
        dut.i_cdb.value = 0
        await _expect(dut, slot, 3, 0x40002008)
        await _tick(dut)
        assert int(_slot_signal(dut, "o_sq_early_addr_update", slot).value) == 0


@cocotb.test()
async def test_repair_flush_and_issue_cancel(dut: Any) -> None:
    """Flush blocks a live repair; issue cancellation prevents later tag reuse."""
    for slot in range(2):
        for kill in ("i_flush_all", "i_flush_en", "i_mem_rs_issue_valid"):
            await _reset(dut)
            _dispatch(dut, slot, 3, 7, 8)
            await _tick(dut)
            _clear_dispatch(dut, slot)
            dut.i_cdb.value = pack_cdb_broadcast(valid=True, tag=7, value=0x80002000)
            getattr(dut, kill).value = 1
            dut.i_mem_rs_issue_rob_tag.value = 3
            await Timer(1, unit="ns")
            if kill != "i_mem_rs_issue_valid":
                packet = int(_slot_signal(dut, "o_sq_early_addr_update", slot).value)
                assert (
                    packet
                    >> (len(_slot_signal(dut, "o_sq_early_addr_update", slot)) - 1)
                    == 0
                )
            await _tick(dut)
            getattr(dut, kill).value = 0
            await Timer(1, unit="ns")
            assert int(_slot_signal(dut, "o_sq_early_addr_update", slot).value) == 0


@cocotb.test()
async def test_both_slots_repair_and_replace_together(dut: Any) -> None:
    """Each port retains its old tag and offset when both candidates change."""
    await _reset(dut)
    for slot in range(2):
        _dispatch(dut, slot, 3 + slot, 7, 8 * slot)
    await _tick(dut)
    dut.i_cdb.value = pack_cdb_broadcast(valid=True, tag=7, value=0x80002000)
    for slot in range(2):
        _dispatch(dut, slot, 5 + slot, 8, 16 * slot)
        await _expect(dut, slot, 3 + slot, 0x80002000 + 8 * slot)
    await _tick(dut)
    dut.i_cdb.value = pack_cdb_broadcast(valid=True, tag=8, value=0x80003000)
    for slot in range(2):
        _clear_dispatch(dut, slot)
        await _expect(dut, slot, 5 + slot, 0x80003000 + 16 * slot)
