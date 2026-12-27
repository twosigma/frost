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

"""Tests for the RTL physical address-width, Svpbmt alias, and DMA window contract."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PERF_MODELING = REPO_ROOT / "perf-modeling"


def _load(relative: str, name: str) -> Any:
    path = PERF_MODELING / relative
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    original_path = sys.path.copy()
    sys.path.insert(0, str(PERF_MODELING))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = original_path
    return module


contract = _load("phys_addr_contract.py", "frost_phys_addr_contract_test")
perf_model = _load("frost_perf_model.py", "frost_perf_model_addr_contract_test")


@pytest.mark.parametrize(
    "c, alias_enabled, alias_bit, cover_limit, fault_limit, direct_bits, rtl_bits",
    [
        (29, False, 30, 0x8000_0000, 0xA000_0000, 32, 32),
        (30, True, 30, 0xC000_0000, 0x1_0000_0000, 32, 32),
        (31, True, 32, 0x1_0000_0000, 0x2_0000_0000, 32, 33),
        (32, True, 32, 0x1_0000_0000, 0x2_0000_0000, 33, 33),
        (36, True, 36, 0x10_0000_0000, 0x20_0000_0000, 37, 37),
        (37, True, 37, 0x20_0000_0000, 0x40_0000_0000, 38, 38),
    ],
)
def test_standard_frost_map_width_and_alias_table(
    c: int,
    alias_enabled: bool,
    alias_bit: int,
    cover_limit: int,
    fault_limit: int,
    direct_bits: int,
    rtl_bits: int,
) -> None:
    """Standard map matches riscv_pkg.sv across c=29,30,31,32,36,37."""
    spec = contract.MemoryMapSpec(map_type="standard_frost", ddr_bytes=1 << c)
    assert spec.pma_uses_frost_map is True
    assert spec.pbmt_alias_enabled is alias_enabled
    assert spec.pbmt_alias_bit == alias_bit
    assert spec.pbmt_alias_cover_limit == cover_limit
    assert spec.pbmt_fault_limit == fault_limit
    assert spec.direct_phys_addr_bits == direct_bits
    assert spec.phys_addr_bits == rtl_bits

    # Documented baseline scope: SocConfig.phys_addr_bits computes the direct PMA
    # width only (32 bits at 2 GiB vs 33 in RTL) until matched replay updates
    # frost_perf_model.py together with its pinned ci_baseline.json digest.
    soc = perf_model.SocConfig(ddr_bytes=1 << c)
    assert soc.phys_addr_bits == direct_bits


def test_relocated_small_custom_and_largest_maps_never_acquire_spurious_aliases() -> (
    None
):
    """Relocated, small, modified-device, custom, and 56-bit maps disable aliases."""
    # Relocated DDR at matching 2 GiB size must NOT acquire Svpbmt alias.
    relocated = contract.MemoryMapSpec(
        map_type="standard_frost", ddr_base=0x1_0000_0000, ddr_bytes=1 << 31
    )
    assert not relocated.pma_uses_frost_map
    assert not relocated.pbmt_alias_enabled
    assert relocated.phys_addr_bits == 33
    assert relocated.translate_ddr_pbmt_nc_io(0x1_0000_0000) is None

    # Small standard map (c=29, 512 MiB) disables Svpbmt alias even at standard base.
    small = contract.MemoryMapSpec(map_type="standard_frost", ddr_bytes=1 << 29)
    assert small.pma_uses_frost_map
    assert not small.pbmt_alias_enabled
    assert small.phys_addr_bits == 32
    assert small.translate_ddr_pbmt_nc_io(0x8000_0000) is None

    # Modified device geometry breaks PmaUsesFrostMap.
    modified_dev = contract.MemoryMapSpec(
        map_type="standard_frost", ddr_bytes=1 << 31, pma_device0_bytes=0x4_0000
    )
    assert not modified_dev.pma_uses_frost_map
    assert not modified_dev.pbmt_alias_enabled
    assert modified_dev.phys_addr_bits == 32

    # Explicit custom_direct map never acquires aliases even with standard bases.
    custom = contract.MemoryMapSpec(map_type="custom_direct", ddr_bytes=1 << 31)
    assert not custom.pma_uses_frost_map
    assert not custom.pbmt_alias_enabled
    assert custom.phys_addr_bits == 32

    # Largest supported external physical limit (56-bit fabric).
    max_ext = contract.MemoryMapSpec(
        map_type="custom_direct",
        ddr_bytes=1 << 37,
        extra_pma_limit=1 << contract.MAX_EXTERNAL_PHYS_ADDR_BITS,
    )
    assert not max_ext.pbmt_alias_enabled
    assert max_ext.phys_addr_bits == 56
    assert max_ext.fabric_addressable((1 << 56) - 1)
    assert not max_ext.fabric_addressable(1 << 56)


@pytest.mark.parametrize("c", [30, 31, 32, 36, 37])
def test_last_legal_first_excluded_wrap_and_fetch_pte_separation(c: int) -> None:
    """Verify last legal, first excluded, alias wrap, and fetch/PTE vs fabric width."""
    spec = contract.MemoryMapSpec(map_type="standard_frost", ddr_bytes=1 << c)
    # Last legal aliased DDR byte and first excluded byte.
    last_aliased = spec.pbmt_alias_cover_limit - 1
    first_excluded = spec.pbmt_alias_cover_limit
    alias_pa = spec.translate_ddr_pbmt_nc_io(last_aliased)
    assert alias_pa == (last_aliased | spec.pbmt_alias_offset)
    assert spec.fabric_addressable(alias_pa)
    assert spec.in_alias_window(alias_pa)
    # Alias PA is fabric-addressable, but raw fetch / untranslated / PTE-own-PPN faults.
    assert not spec.raw_fetch_or_pte_own_ppn_allowed(alias_pa)

    # First excluded address at PbmtAliasCoverLimit faults for NC/IO translation.
    assert spec.translate_ddr_pbmt_nc_io(first_excluded) is None
    assert spec.in_pbmt_fault_window(first_excluded)
    if c >= 32:
        # For c>=32, [2^c, 2^c + 2 GiB) is still cached DDR (legal direct fetch/PTE),
        # while NC/IO translation there is refused.
        assert spec.in_ddr(first_excluded)
        assert spec.raw_fetch_or_pte_own_ppn_allowed(first_excluded)
    elif c == 31:
        # For c=31, [0x1_0000_0000, 0x1_8000_0000) is an unmapped gap inside 33 bits.
        assert spec.fabric_addressable(first_excluded)
        assert not spec.in_ddr(first_excluded)
        assert not spec.raw_fetch_or_pte_own_ppn_allowed(first_excluded)

    # Alias boundary wrap: last legal alias byte vs first byte past PbmtFaultLimit.
    last_alias_byte = spec.pbmt_fault_limit - 1
    first_past_alias = spec.pbmt_fault_limit
    assert spec.in_alias_window(last_alias_byte)
    assert spec.fabric_addressable(last_alias_byte)
    assert not spec.in_alias_window(first_past_alias)
    assert not spec.fabric_addressable(first_past_alias)


def test_dma_window_32bit_and_33bit_reject_alias_high_bits_and_overflow() -> None:
    """Separate 32-bit minimum-width and 33-bit Svpbmt-width 2 GiB DMA controls."""
    base = 0x8000_0000
    cap_2g = 1 << 31
    end = base + cap_2g
    src, dst, status = end - 96, end - 64, end - 32
    low_sentinel_addr = base + 0x40
    spec_2g = contract.MemoryMapSpec(map_type="standard_frost", ddr_bytes=cap_2g)
    cpu_alias_addr = spec_2g.translate_ddr_pbmt_nc_io(low_sentinel_addr)
    assert cpu_alias_addr == 0x1_8000_0040
    assert spec_2g.fabric_addressable(cpu_alias_addr)

    for addr_width in (32, 33):
        # Last aligned in-window copy succeeds at both 32-bit and 33-bit port widths.
        ok = contract.check_dma_transfer_contract(
            aperture_base=base,
            aperture_bytes=cap_2g,
            addr_width=addr_width,
            src=src,
            dst=dst,
            status_addr=status,
            length=32,
        )
        assert ok.accepted, (addr_width, ok.reason)

        # Legal CPU Svpbmt alias (0x1_8000_0040) shares low 32 bits with low_sentinel_addr
        # and fits in 33 bits, yet MUST NOT become an authorized DMA aperture.
        for bad_src, bad_dst, bad_status in (
            (src, cpu_alias_addr, status),
            (cpu_alias_addr, dst, status),
            (src, dst, cpu_alias_addr),
        ):
            rej = contract.check_dma_transfer_contract(
                aperture_base=base,
                aperture_bytes=cap_2g,
                addr_width=addr_width,
                src=bad_src,
                dst=bad_dst,
                status_addr=bad_status,
                length=32,
            )
            assert not rej.accepted


@pytest.mark.parametrize("register", ["src", "dst", "status_addr"])
@pytest.mark.parametrize("width", [32, 33])
def test_dma_port_width_rejects_an_address_inside_the_aperture(
    register: str, width: int
) -> None:
    """Only the DMA port-width check rejects this in-range address."""
    base = 0x8000_0000
    addresses = {"src": base, "dst": base + 32, "status_addr": base + 64}
    addresses[register] |= 1 << width
    config = dict(aperture_base=base, aperture_bytes=(1 << width) + 256, length=32)

    assert contract.check_dma_transfer_contract(
        **config, **addresses, addr_width=width + 1
    ).accepted
    decision = contract.check_dma_transfer_contract(
        **config, **addresses, addr_width=width
    )
    assert not decision.accepted
    assert decision.reason == f"{register} exceeds DMA ADDR_WIDTH"


@pytest.mark.parametrize("register", ["src", "dst"])
def test_dma_end_check_rejects_u64_wrap_from_inside_the_aperture(register: str) -> None:
    """Run the checked addition with a valid start at the end of a 64-bit aperture."""
    limit = 1 << 64
    base = limit - 256
    addresses = {"src": base, "dst": base + 64, "status_addr": base + 128}
    addresses[register] = limit - 32
    config = dict(aperture_base=base, aperture_bytes=256, addr_width=64)

    assert contract.check_dma_transfer_contract(
        **config, **addresses, length=32
    ).accepted
    decision = contract.check_dma_transfer_contract(**config, **addresses, length=64)
    assert not decision.accepted
    assert decision.reason == f"{register} out of DMA aperture or overflows end"


def test_rtl_sources_define_matching_svpbmt_and_dma_equations() -> None:
    """Confirm riscv_pkg.sv and dma_test_engine.sv carry the audited expressions."""
    riscv_pkg = (REPO_ROOT / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv").read_text(
        encoding="utf-8"
    )
    for token in (
        "localparam bit PmaUsesFrostMap =",
        "localparam bit PbmtAliasEnabled = PmaUsesFrostMap && DdrCapacityLog2Bytes >= 30;",
        "(DdrCapacityLog2Bytes == 31) ? 32 : DdrCapacityLog2Bytes;",
        "localparam longint unsigned PbmtFaultLimit =",
        "localparam int unsigned PhysAddrBits = $clog2(PhysAddrLimit) > 32 ? $clog2(PhysAddrLimit) : 32;",
    ):
        assert token in riscv_pkg

    dma_rtl = (REPO_ROOT / "hw/rtl/cpu_and_mem/dma_test_engine.sv").read_text(
        encoding="utf-8"
    )
    for token in (
        "assign dst_end = {1'b0, dst_q} + 65'(len_q);",
        "assign aperture_end = 65'(APERTURE_BASE) + 65'(APERTURE_BYTES);",
        "(ADDR_WIDTH == 64 || (dst_q >> ADDR_WIDTH) == 0)",
        "(mode_fill || ADDR_WIDTH == 64 || (src_q >> ADDR_WIDTH) == 0)",
        "(!mode_status || ADDR_WIDTH == 64 || (status_addr_q >> ADDR_WIDTH) == 0)",
    ):
        assert token in dma_rtl
