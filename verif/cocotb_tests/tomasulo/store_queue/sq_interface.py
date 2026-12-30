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

"""Store queue DUT access and packed transaction helpers."""

from typing import Any

from cocotb.triggers import FallingEdge, RisingEdge

from .sq_model import ForwardResult, MemWriteReq
from config import FLEN, MASK_VAL, MASK_XLEN, VAL_W, XLEN, check_port_width

# Width constants from riscv_pkg
ROB_TAG_WIDTH = 5

MASK_TAG = (1 << ROB_TAG_WIDTH) - 1
MASK64 = (1 << FLEN) - 1

# sq_forward_result_t, MSB first: match(1) | can_forward(1) | data(VAL_W)
SQ_FORWARD_WIDTH = VAL_W + 2


def pack_sq_alloc(
    valid: bool = False,
    rob_tag: int = 0,
    is_fp: bool = False,
    size: int = 2,
    is_sc: bool = False,
    addr_valid: bool = False,
    address: int = 0,
    is_mmio: bool = False,
    is_zero: bool = False,
    is_cmo: bool = False,
    cmo_kind: int = 0,
) -> int:
    """Pack sq_alloc_req_t into bit vector (LSB-first matching SV packed struct)."""
    val = 0
    bit = 0
    val |= (1 if is_mmio else 0) << bit
    bit += 1
    val |= (address & MASK_XLEN) << bit
    bit += XLEN
    val |= (1 if addr_valid else 0) << bit
    bit += 1
    val |= (cmo_kind & 0x3) << bit
    bit += 2
    val |= (1 if is_cmo else 0) << bit
    bit += 1
    val |= (1 if is_zero else 0) << bit
    bit += 1
    val |= (1 if is_sc else 0) << bit
    bit += 1
    val |= (size & 0x3) << bit
    bit += 2
    val |= (1 if is_fp else 0) << bit
    bit += 1
    val |= (rob_tag & MASK_TAG) << bit
    bit += ROB_TAG_WIDTH
    val |= (1 if valid else 0) << bit
    return val


def pack_sq_addr_update(
    valid: bool = False,
    rob_tag: int = 0,
    address: int = 0,
    is_mmio: bool = False,
) -> int:
    """Pack sq_addr_update_t into bit vector."""
    val = 0
    bit = 0
    val |= (1 if is_mmio else 0) << bit
    bit += 1
    val |= (address & MASK_XLEN) << bit
    bit += XLEN
    val |= (rob_tag & MASK_TAG) << bit
    bit += ROB_TAG_WIDTH
    val |= (1 if valid else 0) << bit
    return val


def pack_sq_data_update(
    valid: bool = False,
    rob_tag: int = 0,
    data: int = 0,
) -> int:
    """Pack sq_data_update_t into bit vector."""
    val = 0
    bit = 0
    val |= (data & MASK_VAL) << bit
    bit += VAL_W
    val |= (rob_tag & MASK_TAG) << bit
    bit += ROB_TAG_WIDTH
    val |= (1 if valid else 0) << bit
    return val


def unpack_sq_forward(raw: int) -> ForwardResult:
    """Unpack sq_forward_result_t bit vector."""
    bit = 0
    data = (raw >> bit) & MASK_VAL
    bit += VAL_W
    can_forward = bool((raw >> bit) & 1)
    bit += 1
    match = bool((raw >> bit) & 1)
    return ForwardResult(match=match, can_forward=can_forward, data=data)


class SQInterface:
    """Interface to the Store Queue DUT."""

    def __init__(self, dut: Any) -> None:
        """Initialize interface with DUT handle."""
        self.dut = dut
        check_port_width(dut.o_sq_forward, SQ_FORWARD_WIDTH, "o_sq_forward")

    @property
    def clock(self) -> Any:
        """Return the clock signal."""
        return self.dut.i_clk

    async def reset_dut(self, cycles: int = 5) -> None:
        """Reset the DUT and initialize all inputs."""
        self._init_inputs()
        self.dut.i_rst_n.value = 0

        for _ in range(cycles):
            await RisingEdge(self.clock)

        self.dut.i_rst_n.value = 1
        await RisingEdge(self.clock)
        await FallingEdge(self.clock)

    async def step(self) -> None:
        """Advance one cycle: rising edge then falling edge."""
        await RisingEdge(self.clock)
        await FallingEdge(self.clock)

    def _init_inputs(self) -> None:
        """Initialize all input signals to safe defaults."""
        self.dut.i_alloc.value = 0
        self.dut.i_alloc_2.value = 0
        self.dut.i_early_addr_update.value = 0
        self.dut.i_early_addr_hi.value = 0
        self.dut.i_early_addr_capture_valid.value = 0
        self.dut.i_early_addr_update_2.value = 0
        self.dut.i_early_addr_hi_2.value = 0
        self.dut.i_early_addr_capture_valid_2.value = 0
        self.dut.i_addr_update.value = 0
        self.dut.i_vmt.value = 0
        self.dut.i_addr_update_capture_valid.value = 0
        self.dut.i_data_update.value = 0
        self.dut.i_data_update_capture_valid.value = 0
        self.dut.i_commit_valid.value = 0
        self.dut.i_commit_rob_tag.value = 0
        self.dut.i_commit_valid_comb.value = 0
        self.dut.i_commit_valid_2.value = 0
        self.dut.i_commit_rob_tag_2.value = 0
        self.dut.i_commit_valid_comb_2.value = 0
        # Scan commits omit the full-flush mask. Tests never commit during full
        # flush, so drive_commit* raises both versions together.
        self.dut.i_commit_valid_scan.value = 0
        self.dut.i_commit_valid_scan_2.value = 0
        # Forwarding capture omits the LQ probe's flush gates.
        # drive_sq_check raises it; the LQ discards captures during full flush.
        self.dut.i_sq_check_capture_valid.value = 0
        self.dut.i_sq_check_addr.value = 0
        # All four address copies must match; each feeds one SQ quarter.
        self.dut.i_sq_check_addr_b.value = 0
        self.dut.i_sq_check_addr_c.value = 0
        self.dut.i_sq_check_addr_d.value = 0
        self.dut.i_sq_check_rob_tag.value = 0
        self.dut.i_sq_check_size.value = 0
        self.dut.i_mem_write_done.value = 0
        self.dut.i_mem_write_error.value = 0
        self.dut.i_coherent_store_pending.value = 0
        self.dut.i_coherent_store_ready.value = 1
        self.dut.i_coherent_sc_pending.value = 0
        self.dut.i_coherent_sc_tag.value = 0
        self.dut.i_uncached_store_shield.value = 0
        self.dut.i_head_side_effects_allowed.value = 0
        self.dut.i_uncached_sc_success.value = 0
        self.dut.i_uncached_sc_tag.value = 0
        self.dut.i_uncached_store_result_ready.value = 0
        self.dut.i_rob_head_tag.value = 0
        self.dut.i_flush_en.value = 0
        self.dut.i_flush_tag.value = 0
        self.dut.i_flush_all.value = 0
        self.dut.i_flush_after_head_commit.value = 0
        self.dut.i_sc_discard.value = 0
        self.dut.i_sc_discard_rob_tag.value = 0
        # RVY capability marks: every allocation and probe is scalar unless a
        # test says otherwise.
        self.dut.i_alloc_cap.value = 0
        self.dut.i_alloc_cap_2.value = 0
        self.dut.i_sq_check_cap.value = 0

    # =========================================================================
    # Allocation
    # =========================================================================

    def drive_alloc(
        self,
        rob_tag: int,
        is_fp: bool = False,
        size: int = 2,
        is_sc: bool = False,
        addr_valid: bool = False,
        address: int = 0,
        is_mmio: bool = False,
        is_zero: bool = False,
        is_cmo: bool = False,
        cmo_kind: int = 0,
    ) -> None:
        """Drive allocation request."""
        self.dut.i_alloc.value = pack_sq_alloc(
            valid=True,
            rob_tag=rob_tag,
            is_fp=is_fp,
            size=size,
            is_sc=is_sc,
            addr_valid=addr_valid,
            address=address,
            is_mmio=is_mmio,
            is_zero=is_zero,
            is_cmo=is_cmo,
            cmo_kind=cmo_kind,
        )

    def drive_alloc_2(
        self,
        rob_tag: int,
        is_fp: bool = False,
        size: int = 2,
        is_sc: bool = False,
        addr_valid: bool = False,
        address: int = 0,
        is_mmio: bool = False,
        is_zero: bool = False,
        is_cmo: bool = False,
        cmo_kind: int = 0,
    ) -> None:
        """Drive slot-2 allocation request."""
        self.dut.i_alloc_2.value = pack_sq_alloc(
            valid=True,
            rob_tag=rob_tag,
            is_fp=is_fp,
            size=size,
            is_sc=is_sc,
            addr_valid=addr_valid,
            address=address,
            is_mmio=is_mmio,
            is_zero=is_zero,
            is_cmo=is_cmo,
            cmo_kind=cmo_kind,
        )

    def clear_alloc(self) -> None:
        """Clear allocation request."""
        self.dut.i_alloc.value = 0

    def clear_alloc_2(self) -> None:
        """Clear slot-2 allocation request."""
        self.dut.i_alloc_2.value = 0

    # =========================================================================
    # Address Update
    # =========================================================================

    def drive_early_addr_update(
        self, rob_tag: int, address: int, is_mmio: bool = False
    ) -> None:
        """Drive slot-1 early address update."""
        self.dut.i_early_addr_update.value = pack_sq_addr_update(
            valid=True, rob_tag=rob_tag, address=address, is_mmio=is_mmio
        )
        self.dut.i_early_addr_hi.value = address & MASK_XLEN
        self.dut.i_early_addr_capture_valid.value = 1

    def drive_early_addr_capture(
        self, rob_tag: int, address: int, is_mmio: bool = False
    ) -> None:
        """Refresh slot 1's early-address payload without setting address-valid."""
        self.dut.i_early_addr_update.value = pack_sq_addr_update(
            valid=False, rob_tag=rob_tag, address=address, is_mmio=is_mmio
        )
        self.dut.i_early_addr_hi.value = address & MASK_XLEN
        self.dut.i_early_addr_capture_valid.value = 1

    def clear_early_addr_update(self) -> None:
        """Clear slot-1 early address update."""
        self.dut.i_early_addr_update.value = 0
        self.dut.i_early_addr_hi.value = 0
        self.dut.i_early_addr_capture_valid.value = 0

    def drive_early_addr_update_2(
        self, rob_tag: int, address: int, is_mmio: bool = False
    ) -> None:
        """Drive slot-2 early address update."""
        self.dut.i_early_addr_update_2.value = pack_sq_addr_update(
            valid=True, rob_tag=rob_tag, address=address, is_mmio=is_mmio
        )
        self.dut.i_early_addr_hi_2.value = address & MASK_XLEN
        self.dut.i_early_addr_capture_valid_2.value = 1

    def drive_early_addr_capture_2(
        self, rob_tag: int, address: int, is_mmio: bool = False
    ) -> None:
        """Refresh slot 2's early-address payload without setting address-valid."""
        self.dut.i_early_addr_update_2.value = pack_sq_addr_update(
            valid=False, rob_tag=rob_tag, address=address, is_mmio=is_mmio
        )
        self.dut.i_early_addr_hi_2.value = address & MASK_XLEN
        self.dut.i_early_addr_capture_valid_2.value = 1

    def clear_early_addr_update_2(self) -> None:
        """Clear slot-2 early address update."""
        self.dut.i_early_addr_update_2.value = 0
        self.dut.i_early_addr_hi_2.value = 0
        self.dut.i_early_addr_capture_valid_2.value = 0

    def drive_addr_update(
        self, rob_tag: int, address: int, is_mmio: bool = False
    ) -> None:
        """Drive address update."""
        self.dut.i_addr_update.value = pack_sq_addr_update(
            valid=True, rob_tag=rob_tag, address=address, is_mmio=is_mmio
        )
        self.dut.i_addr_update_capture_valid.value = 1

    def clear_addr_update(self) -> None:
        """Clear address update."""
        self.dut.i_addr_update.value = 0
        self.dut.i_addr_update_capture_valid.value = 0

    # =========================================================================
    # Data Update
    # =========================================================================

    def drive_data_update(self, rob_tag: int, data: int) -> None:
        """Drive data update."""
        self.dut.i_data_update.value = pack_sq_data_update(
            valid=True, rob_tag=rob_tag, data=data
        )
        self.dut.i_data_update_capture_valid.value = 1

    def clear_data_update(self) -> None:
        """Clear data update."""
        self.dut.i_data_update.value = 0
        self.dut.i_data_update_capture_valid.value = 0

    # =========================================================================
    # Commit
    # =========================================================================

    def drive_commit(self, rob_tag: int) -> None:
        """Drive commit signal for a store (scan variant in lockstep)."""
        self.dut.i_commit_valid.value = 1
        self.dut.i_commit_valid_scan.value = 1
        self.dut.i_commit_rob_tag.value = rob_tag & MASK_TAG

    def drive_commit_2(self, rob_tag: int) -> None:
        """Drive widen-commit slot-2 signal for a store (scan in lockstep)."""
        self.dut.i_commit_valid_2.value = 1
        self.dut.i_commit_valid_scan_2.value = 1
        self.dut.i_commit_rob_tag_2.value = rob_tag & MASK_TAG

    def clear_commit(self) -> None:
        """Clear commit signal."""
        self.dut.i_commit_valid.value = 0
        self.dut.i_commit_valid_scan.value = 0

    def clear_commit_2(self) -> None:
        """Clear widen-commit slot-2 signal."""
        self.dut.i_commit_valid_2.value = 0
        self.dut.i_commit_valid_scan_2.value = 0

    # =========================================================================
    # Store-to-Load Forwarding Check
    # =========================================================================

    def drive_sq_check(self, addr: int, rob_tag: int, size: int = 2) -> None:
        """Drive forwarding check from LQ."""
        self.dut.i_sq_check_capture_valid.value = 1
        self.dut.i_sq_check_addr.value = addr & MASK_XLEN
        # Drive the same address on all four copies, as the LQ does.
        self.dut.i_sq_check_addr_b.value = addr & MASK_XLEN
        self.dut.i_sq_check_addr_c.value = addr & MASK_XLEN
        self.dut.i_sq_check_addr_d.value = addr & MASK_XLEN
        self.dut.i_sq_check_rob_tag.value = rob_tag & MASK_TAG
        self.dut.i_sq_check_size.value = size

    def clear_sq_check(self) -> None:
        """Clear forwarding check."""
        self.dut.i_sq_check_capture_valid.value = 0

    def read_sq_forward(self) -> ForwardResult:
        """Read SQ forwarding result outputs."""
        raw = int(self.dut.o_sq_forward.value)
        return unpack_sq_forward(raw)

    def read_all_older_addrs_known(self) -> bool:
        """Read all_older_addrs_known output."""
        return bool(self.dut.o_sq_all_older_addrs_known.value)

    # =========================================================================
    # Memory Write Interface
    # =========================================================================

    def read_mem_write(self) -> MemWriteReq:
        """Read memory write request outputs."""
        return MemWriteReq(
            en=bool(self.dut.o_mem_write_en.value),
            addr=int(self.dut.o_mem_write_addr.value),
            data=int(self.dut.o_mem_write_data.value),
            byte_en=int(self.dut.o_mem_write_byte_en.value),
        )

    def drive_mem_write_done(self) -> None:
        """Assert memory write done."""
        self.dut.i_mem_write_done.value = 1

    def clear_mem_write_done(self) -> None:
        """Deassert memory write done."""
        self.dut.i_mem_write_done.value = 0

    # =========================================================================
    # Cache Invalidation
    # =========================================================================

    def read_cache_invalidate(self) -> dict:
        """Read cache invalidation outputs."""
        return {
            "valid": bool(self.dut.o_cache_invalidate_valid.value),
            "addr": int(self.dut.o_cache_invalidate_addr.value),
        }

    # =========================================================================
    # ROB Head Tag
    # =========================================================================

    def drive_rob_head_tag(self, tag: int) -> None:
        """Drive ROB head tag."""
        self.dut.i_rob_head_tag.value = tag & MASK_TAG

    # =========================================================================
    # Flush
    # =========================================================================

    def drive_flush_all(self) -> None:
        """Assert full flush."""
        self.dut.i_flush_all.value = 1

    def clear_flush_all(self) -> None:
        """Deassert full flush."""
        self.dut.i_flush_all.value = 0

    def drive_partial_flush(self, flush_tag: int) -> None:
        """Drive partial flush."""
        self.dut.i_flush_en.value = 1
        self.dut.i_flush_tag.value = flush_tag & MASK_TAG

    def clear_partial_flush(self) -> None:
        """Deassert partial flush."""
        self.dut.i_flush_en.value = 0

    # =========================================================================
    # Status
    # =========================================================================

    @property
    def full(self) -> bool:
        """Return whether the store queue is full."""
        return bool(self.dut.o_full.value)

    @property
    def full_for_2(self) -> bool:
        """Return whether there is room for fewer than two new entries."""
        return bool(self.dut.o_full_for_2.value)

    @property
    def empty(self) -> bool:
        """Return whether the store queue is empty."""
        return bool(self.dut.o_empty.value)

    @property
    def count(self) -> int:
        """Return the number of valid store queue entries."""
        return int(self.dut.o_count.value)

    @property
    def committed_empty(self) -> bool:
        """Return whether there are no committed entries pending write."""
        return bool(self.dut.o_committed_empty.value)

    # =========================================================================
    # SC Discard
    # =========================================================================

    def drive_sc_discard(self, rob_tag: int) -> None:
        """Drive SC discard signal for a failed SC."""
        self.dut.i_sc_discard.value = 1
        self.dut.i_sc_discard_rob_tag.value = rob_tag & MASK_TAG

    def clear_sc_discard(self) -> None:
        """Clear SC discard signal."""
        self.dut.i_sc_discard.value = 0
