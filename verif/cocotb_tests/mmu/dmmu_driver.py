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

"""Drive data-MMU issue and walker ports without registering test cases."""

from dataclasses import dataclass
from typing import Any

from cocotb.triggers import RisingEdge, Timer
from cocotb_tests.clock_start import start_clock_low
from cocotb_tests.cpu_structs import PTW_RESP_FIELDS, TLB_FLUSH_FIELDS
from config import RVY
from utils.packed_structs import assert_port_width, pack_struct


NONE, MISALIGN, PAGE, ACCESS = range(4)
XLEN_MASK = (1 << 64) - 1


@dataclass(frozen=True)
class Leaf:
    """Walk response payload, including refused walks."""

    vpn: int
    ppn: int = 0x80000
    level: int = 0
    r: int = 1
    w: int = 1
    x: int = 0
    u: int = 0
    d: int = 1
    g: int = 0
    fault: int = NONE
    pbmt: int = 0  # Svpbmt field: 0 PMA, 1 NC, 2 IO

    def packed(self) -> int:
        """Pack the leaf as a riscv_pkg::ptw_resp_t."""
        return pack_struct(
            PTW_RESP_FIELDS,
            {
                "pbmt": self.pbmt,
                "fault_kind": self.fault,
                "vpn": self.vpn,
                "ppn": self.ppn,
                "level": self.level,
                "perm_r": self.r,
                "perm_w": self.w,
                "perm_x": self.x,
                "perm_u": self.u,
                "perm_d": self.d,
                "perm_g": self.g,
            },
        )


@dataclass(frozen=True)
class Op:
    """One issued memory operation and its permission controls."""

    va: int = 0x0040_0120
    tag: int = 3
    size: int = 3
    needs_sq: int = 0
    store: int = 0
    is_sc: int = 0
    is_cmo: int = 0
    atomic: int = 0
    data: int = 0xFEDC_BA98_7654_3210
    amo_rs2: int = 0x1234_5678_9ABC_DEF0
    priv_u: int = 0
    sum_: int = 0
    mxr: int = 0
    trap_misaligned: int = 1
    offset: int = 0


async def _cycle(dut: Any) -> None:
    await RisingEdge(dut.i_clk)
    await Timer(1, unit="ns")


async def _setup(dut: Any) -> None:
    assert_port_width(dut.i_walk_resp, PTW_RESP_FIELDS)
    assert_port_width(dut.i_tlb_flush, TLB_FLUSH_FIELDS)
    start_clock_low(dut, 10, i_rst_n=0)
    for name in (
        "i_rst_n",
        "i_sum",
        "i_mxr",
        "i_eff_priv_u",
        "i_tlb_invalidate",
        "i_tlb_flush",
        "i_asid",
        "i_flush_all",
        "i_flush_en",
        "i_flush_tag",
        "i_head_tag",
        "i_iss_valid",
        "i_iss_rob_tag",
        "i_iss_base",
        "i_iss_offset",
        "i_iss_size",
        "i_iss_needs_sq",
        "i_iss_store_perms",
        "i_iss_is_sc",
        "i_iss_is_cmo",
        "i_iss_atomic",
        "i_iss_store_data",
        "i_iss_amo_rs2",
        "i_early_valid",
        "i_early_va",
        "i_early2_valid",
        "i_early2_va",
        "i_walk_resp_valid",
        "i_walk_resp",
        # RVY ports (riscv-cheri pte.rvy); present and unused without RVY.
        "i_walk_resp_rvy",
        "i_iss_y_cap",
        "i_iss_y_store_tag",
        "i_iss_y_load_c",
        "i_yrge",
        "i_uyrg",
        "i_syrg",
    ):
        getattr(dut, name).value = 0
    dut.i_iss_cheri.value = 0
    if RVY:
        dut.i_iss_range_pending.value = 0
        dut.i_range_denied.value = 0
    dut.i_active.value = 1
    dut.i_trap_misaligned.value = 1
    dut.i_walk_req_ready.value = 1
    await _cycle(dut)
    await _cycle(dut)
    dut.i_rst_n.value = 1


def _response(dut: Any, leaf: Leaf) -> None:
    dut.i_walk_resp_valid.value = 1
    dut.i_walk_resp.value = leaf.packed()


async def _install(dut: Any, leaf: Leaf) -> None:
    _response(dut, leaf)
    await _cycle(dut)
    dut.i_walk_resp_valid.value = 0


def _drive_address(dut: Any, op: Op) -> None:
    dut.i_iss_base.value = (op.va - op.offset) & XLEN_MASK
    dut.i_iss_offset.value = op.offset & XLEN_MASK


def _issue(dut: Any, op: Op) -> None:
    dut.i_iss_valid.value = 1
    _drive_address(dut, op)
    dut.i_iss_rob_tag.value = op.tag
    dut.i_iss_size.value = op.size
    dut.i_iss_needs_sq.value = op.needs_sq
    dut.i_iss_store_perms.value = op.store
    dut.i_iss_is_sc.value = op.is_sc
    dut.i_iss_is_cmo.value = op.is_cmo
    dut.i_iss_atomic.value = op.atomic
    dut.i_iss_store_data.value = op.data
    dut.i_iss_amo_rs2.value = op.amo_rs2
    dut.i_eff_priv_u.value = op.priv_u
    dut.i_sum.value = op.sum_
    dut.i_mxr.value = op.mxr
    dut.i_trap_misaligned.value = op.trap_misaligned
