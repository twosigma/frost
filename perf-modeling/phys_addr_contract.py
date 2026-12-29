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

"""RTL physical-address width, Svpbmt alias, and DMA aperture contract.

Mirrors the exact ``riscv_pkg.sv`` physical-address and Svpbmt uncached-alias
equations (``PmaUsesFrostMap``, ``PbmtAliasEnabled``, ``PbmtAliasBit``,
``PbmtAliasCoverLimit``, ``PbmtFaultLimit``, ``PhysAddrLimit``,
``PhysAddrBits``) separately from ``SocConfig.phys_addr_bits`` (which retains
its pinned ``calibration/ci_baseline.json`` digest until matched RTL replay)
and models the standalone ``dma_test_engine.sv`` aperture contract.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

MapType = Literal["standard_frost", "custom_direct"]

# Standard FROST PMA geometry from hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv.
STANDARD_DDR_BASE = 0x8000_0000
STANDARD_UNCACHED_BASE = 0x0000_0000
STANDARD_UNCACHED_BYTES = 262_144
STANDARD_UNCACHED_EXEC_BYTES = 131_072
STANDARD_DEVICE0_BASE = 0x4000_0000
STANDARD_DEVICE0_BYTES = 0x3_1000
STANDARD_DEVICE1_BASE = 0x4400_0000
STANDARD_DEVICE1_BYTES = 0x40_0000
STANDARD_DEVICE2_BASE = 0x4800_0000
STANDARD_DEVICE2_BYTES = 0x20_0000
MAX_EXTERNAL_PHYS_ADDR_BITS = 56


@dataclass(frozen=True)
class MemoryMapSpec:
    """Verified physical-map geometry for deriving RTL address-width contracts."""

    map_type: MapType = "standard_frost"
    ddr_base: int = STANDARD_DDR_BASE
    ddr_bytes: int = 1 << 30
    pma_uncached_base: int = STANDARD_UNCACHED_BASE
    pma_uncached_bytes: int = STANDARD_UNCACHED_BYTES
    pma_uncached_exec_bytes: int = STANDARD_UNCACHED_EXEC_BYTES
    pma_device0_base: int = STANDARD_DEVICE0_BASE
    pma_device0_bytes: int = STANDARD_DEVICE0_BYTES
    pma_device1_base: int = STANDARD_DEVICE1_BASE
    pma_device1_bytes: int = STANDARD_DEVICE1_BYTES
    pma_device2_base: int = STANDARD_DEVICE2_BASE
    pma_device2_bytes: int = STANDARD_DEVICE2_BYTES
    legacy_device_stores: bool = True
    extra_pma_limit: int = 0

    def __post_init__(self) -> None:
        """Validate map_type, non-negative bases, and power-of-two DDR size."""
        if self.map_type not in ("standard_frost", "custom_direct"):
            raise ValueError(f"unsupported map_type {self.map_type!r}")
        if self.ddr_base < 0 or self.ddr_bytes <= 0:
            raise ValueError("ddr_base must be >= 0 and ddr_bytes must be > 0")
        if self.ddr_bytes & (self.ddr_bytes - 1):
            raise ValueError("ddr_bytes must be a power of two")
        if self.extra_pma_limit < 0:
            raise ValueError("extra_pma_limit must be >= 0")

    @property
    def ddr_capacity_log2_bytes(self) -> int:
        """Return log2(ddr_bytes), matching ``riscv_pkg::DdrCapacityLog2Bytes``."""
        return self.ddr_bytes.bit_length() - 1

    @property
    def ddr_limit(self) -> int:
        """Return the exclusive upper bound of the DDR aperture."""
        return self.ddr_base + self.ddr_bytes

    @property
    def pma_uncached_limit(self) -> int:
        """Return the exclusive upper bound of the low-BRAM uncached window."""
        return (
            0
            if self.pma_uncached_bytes == 0
            else self.pma_uncached_base + self.pma_uncached_bytes
        )

    @property
    def pma_address_limit(self) -> int:
        """Return the highest exclusive direct PMA limit across memory and devices."""
        dev0 = (
            0
            if self.pma_device0_bytes == 0
            else self.pma_device0_base + self.pma_device0_bytes
        )
        dev1 = (
            0
            if self.pma_device1_bytes == 0
            else self.pma_device1_base + self.pma_device1_bytes
        )
        dev2 = (
            0
            if self.pma_device2_bytes == 0
            else self.pma_device2_base + self.pma_device2_bytes
        )
        return max(
            self.ddr_limit,
            self.pma_uncached_limit,
            dev0,
            dev1,
            dev2,
            self.extra_pma_limit,
        )

    @property
    def pma_uses_frost_map(self) -> bool:
        """Match ``riscv_pkg::PmaUsesFrostMap`` when an explicit standard map is selected."""
        if self.map_type != "standard_frost":
            return False
        return (
            self.legacy_device_stores
            and self.ddr_base == STANDARD_DDR_BASE
            and self.pma_uncached_base == STANDARD_UNCACHED_BASE
            and self.pma_uncached_bytes == STANDARD_UNCACHED_BYTES
            and self.pma_uncached_exec_bytes == STANDARD_UNCACHED_EXEC_BYTES
            and self.pma_device0_base == STANDARD_DEVICE0_BASE
            and self.pma_device0_bytes == STANDARD_DEVICE0_BYTES
            and self.pma_device1_base == STANDARD_DEVICE1_BASE
            and self.pma_device1_bytes == STANDARD_DEVICE1_BYTES
            and self.pma_device2_base == STANDARD_DEVICE2_BASE
            and self.pma_device2_bytes == STANDARD_DEVICE2_BYTES
        )

    @property
    def pbmt_alias_enabled(self) -> bool:
        """Match ``riscv_pkg::PbmtAliasEnabled``."""
        return self.pma_uses_frost_map and self.ddr_capacity_log2_bytes >= 30

    @property
    def pbmt_alias_bit(self) -> int:
        """Match ``riscv_pkg::PbmtAliasBit``."""
        c = self.ddr_capacity_log2_bytes
        if c <= 30:
            return 30
        if c == 31:
            return 32
        return c

    @property
    def pbmt_alias_offset(self) -> int:
        """Match ``riscv_pkg::PbmtAliasOffset``."""
        return 1 << self.pbmt_alias_bit

    @property
    def pbmt_alias_cover_limit(self) -> int:
        """Match ``riscv_pkg::PbmtAliasCoverLimit`` (exclusive)."""
        if not self.pbmt_alias_enabled:
            return self.ddr_base
        if self.ddr_capacity_log2_bytes <= 31:
            return self.ddr_limit
        return 1 << self.ddr_capacity_log2_bytes

    @property
    def pbmt_fault_limit(self) -> int:
        """Match ``riscv_pkg::PbmtFaultLimit`` (exclusive)."""
        if self.pbmt_alias_enabled:
            return self.pbmt_alias_cover_limit + self.pbmt_alias_offset
        return self.ddr_limit

    @property
    def phys_addr_limit(self) -> int:
        """Match ``riscv_pkg::PhysAddrLimit`` (exclusive)."""
        return max(self.pbmt_fault_limit, self.pma_address_limit)

    @property
    def direct_phys_addr_bits(self) -> int:
        """Minimum physical address width covering direct PMA limits only."""
        limit = self.pma_address_limit
        width = (limit - 1).bit_length() if limit > 1 else 1
        return max(32, width)

    @property
    def phys_addr_bits(self) -> int:
        """Match ``riscv_pkg::PhysAddrBits`` using highest exclusive limit minus one."""
        limit = self.phys_addr_limit
        width = (limit - 1).bit_length() if limit > 1 else 1
        return max(32, width)

    def fabric_addressable(self, addr: int) -> bool:
        """Return whether ``addr`` fits within the physical fabric width."""
        return 0 <= addr < (1 << self.phys_addr_bits)

    def in_ddr(self, addr: int) -> bool:
        """Return whether ``addr`` lies inside the cached DDR PMA aperture."""
        return self.ddr_base <= addr < self.ddr_limit

    def in_alias_window(self, addr: int) -> bool:
        """Return whether ``addr`` lies inside the Svpbmt uncached-DDR alias window."""
        if not self.pbmt_alias_enabled:
            return False
        return (self.ddr_base + self.pbmt_alias_offset) <= addr < self.pbmt_fault_limit

    def in_pbmt_fault_window(self, addr: int) -> bool:
        """Return whether an NC/IO leaf PTE targeting ``addr`` must fault."""
        if not self.pbmt_alias_enabled:
            return self.in_ddr(addr)
        return self.pbmt_alias_cover_limit <= addr < self.pbmt_fault_limit

    def translate_ddr_pbmt_nc_io(self, addr: int) -> int | None:
        """Return the uncached alias PA for a DDR NC/IO leaf, or None if it faults."""
        if not self.pbmt_alias_enabled:
            return None
        if self.ddr_base <= addr < self.pbmt_alias_cover_limit:
            return addr | self.pbmt_alias_offset
        return None

    def raw_fetch_or_pte_own_ppn_allowed(self, addr: int) -> bool:
        """Distinguish legal direct memory fetch/PTE targets from alias/unmapped ranges.

        An address inside the Svpbmt alias window or the c=31 gap is fabric-
        addressable (within ``PhysAddrBits``) but is NOT in the PMA map, so an
        untranslated access, instruction fetch, or PTE leaf whose own PPN names
        it raises an access fault.
        """
        if not self.fabric_addressable(addr):
            return False
        if self.in_alias_window(addr):
            return False
        if self.in_ddr(addr):
            return True
        return (
            self.pma_uncached_base
            <= addr
            < self.pma_uncached_base + self.pma_uncached_exec_bytes
        )


@dataclass(frozen=True)
class DmaTransferDecision:
    """Result of evaluating ``dma_test_engine.sv``'s START layout checks."""

    accepted: bool
    reason: str


def check_dma_transfer_contract(
    *,
    aperture_base: int,
    aperture_bytes: int,
    addr_width: int,
    src: int,
    dst: int,
    length: int,
    mode_fill: bool = False,
    mode_status: bool = True,
    status_addr: int = 0,
    line_bytes: int = 32,
) -> DmaTransferDecision:
    """Model ``hw/rtl/cpu_and_mem/dma_test_engine.sv`` START range/width checks.

    Each active start must be inside both the aperture and the port address
    space. The exclusive end, including all four status bytes when enabled, may
    equal either limit. Never treats a CPU Svpbmt alias above the raw DDR
    aperture as an authorized DMA address.
    """
    if not 1 <= addr_width <= 64:
        raise ValueError(f"addr_width must be in 1..64, got {addr_width}")
    if line_bytes <= 0 or (line_bytes & (line_bytes - 1)):
        raise ValueError("line_bytes must be a positive power of two")
    if not (
        0 <= src < (1 << 64) and 0 <= dst < (1 << 64) and 0 <= status_addr < (1 << 64)
    ):
        raise ValueError("DMA 64-bit register inputs must lie in [0, 2^64)")
    if not 0 <= length < (1 << 32):
        raise ValueError("DMA length register must lie in [0, 2^32)")

    aperture_end = aperture_base + aperture_bytes
    port_end = 1 << addr_width

    def in_aperture(addr: int) -> bool:
        return aperture_base <= addr < aperture_end

    # Exact 65-bit unsigned sums match dma_test_engine.sv START layout checks.
    dst_end = dst + length
    src_end = src + length
    status_end = status_addr + 4
    if not in_aperture(dst) or dst_end > aperture_end:
        return DmaTransferDecision(False, "dst out of DMA aperture or overflows end")
    if dst >= port_end or dst_end > port_end:
        return DmaTransferDecision(False, "dst exceeds DMA ADDR_WIDTH")
    if not mode_fill:
        if not in_aperture(src) or src_end > aperture_end:
            return DmaTransferDecision(
                False, "src out of DMA aperture or overflows end"
            )
        if (src & (line_bytes - 1)) != (dst & (line_bytes - 1)):
            return DmaTransferDecision(False, "src and dst line offsets differ")
        if src >= port_end or src_end > port_end:
            return DmaTransferDecision(False, "src exceeds DMA ADDR_WIDTH")
    if mode_status:
        if (
            not in_aperture(status_addr)
            or status_end > aperture_end
            or (status_addr & 3) != 0
        ):
            return DmaTransferDecision(
                False, "status_addr out of DMA aperture or unaligned"
            )
        if status_addr >= port_end or status_end > port_end:
            return DmaTransferDecision(False, "status_addr exceeds DMA ADDR_WIDTH")
    return DmaTransferDecision(True, "ok")
